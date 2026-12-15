"""Fluxo completo das contas de Compras: emissão, conferência, aprovação, malote e pagamento.

Dados sintéticos. Nenhum caso alcança o Controle Global: as chamadas HTTP são simuladas.
"""
import csv
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import mock, skipUnless

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.db import close_old_connections, connection, connections
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from cadastros.models import Fornecedor
from compras.models import (
    AdjudicacaoCompra, CotacaoFornecedor, CotacaoFornecedorItem, GrandeFornecedorProcesso, NecessidadeCompra,
    ParcelaGrandeFornecedor, ParcelaPrevistaPedido, PedidoCompra, ProcessoCompra, RateioParcelaGrandeFornecedor,
    RecebimentoPedido,
)
from compras.services.condicoes import interpretar_condicao, valores_da_condicao
from compras.services.pedidos import cancelar_pedido, gerar_pedidos, registrar_recebimento
from financeiro.models import (
    EnvioControleGlobal, LiberacaoFinanceiraPedido, Pagamento, PlanoFinanceiro, PrevisaoFinanceira, RelatorioPagamento, TituloPagar,
)
from financeiro.services.aprovacoes import decidir_titulo, enviar_para_aprovacao
from financeiro.services.conferencia import (
    anexar_documentos, aplicar_data_base, definir_parcelamento, finalizar_conferencia, salvar_conferencia,
)
from financeiro.services.fluxo_caixa import previsoes_independentes
from financeiro.services.integracoes import sincronizar_conta_mao_obra, sincronizar_contas_pedido
from financeiro.services.pagamentos import registrar_pagamento
from financeiro.services.titulos import atualizar_titulo, cancelar_titulo, criar_titulos_manuais
from obras.models import Obra
from usuarios.models import ModuloSistema, NivelPermissao, PermissaoFinanceiro, PermissaoModulo

Status = TituloPagar.Status
JUSTIFICATIVA = "Documento fiscal ainda não emitido."


def pdf(nome="nota.pdf"):
    return SimpleUploadedFile(nome, b"%PDF-1.4 sintetico", content_type="application/pdf")


class CenarioCompras:
    @classmethod
    def criar_dados(cls):
        cls.admin = get_user_model().objects.create_superuser("contas-admin", email="admin@sintetico.test")
        cls.leitor = cls.criar_usuario("contas-leitor")
        cls.editor = cls.criar_usuario("contas-editor", editar_titulos=True)
        cls.aprovador = cls.criar_usuario("contas-aprovador", aprovar_pagamentos=True)
        cls.pagador = cls.criar_usuario("contas-pagador", registrar_pagamentos=True)
        cls.obra = Obra.objects.create(nome="Obra sintética Alfa", codigo="CTA-A")
        cls.outra_obra = Obra.objects.create(nome="Obra sintética Beta", codigo="CTA-B")
        classe = PlanoFinanceiro.objects.create(codigo="77", nome="Classe sintética")
        cls.apropriacao = PlanoFinanceiro.objects.create(codigo="77.1", nome="Apropriação sintética", pai=classe)
        cls.outra_apropriacao = PlanoFinanceiro.objects.create(codigo="77.2", nome="Outra apropriação", pai=classe)
        cls.fornecedor = Fornecedor.objects.create(
            nome="Fornecedor sintético", documento="11.222.333/0001-81", pix="pix@sintetico.test",
        )

    @classmethod
    def criar_usuario(cls, nome, **acoes):
        usuario = get_user_model().objects.create_user(nome, email=f"{nome}@sintetico.test")
        PermissaoModulo.objects.create(usuario=usuario, modulo=ModuloSistema.FINANCEIRO, nivel=NivelPermissao.APROVACAO)
        PermissaoFinanceiro.objects.create(usuario=usuario, visualizar=True, **acoes)
        return usuario

    def processo(self, *, obra=None, grande_fornecedor=False):
        numero = f"PC-CTA-{ProcessoCompra.objects.count() + 1}"
        return ProcessoCompra.objects.create(
            numero=numero, obra=obra or self.obra, titulo="Compra sintética", apropriacao=self.apropriacao,
            status=ProcessoCompra.Status.APROVADO, fluxo_grande_fornecedor=grande_fornecedor,
        )

    def cotar(self, processo, *, preco="1000.00", quantidade="1", frete="0.00", desconto="0.00", condicao="À vista", fornecedor=None):
        cotacao = CotacaoFornecedor.objects.create(
            processo=processo, fornecedor=fornecedor or self.fornecedor, frete=Decimal(frete),
            desconto_proposta=Decimal(desconto), condicao_pagamento=condicao,
        )
        necessidade = NecessidadeCompra.objects.create(
            processo=processo, descricao="Material sintético", unidade="UN",
            quantidade_necessaria=Decimal(quantidade), quantidade_incluida=Decimal(quantidade),
        )
        item = CotacaoFornecedorItem.objects.create(
            cotacao=cotacao, necessidade=necessidade, quantidade=Decimal(quantidade), valor_unitario_cotado=Decimal(preco),
        )
        AdjudicacaoCompra.objects.create(
            processo=processo, necessidade=necessidade, cotacao=cotacao, item_cotado=item,
            quantidade=Decimal(quantidade), valor_unitario_final=Decimal(preco),
        )
        return cotacao

    def emitir(self, *, obra=None, **cotacao):
        processo = self.processo(obra=obra)
        self.cotar(processo, **cotacao)
        pedido, = gerar_pedidos(processo, self.admin)
        return pedido

    def contas(self, pedido):
        return TituloPagar.objects.filter(pedido=pedido).exclude(status=Status.CANCELADO).order_by("parcela_ordem", "pk")

    def receber(self, pedido, numero, *, quantidade="1", valor="100.00", nota=None, **extras):
        item = pedido.itens.get()
        return registrar_recebimento(
            pedido=pedido, usuario=self.admin, quantidades={item.pk: Decimal(quantidade)},
            valores_itens={item.pk: Decimal(valor)}, numero_nota_fiscal=numero, valor_total_nota=Decimal(nota or valor),
            arquivo_nota_fiscal=SimpleUploadedFile(f"{numero}.xml", b"<NF-SINTETICA/>"), **extras,
        )

    def conferir(self, conta, *, vencimento=None, justificativa=JUSTIFICATIVA):
        dados = {"meio_pagamento": "BOLETO"}
        if not conta.vencimento or vencimento:
            dados["vencimento"] = vencimento or timezone.localdate() + timedelta(days=10)
        salvar_conferencia(conta, usuario=self.editor, dados=dados)
        return finalizar_conferencia(conta, usuario=self.editor, justificativa=justificativa)

    def enviar(self, conta, **dados):
        self.conferir(conta, **dados)
        return enviar_para_aprovacao(conta, usuario=self.editor)

    def decidir(self, conta, decisao="APROVADO", observacao="Análise sintética.", usuario=None, **extras):
        conta.refresh_from_db()
        return decidir_titulo(
            conta, usuario=usuario or self.aprovador, decisao=decisao, ciclo_esperado=conta.ciclo_aprovacao,
            observacao=observacao, ciencia_divergencia=True, **extras,
        )

    def aprovar(self, conta, **dados):
        self.enviar(conta, **dados)
        return self.decidir(conta)

    def emitir_malote(self, *contas):
        self.client.force_login(self.pagador)
        aprovacoes = [conta.aprovacoes.order_by("-ciclo").first() for conta in contas]
        resposta = self.client.post(reverse("financeiro:relatorio_pagamento_emitir"), {
            "aprovacoes": [a.pk for a in aprovacoes if a], **{f"meio_{a.pk}": "BOLETO" for a in aprovacoes if a},
        })
        self.assertEqual(resposta.status_code, 302)

    def tornar_legado(self, pedido):
        """Reproduz um pedido emitido antes do fluxo direto, sem marca nem base de sincronização."""
        PedidoCompra.objects.filter(pk=pedido.pk).update(contas_geradas_em=None)
        TituloPagar.objects.filter(pedido=pedido).update(dados_origem={}, valor_contratado=None)

    def assertValores(self, pedido, *valores):
        self.assertEqual(list(self.contas(pedido).values_list("valor_original", flat=True)), [Decimal(v) for v in valores])
        self.assertEqual(sum(map(Decimal, valores)), PedidoCompra.objects.get(pk=pedido.pk).valor_total)


class CondicaoPagamentoTests(SimpleTestCase):
    def test_condicoes_reconhecidas(self):
        for texto, quantidade, dias in (
            ("À vista", 1, [None]), ("28 dias", 1, [28]), ("28 ddl", 1, [28]), ("30/60/90 dias", 3, [30, 60, 90]),
            ("Parcelado em 3x", 3, [None] * 3), ("3x", 3, [None] * 3), ("10 parcelas iguais", 10, [None] * 10),
            ("Entrada de 30% + 2x", 3, [None] * 3), ("30% na assinatura, 70% na entrega", 2, [None] * 2),
        ):
            with self.subTest(texto):
                condicao = interpretar_condicao(texto)
                self.assertTrue(condicao.segura)
                self.assertEqual([parcela.dias for parcela in condicao.parcelas], dias)
                self.assertEqual(condicao.quantidade, quantidade)

    def test_condicoes_ambiguas_viram_pendencia_sem_inventar_parcelas(self):
        for texto in ("", "A combinar", "30/70", "conforme medição", "50% agora e o resto depois", "0x", "999x", "90/60/30 dias"):
            with self.subTest(texto):
                condicao = interpretar_condicao(texto)
                self.assertFalse(condicao.segura)
                self.assertEqual(condicao.quantidade, 1)
                self.assertTrue(condicao.motivo)

    def test_divisao_soma_exatamente_o_total(self):
        for total, texto in (("100.00", "3x"), ("0.05", "3x"), ("1150.00", "Entrada de 33,33% + 7x"), ("999.99", "Entrada R$ 100,00 + 6x")):
            with self.subTest(texto):
                valores = valores_da_condicao(Decimal(total), interpretar_condicao(texto))
                self.assertEqual(sum(valores), Decimal(total))
        self.assertEqual(valores_da_condicao(Decimal("100"), interpretar_condicao("3x")), [Decimal("33.33"), Decimal("33.33"), Decimal("33.34")])


class EmissaoTests(CenarioCompras, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.criar_dados()

    def test_01_03_04_pedido_a_vista_gera_uma_conta_em_conferencia_sem_nota_nem_recebimento(self):
        pedido = self.emitir()
        conta = self.contas(pedido).get()
        self.assertFalse(pedido.recebimentos.exists())
        self.assertEqual(conta.status, Status.PREVISTA)
        self.assertEqual(conta.get_status_display(), "Em conferência")
        self.assertEqual((conta.ciclo_aprovacao, conta.vencimento), (0, None))
        # §5: o que já se sabe em Compras chega preenchido.
        self.assertEqual(
            (conta.fornecedor, conta.obra, conta.plano_financeiro, conta.valor_contratado, conta.beneficiario_pix),
            (self.fornecedor, self.obra, self.apropriacao, Decimal("1000.00"), "pix@sintetico.test"),
        )
        self.assertIn("Material sintético", conta.especificacao_pagamento)
        self.assertEqual(conta.criado_por, self.admin)

    def test_02_05_06_07_08_parcelado_com_frete_e_desconto_soma_o_total_sem_dupla_contagem(self):
        pedido = self.emitir(preco="10000.00", frete="1000.00", desconto="500.00", condicao="Parcelado em 3x")
        self.assertEqual(
            (pedido.subtotal, pedido.descontos, pedido.frete, pedido.valor_total),
            (Decimal("10000.00"), Decimal("500.00"), Decimal("1000.00"), Decimal("10500.00")),
        )
        self.assertValores(pedido, "3500.00", "3500.00", "3500.00")
        self.assertEqual([conta.rotulo_parcela for conta in self.contas(pedido)], ["1/3", "2/3", "3/3"])

    def test_09_residuo_de_centavos_e_preservado(self):
        self.assertValores(self.emitir(preco="100.00", condicao="3x"), "33.33", "33.33", "33.34")
        self.assertValores(self.emitir(preco="100.00", condicao="Entrada de 33,33% + 2x"), "33.33", "33.33", "33.34")

    def test_10_parcelas_com_valores_diferentes_sao_preservadas(self):
        pedido = self.emitir(condicao="30% na assinatura, 70% na entrega")
        self.assertValores(pedido, "300.00", "700.00")
        self.assertEqual(pedido.parcelas_previstas.count(), 2)

    def test_11_vencimentos_conhecidos_sao_importados(self):
        pedido = self.emitir(condicao="2x")
        datas = [date(2027, 3, 10), date(2027, 4, 15)]
        for parcela, data in zip(pedido.parcelas_previstas.order_by("ordem"), datas):
            parcela.data_prevista = data
            parcela.save()
        self.assertEqual(list(self.contas(pedido).values_list("vencimento", flat=True)), datas)
        self.assertEqual(self.contas(pedido).count(), 2)

    def test_12_prazos_sem_data_sao_definidos_na_conferencia(self):
        pedido = self.emitir(condicao="30/60 dias")
        contas = list(self.contas(pedido))
        self.assertEqual({conta.vencimento for conta in contas}, {None})
        with self.assertRaisesMessage(ValidationError, "Informe o vencimento"):
            finalizar_conferencia(contas[0], usuario=self.editor, justificativa=JUSTIFICATIVA)
        self.assertEqual(aplicar_data_base(contas[0], usuario=self.editor, data_base=date(2027, 1, 1)), 2)
        self.assertEqual(list(self.contas(pedido).values_list("vencimento", flat=True)), [date(2027, 1, 31), date(2027, 3, 2)])
        self.assertEqual(set(self.contas(pedido).values_list("status", flat=True)), {Status.PREVISTA})

    def test_condicao_ambigua_gera_conta_unica_com_pendencia_e_parcelamento_na_conferencia(self):
        pedido = self.emitir(condicao="A combinar")
        conta = self.contas(pedido).get()
        self.assertIn("não pôde ser interpretada", " ".join(p["texto"] for p in conta.pendencias_origem))
        with self.assertRaisesMessage(ValidationError, "somam R$ 900,00"):
            definir_parcelamento(pedido, usuario=self.editor, linhas=[(Decimal("900"), None)])
        definir_parcelamento(pedido, usuario=self.editor, linhas=[
            (Decimal("400"), date(2027, 2, 1)), (Decimal("600"), date(2027, 3, 1)),
        ])
        self.assertValores(pedido, "400.00", "600.00")
        pedido.refresh_from_db()
        self.assertEqual(pedido.valor_total, Decimal("1000.00"))

    def test_13_salvar_ou_reprocessar_nao_duplica_nem_grava(self):
        pedido = self.emitir(condicao="3x")
        antes = list(self.contas(pedido).values("pk", "numero", "atualizado_em"))
        pedido.save()
        gerar_pedidos(pedido.processo, self.admin)
        sincronizar_contas_pedido(pedido, usuario=self.admin)
        self.assertEqual(list(self.contas(pedido).values("pk", "numero", "atualizado_em")), antes)
        self.assertEqual(TituloPagar.objects.filter(pedido=pedido).count(), 3)

    def test_14_15_16_recebimentos_e_notas_nao_criam_nem_alteram_contas(self):
        pedido = self.emitir(preco="100.00", quantidade="10")
        antes = list(self.contas(pedido).values("pk", "valor_original", "status", "atualizado_em"))
        for numero, quantidade, valor in (("NF-1", "4", "400"), ("NF-2", "6", "600")):
            self.receber(pedido, numero, quantidade=quantidade, valor=valor)
        self.assertEqual(list(self.contas(pedido).values("pk", "valor_original", "status", "atualizado_em")), antes)
        self.assertFalse(LiberacaoFinanceiraPedido.objects.filter(pedido=pedido).exists())

    def test_pedido_de_valor_zero_nao_gera_conta(self):
        self.assertFalse(self.contas(self.emitir(preco="0.00")).exists())


class ConferenciaTests(CenarioCompras, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.criar_dados()

    def setUp(self):
        self.pedido = self.emitir(condicao="2x")
        self.conta, self.irma = self.contas(self.pedido)

    def formulario(self, **dados):
        conta = TituloPagar.objects.get(pk=self.conta.pk)
        return {
            "valor_original": conta.valor_original, "desconto": "0", "juros": "0", "multa": "0", "outros_acrescimos": "0",
            "vencimento": "2027-02-10", "plano_financeiro": self.apropriacao.pk, "meio_pagamento": "BOLETO",
            "beneficiario_nome": conta.beneficiario_nome, "beneficiario_documento": conta.beneficiario_documento,
            "acao": "salvar", **dados,
        }

    def test_17_anexar_varios_documentos_nao_envia(self):
        self.client.force_login(self.editor)
        resposta = self.client.post(reverse("financeiro:conferencia_anexar", args=[self.conta.pk]), {
            "tipo": "NOTA_FISCAL", "arquivos": [pdf("nf.pdf"), pdf("boleto.pdf")], "compartilhar": "on",
        })
        self.assertEqual(resposta.status_code, 302)
        self.conta.refresh_from_db()
        self.assertEqual((self.conta.status, self.conta.ciclo_aprovacao), (Status.PREVISTA, 0))
        self.assertEqual(self.conta.anexos.count(), 2)
        # O mesmo arquivo atende à outra parcela, sem novo upload.
        self.assertEqual(
            set(self.irma.anexos.values_list("arquivo", flat=True)), set(self.conta.anexos.values_list("arquivo", flat=True)),
        )

    def test_18_salvar_e_alterar_vencimento_nao_envia(self):
        self.client.force_login(self.editor)
        url = reverse("financeiro:conferencia_detalhe", args=[self.conta.pk])
        for vencimento in (date(2027, 2, 10), date(2027, 2, 20)):
            self.assertRedirects(self.client.post(url, self.formulario(vencimento=vencimento.isoformat())), url)
            self.conta.refresh_from_db()
            self.assertEqual(self.conta.vencimento, vencimento)
            self.assertEqual((self.conta.status, self.conta.ciclo_aprovacao), (Status.PREVISTA, 0))

    def test_finalizar_pela_tela_conclui_sem_enviar(self):
        self.client.force_login(self.editor)
        url = reverse("financeiro:conferencia_detalhe", args=[self.conta.pk])
        resposta = self.client.post(url, self.formulario(acao="finalizar"))
        self.assertEqual(resposta.status_code, 200)
        self.assertContains(resposta, "Nenhum documento foi anexado")
        self.client.post(url, self.formulario(acao="finalizar", justificativa=JUSTIFICATIVA))
        self.conta.refresh_from_db()
        self.assertEqual(self.conta.conferido_por, self.editor)
        self.assertEqual(self.conta.status, Status.PREVISTA)

    def test_19_conta_sem_conferencia_nao_e_enviada(self):
        with self.assertRaisesMessage(ValidationError, "Informe o vencimento"):
            enviar_para_aprovacao(self.conta, usuario=self.editor)
        salvar_conferencia(self.conta, usuario=self.editor, dados={"vencimento": date(2027, 2, 1), "meio_pagamento": "BOLETO"})
        with self.assertRaisesMessage(ValidationError, "Finalize a conferência"):
            enviar_para_aprovacao(self.conta, usuario=self.editor)
        self.client.force_login(self.editor)
        self.client.post(reverse("financeiro:conferencia_enviar_lote"), {"titulo": [self.conta.pk]})
        self.conta.refresh_from_db()
        self.assertEqual(self.conta.status, Status.PREVISTA)

    def test_20_conta_conferida_vai_para_aprovacao_sem_recebimento(self):
        self.conferir(self.conta)
        self.client.force_login(self.editor)
        self.client.post(reverse("financeiro:conferencia_enviar_lote"), {"titulo": [self.conta.pk]})
        self.conta.refresh_from_db()
        self.assertEqual((self.conta.status, self.conta.ciclo_aprovacao), (Status.AGUARDANDO_APROVACAO, 1))
        self.assertFalse(RecebimentoPedido.objects.filter(pedido=self.pedido).exists())
        self.irma.refresh_from_db()
        self.assertEqual(self.irma.status, Status.PREVISTA)

    def test_ajuste_de_valor_exige_motivo_e_registra_original_anterior_e_novo(self):
        with self.assertRaises(ValidationError):
            salvar_conferencia(self.conta, usuario=self.editor, dados={"juros": Decimal("10")})
        for juros, motivo in (("10.00", "Juros do boleto"), ("12.00", "Boleto atualizado")):
            salvar_conferencia(self.conta, usuario=self.editor, dados={"juros": Decimal(juros)}, motivo=motivo)
        self.conta.refresh_from_db()
        self.assertEqual((self.conta.valor_contratado, self.conta.valor_liquido), (Decimal("500.00"), Decimal("512.00")))
        evento = self.conta.historico.filter(evento="AJUSTE_VALOR").order_by("-pk").first()
        self.assertEqual(evento.usuario, self.editor)
        self.assertEqual(evento.dados, {
            "valor_contratado_original": "500.00", "valor_financeiro_anterior": "510.00",
            "valor_novo": "512.00", "motivo": "Boleto atualizado",
        })
        self.pedido.refresh_from_db()
        self.assertEqual(self.pedido.valor_total, Decimal("1000.00"))

    def test_nota_registrada_em_compras_e_vinculada_sem_novo_upload(self):
        recebimento = self.receber(self.pedido, "NF-77", valor="1000")
        self.client.force_login(self.editor)
        url = reverse("financeiro:conferencia_vincular_nota", args=[self.conta.pk, recebimento.pk])
        for _ in range(2):
            self.client.post(url, {"compartilhar": "1"})
        self.assertEqual(self.conta.anexos.get().arquivo.name, recebimento.arquivo_nota_fiscal.name)
        self.assertEqual(self.irma.anexos.count(), 1)
        outro = self.emitir()
        alheia = self.contas(outro).get()
        self.client.post(reverse("financeiro:conferencia_vincular_nota", args=[alheia.pk, recebimento.pk]))
        self.assertFalse(alheia.anexos.exists())


class AprovacaoEMaloteTests(CenarioCompras, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.criar_dados()

    def setUp(self):
        self.pedido = self.emitir()
        self.conta = self.contas(self.pedido).get()

    def test_21_quem_nao_tem_permissao_nao_aprova(self):
        self.enviar(self.conta)
        for usuario in (self.leitor, self.editor, self.pagador):
            with self.subTest(usuario.username):
                with self.assertRaises(PermissionDenied):
                    self.decidir(self.conta, usuario=usuario)
                self.client.force_login(usuario)
                resposta = self.client.post(reverse("financeiro:titulo_decidir", args=[self.conta.pk]), {"decisao": "APROVADO", "ciclo": 1})
                self.assertEqual(resposta.status_code, 403)
        self.assertFalse(self.conta.aprovacoes.exists())

    def test_22_23_25_26_malote_aceita_so_aprovada_uma_unica_vez_e_nao_paga(self):
        self.enviar(self.conta)
        self.client.force_login(self.pagador)
        tela = reverse("financeiro:relatorios_pagamento")
        self.assertEqual(self.client.get(tela).context["itens_preview"], [])
        self.decidir(self.conta)
        self.assertEqual([item["titulo"] for item in self.client.get(tela).context["itens_preview"]], [self.conta])
        self.emitir_malote(self.conta)
        self.emitir_malote(self.conta)
        malote = RelatorioPagamento.objects.get()
        self.assertEqual(malote.itens.get().titulo, self.conta)
        self.conta.refresh_from_db()
        self.assertEqual(self.conta.status, Status.APROVADO)
        self.assertFalse(Pagamento.objects.exists())

        registrar_pagamento(titulo=self.conta, usuario=self.pagador)
        self.conta.refresh_from_db()
        self.assertEqual(self.conta.status, Status.PAGO)
        self.emitir_malote(self.conta)
        self.assertEqual(RelatorioPagamento.objects.count(), 1)

    def test_24_malote_reune_contas_de_obras_diferentes(self):
        outra = self.contas(self.emitir(obra=self.outra_obra, preco="250.00")).get()
        for conta in (self.conta, outra):
            self.aprovar(conta)
        self.emitir_malote(self.conta, outra)
        malote = RelatorioPagamento.objects.get()
        self.assertEqual((malote.quantidade_itens, malote.valor_total), (2, Decimal("1250.00")))
        self.assertEqual(malote.itens.values("titulo__obra").distinct().count(), 2)

    def test_27_alteracao_relevante_invalida_aprovacao_e_item_do_malote_sem_reenviar(self):
        self.aprovar(self.conta)
        self.emitir_malote(self.conta)
        atualizar_titulo(self.conta, usuario=self.editor, dados={"desconto": Decimal("10.00")})
        self.conta.refresh_from_db()
        self.assertEqual(self.conta.status, Status.PREVISTA)
        self.assertIsNone(self.conta.conferido_em)
        self.assertEqual(self.conta.ciclo_aprovacao, 1)
        self.assertEqual(self.conta.aprovacoes.get().decisao, "APROVADO")
        item = self.conta.itens_relatorio_pagamento.get()
        self.assertIsNotNone(item.invalidado_em)
        self.assertEqual(item.valor, Decimal("1000.00"))
        with self.assertRaises(ValidationError):
            registrar_pagamento(titulo=self.conta, usuario=self.pagador)

    def test_27b_mudanca_em_compras_invalida_aprovacao(self):
        self.aprovar(self.conta)
        self.pedido.refresh_from_db()
        self.pedido.frete, self.pedido.valor_total = Decimal("50.00"), Decimal("1050.00")
        self.pedido.save()
        self.conta.refresh_from_db()
        self.assertEqual((self.conta.status, self.conta.valor_original), (Status.PREVISTA, Decimal("1050.00")))
        self.assertIn("1.000,00 para R$ 1.050,00", " ".join(p["texto"] for p in self.conta.pendencias_origem))

    def test_28_39_devolucao_exige_justificativa_e_volta_a_conferencia_com_historico(self):
        anexar_documentos(self.conta, arquivos=[pdf()], tipo="NOTA_FISCAL", usuario=self.editor)
        for indice, decisao in enumerate(("REJEITADO", "CORRECAO_SOLICITADA"), start=1):
            with self.subTest(decisao):
                self.enviar(self.conta)
                with self.assertRaises(ValidationError):
                    self.decidir(self.conta, decisao, observacao=" ")
                self.decidir(self.conta, decisao, observacao="Boleto vencido.")
                self.conta.refresh_from_db()
                self.assertTrue(self.conta.em_conferencia)
                self.assertTrue(self.conta.get_status_display().startswith("Em conferência · "))
                self.assertIsNone(self.conta.conferido_em)
                self.assertEqual(self.conta.anexos.count(), 1)
                self.assertEqual(self.conta.aprovacoes.count(), indice)
                with self.assertRaises(ValidationError):
                    enviar_para_aprovacao(self.conta, usuario=self.editor)
        eventos = list(self.conta.historico.order_by("pk").values_list("evento", flat=True))
        for evento in ("CRIADO_INTEGRACAO", "DOCUMENTO_ANEXADO", "CONFERENCIA_FINALIZADA", "ENVIADO_APROVACAO", "REJEITADO", "CORRECAO_SOLICITADA"):
            self.assertIn(evento, eventos)

    def test_lote_aprova_e_devolve_com_a_mesma_justificativa(self):
        contas = [self.conta, self.contas(self.emitir()).get()]
        for conta in contas:
            self.enviar(conta)
        self.client.force_login(self.aprovador)
        url = reverse("financeiro:aprovacoes_lote")
        selecao = [f"{conta.pk}:1" for conta in contas]
        self.client.post(url, {"titulo": selecao, "decisao": "REJEITADO"})
        self.assertFalse(TituloPagar.objects.filter(status=Status.REJEITADO).exists())
        self.client.post(url, {"titulo": selecao, "decisao": "REJEITADO", "observacao": "Aguardar o fechamento."})
        self.assertEqual(TituloPagar.objects.filter(status=Status.REJEITADO).count(), 2)

    def test_29_conta_paga_nao_e_sobrescrita_por_compras(self):
        self.aprovar(self.conta)
        registrar_pagamento(titulo=self.conta, usuario=self.pagador)
        self.pedido.refresh_from_db()
        self.pedido.valor_total = Decimal("1300.00")
        self.pedido.save()
        self.conta.refresh_from_db()
        self.assertEqual((self.conta.status, self.conta.valor_original), (Status.PAGO, Decimal("1000.00")))
        self.assertEqual(self.contas(self.pedido).count(), 1)
        self.assertIn("está paga e não foi modificada", " ".join(p["texto"] for p in self.conta.pendencias_origem))

    def test_29b_novo_parcelamento_com_parcela_paga_mantem_as_contas(self):
        pedido = self.emitir(condicao="2x")
        primeira, segunda = self.contas(pedido)
        self.aprovar(primeira)
        registrar_pagamento(titulo=primeira, usuario=self.pagador)
        pedido.parcelas_previstas.order_by("ordem").first().delete()
        self.assertEqual(list(self.contas(pedido).values_list("pk", flat=True)), [primeira.pk, segunda.pk])
        segunda.refresh_from_db()
        self.assertIn("tratamento financeiro específico", " ".join(p["texto"] for p in segunda.pendencias_origem))

    def test_30_cancelamento_encerra_o_que_nao_e_devido_e_preserva_a_entrega(self):
        cancelar_pedido(pedido=self.pedido, usuario=self.admin, motivo="Desistência")
        self.conta.refresh_from_db()
        self.assertEqual(self.conta.status, Status.CANCELADO)

        pedido = self.emitir(preco="100.00", quantidade="10")
        self.receber(pedido, "NF-PARCIAL", quantidade="4", valor="400")
        cancelar_pedido(pedido=pedido, usuario=self.admin, motivo="Saldo cancelado")
        conta = self.contas(pedido).get()
        self.assertEqual(conta.status, Status.PREVISTA)
        self.assertIn("R$ 400,00 já recebidos", " ".join(p["texto"] for p in conta.pendencias_origem))

        paga = self.contas(self.emitir()).get()
        self.aprovar(paga)
        registrar_pagamento(titulo=paga, usuario=self.pagador)
        cancelar_pedido(pedido=paga.pedido, usuario=self.admin, motivo="Cancelado depois do pagamento")
        paga.refresh_from_db()
        self.assertEqual(paga.status, Status.PAGO)
        self.assertEqual(paga.pagamento.status, Pagamento.Status.EFETIVADO)

    def test_cancelamento_deliberado_do_financeiro_nao_e_desfeito_pela_sincronizacao(self):
        cancelar_titulo(self.conta, usuario=self.editor, motivo="Pago por outro meio")
        self.pedido.save()
        self.assertFalse(self.contas(self.pedido).exists())

    @override_settings(CONTROLE_GLOBAL_URL="http://cg.teste", CONTROLE_GLOBAL_SEGREDO="segredo-sintetico")
    def test_35_controle_global_so_recebe_depois_da_aprovacao(self):
        resposta = mock.Mock(status_code=201, headers={}, content=json.dumps({
            "referencia": self.conta.numero, "solicitacao": "SOL-1", "titulo": "TIT-1", "status": "AGUARDANDO_PAGAMENTO",
        }).encode())
        resposta.json.return_value = json.loads(resposta.content)
        with mock.patch("financeiro.services.controle_global.requests.request", return_value=resposta) as chamada:
            with self.captureOnCommitCallbacks(execute=True):
                self.enviar(self.conta)
            chamada.assert_not_called()
            with self.captureOnCommitCallbacks(execute=True):
                self.decidir(self.conta)
            chamada.assert_called_once()
        self.assertEqual(EnvioControleGlobal.objects.get(titulo=self.conta).situacao, EnvioControleGlobal.Situacao.ENVIADO)
        # Sem cancelamento remoto, a conta enviada não é reescrita nem pela tela nem por Compras.
        with self.assertRaisesMessage(ValueError, "Controle Global"):
            atualizar_titulo(self.conta, usuario=self.editor, dados={"desconto": Decimal("1")})
        self.pedido.refresh_from_db()
        self.pedido.valor_total = Decimal("1100")
        self.pedido.save()
        self.conta.refresh_from_db()
        self.assertEqual((self.conta.status, self.conta.valor_original), (Status.APROVADO, Decimal("1000.00")))

    def test_42_acoes_da_conferencia_exigem_permissao_no_servidor(self):
        rotas = {
            "conferencia_detalhe": [self.conta.pk], "conferencia_anexar": [self.conta.pk], "conferencia_enviar_lote": [],
            "conferencia_data_base": [self.conta.pk], "conferencia_parcelamento": [self.conta.pk],
            "conferencia_reabrir": [self.conta.pk], "conferencia_compartilhar": [self.conta.pk],
            "titulo_enviar_aprovacao": [self.conta.pk], "titulo_cancelar": [self.conta.pk],
        }
        for usuario in (self.leitor, self.aprovador, self.pagador):
            self.client.force_login(usuario)
            for rota, args in rotas.items():
                with self.subTest(usuario=usuario.username, rota=rota):
                    self.assertEqual(self.client.post(reverse(f"financeiro:{rota}", args=args)).status_code, 403)
        sem_modulo = get_user_model().objects.create_user("contas-sem-modulo")
        self.client.force_login(sem_modulo)
        self.assertEqual(self.client.get(reverse("financeiro:conferencia")).status_code, 403)


class GrandeFornecedorTests(CenarioCompras, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.criar_dados()

    def setUp(self):
        self.proc = self.processo(grande_fornecedor=True)
        self.fluxo = GrandeFornecedorProcesso.objects.create(processo=self.proc, fornecedor_escolhido=self.fornecedor)

    def parcela(self, ordem, percentual=None, valor=None, **extras):
        return ParcelaGrandeFornecedor.objects.create(
            fluxo=self.fluxo, ordem=ordem, descricao=f"Etapa {ordem}", percentual=percentual, valor=valor, **extras,
        )

    def contratar(self, **cotacao):
        self.cotar(self.proc, **({"preco": "9000.00", "frete": "1000.00"} | cotacao))
        return gerar_pedidos(self.proc, self.admin)

    def contas_gf(self):
        return TituloPagar.objects.filter(origem_detalhe=f"GF {self.proc.numero}").exclude(
            status=Status.CANCELADO,
        ).order_by("parcela_ordem", "pk")

    def vigentes(self):
        return TituloPagar.objects.exclude(status=Status.CANCELADO)

    def test_31_32_34_cronograma_gera_contas_na_contratacao_sem_gatilho_nem_duplicidade(self):
        for ordem, (percentual, gatilho) in enumerate((("30", "ASSINATURA"), ("30", "ENTREGA"), ("40", "INSTALACAO")), start=1):
            self.parcela(ordem, percentual=Decimal(percentual), gatilho=gatilho)
        self.assertFalse(self.vigentes().exists())  # ainda não há contratação
        self.contratar()
        contas = list(self.contas_gf())
        self.assertEqual([c.valor_original for c in contas], [Decimal("3000.00"), Decimal("3000.00"), Decimal("4000.00")])
        self.assertEqual({c.status for c in contas}, {Status.PREVISTA})
        # Os pedidos operacionais não repetem a obrigação contratual.
        self.assertEqual(self.vigentes().count(), 3)

        parcela = self.fluxo.parcelas.first()
        parcela.status = ParcelaGrandeFornecedor.Status.LIBERADO
        parcela.save()
        contas[0].refresh_from_db()
        self.assertEqual((contas[0].status, contas[0].ciclo_aprovacao), (Status.PREVISTA, 0))
        # A conta de um gatilho ainda não cumprido pode ser conferida e enviada.
        self.enviar(contas[2])
        self.assertEqual(self.contas_gf().get(pk=contas[2].pk).status, Status.AGUARDANDO_APROVACAO)

    def test_33_rateio_gera_uma_conta_por_beneficiario_e_o_saldo(self):
        montador = Fornecedor.objects.create(nome="Montador sintético", documento="22.333.444/0001-81")
        parcela = self.parcela(1, percentual=Decimal("100"), data_prevista=date(2027, 5, 1))
        RateioParcelaGrandeFornecedor.objects.create(
            parcela=parcela, fornecedor=montador, beneficiario_nome=montador.nome, documento=montador.documento,
            valor=Decimal("2500.00"), forma_pagamento="PIX", data_vencimento=date(2027, 5, 10),
        )
        self.contratar()
        rateio, saldo = self.contas_gf().order_by("valor_original")
        self.assertEqual((rateio.fornecedor, rateio.valor_original, rateio.vencimento, rateio.meio_pagamento),
                         (montador, Decimal("2500.00"), date(2027, 5, 10), "PIX"))
        self.assertEqual((saldo.valor_original, saldo.vencimento), (Decimal("7500.00"), date(2027, 5, 1)))
        self.assertIn("Defina o beneficiário do saldo", " ".join(p["texto"] for p in saldo.pendencias_origem))

    def test_rota_de_rateio_grava_beneficiario_e_forma_de_pagamento(self):
        parcela = self.parcela(1, percentual=Decimal("100"))
        self.client.force_login(self.admin)
        self.client.post(reverse("compras:gf_incluir_rateio", args=[self.proc.pk, parcela.pk]), {
            "fornecedor": self.fornecedor.pk, "beneficiario_nome": "Fornecedor sintético", "documento": "11.222.333/0001-81",
            "valor": "100.00", "data_vencimento": "2027-05-10", "forma_pagamento": "PIX",
        })
        self.assertEqual(parcela.rateios.get().forma_pagamento, "PIX")

    def test_contratacao_sem_cronograma_usa_as_parcelas_do_pedido(self):
        pedido, = self.contratar(condicao="2x")
        self.assertValores(pedido, "5000.00", "5000.00")
        # O cronograma cadastrado depois assume a obrigação, sem somar às contas do pedido.
        self.parcela(1, percentual=Decimal("100"))
        self.assertEqual(self.vigentes().get().valor_original, Decimal("10000.00"))


class OutrasOrigensTests(CenarioCompras, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.criar_dados()

    def test_36_37_avulsa_e_reembolso_mantem_envio_imediato_para_aprovacao(self):
        for classificacao in ("OUTRO", "REEMBOLSO"):
            with self.subTest(classificacao):
                conta, = criar_titulos_manuais(
                    usuario=self.editor, obra=self.obra, fornecedor=self.fornecedor, plano_financeiro=self.apropriacao,
                    vencimento=date(2027, 1, 5), valor_original=Decimal("80.00"), tipo_pagamento=classificacao,
                    descricao="Despesa sintética", especificacao_pagamento="Despesa sintética", meio_pagamento="BOLETO",
                )
                self.assertEqual((conta.status, conta.ciclo_aprovacao), (Status.AGUARDANDO_APROVACAO, 1))
                self.decidir(conta)
                registrar_pagamento(titulo=conta, usuario=self.pagador)
                conta.refresh_from_db()
                self.assertEqual(conta.status, Status.PAGO)

    def test_38_mao_de_obra_mantem_referencia_unica(self):
        dados = dict(
            referencia="MEDICAO:1", fornecedor=self.fornecedor, obra=self.obra, vencimento=date(2027, 1, 5),
            descricao="Medição sintética",
        )
        primeira = sincronizar_conta_mao_obra(valor=Decimal("700"), **dados)
        segunda = sincronizar_conta_mao_obra(valor=Decimal("750"), **dados)
        self.assertEqual(primeira.pk, segunda.pk)
        segunda.refresh_from_db()
        self.assertEqual(segunda.valor_original, Decimal("750"))
        self.assertFalse(segunda.exige_conferencia)


class PaginasTests(CenarioCompras, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.criar_dados()

    def setUp(self):
        self.em_conferencia = self.contas(self.emitir(preco="100.00")).get()
        self.aguardando = self.contas(self.emitir(preco="200.00", obra=self.outra_obra)).get()
        self.enviar(self.aguardando)
        self.aprovada = self.contas(self.emitir(preco="300.00")).get()
        self.aprovar(self.aprovada)
        self.paga = self.contas(self.emitir(preco="400.00")).get()
        self.aprovar(self.paga)
        self.emitir_malote(self.paga)
        registrar_pagamento(titulo=self.paga, usuario=self.pagador)

    def test_43_painel_confere_com_as_listagens(self):
        self.client.force_login(self.admin)
        indicadores = self.client.get(reverse("financeiro:dashboard")).context["indicadores"]
        lista = reverse("financeiro:titulos")
        for indicador, status, valor in (
            ("conferencia", "CONFERENCIA", "100.00"), ("aprovacao", "AGUARDANDO_APROVACAO", "200.00"), ("aprovado", "APROVADO", "300.00"),
        ):
            with self.subTest(indicador):
                contas = list(self.client.get(lista, {"status": status}).context["page_obj"])
                self.assertEqual(sum(conta.saldo_aberto for conta in contas), Decimal(valor))
                self.assertEqual(indicadores[indicador], {"valor": Decimal(valor), "quantidade": len(contas)})
        fila = self.client.get(reverse("financeiro:conferencia"))
        self.assertEqual(fila.context["resumo"], {"quantidade": 1, "valor": Decimal("100.00")})
        self.assertEqual(indicadores["pago"], {"valor": Decimal("400.00"), "quantidade": 1})

    def test_compromissos_e_analises_seguem_as_mesmas_contas(self):
        self.decidir(self.aguardando, "REJEITADO", "Documento ilegível.")
        salvar_conferencia(
            self.em_conferencia, usuario=self.admin, motivo="Encargo do boleto.",
            dados={"vencimento": timezone.localdate(), "juros": Decimal("5.00")},
        )
        self.client.force_login(self.admin)
        totais = self.client.get(reverse("financeiro:compromissos")).context["totais"]
        self.assertEqual(totais["em_conferencia_ou_aprovacao"], Decimal("305.00"))
        self.assertEqual((totais["aprovado_a_pagar"], totais["pago_efetivado"]), (Decimal("300.00"), Decimal("400.00")))
        analises = self.client.get(reverse("financeiro:analises")).context
        self.assertEqual((analises["total_aberto"], analises["total_realizado"]), (Decimal("605.00"), Decimal("400.00")))

    def test_previsao_de_conta_reprovada_nao_volta_a_ser_somada(self):
        previsao = PrevisaoFinanceira.objects.create(
            descricao="Parcela sintética", valor_previsto=Decimal("200.00"), data_prevista=timezone.localdate(),
            obra=self.outra_obra, origem=PrevisaoFinanceira.Origem.MANUAL,
        )
        TituloPagar.objects.filter(pk=self.aguardando.pk).update(previsao_origem=previsao)
        self.decidir(self.aguardando, "REJEITADO", "Documento ilegível.")
        self.assertFalse(previsoes_independentes().filter(pk=previsao.pk).exists())

    def test_44_45_paginas_do_financeiro_abrem_para_cada_perfil(self):
        rotas = [
            (nome, []) for nome in (
                "dashboard", "conferencia", "aprovacoes", "titulos", "agenda", "relatorios_pagamento", "pagamentos", "compromissos",
                "liberacoes", "previsoes", "previsao_nova", "indicadores", "analises", "gastos", "titulo_novo",
                "plano_financeiro", "despesas_recorrentes",
            )
        ] + [
            ("titulo_detalhe", [conta.pk]) for conta in (self.em_conferencia, self.aguardando, self.aprovada, self.paga)
        ] + [("conferencia_detalhe", [self.em_conferencia.pk]), ("pagamento_novo", [self.aprovada.pk])]
        self.client.force_login(self.admin)
        for nome, args in rotas:
            with self.subTest(rota=nome):
                self.assertEqual(self.client.get(reverse(f"financeiro:{nome}", args=args), follow=True).status_code, 200)
        self.client.force_login(self.leitor)
        for nome, args in rotas:
            with self.subTest(perfil="leitor", rota=nome):
                self.assertIn(self.client.get(reverse(f"financeiro:{nome}", args=args), follow=True).status_code, {200, 403})

    def test_29_listagens_nao_multiplicam_consultas(self):
        self.client.force_login(self.admin)
        for rota in ("conferencia", "aprovacoes", "titulos", "relatorios_pagamento", "dashboard"):
            with self.subTest(rota):
                url = reverse(f"financeiro:{rota}")
                self.client.get(url)
                with CaptureQueriesContext(connection) as consultas:
                    self.client.get(url)
                self.assertLess(len(consultas), 60)
        quantidades = {}
        for etapa in ("antes", "depois"):
            for rota in ("conferencia", "titulos", "aprovacoes"):
                with CaptureQueriesContext(connection) as consultas:
                    self.client.get(reverse(f"financeiro:{rota}"), {"status": "todos"})
                quantidades.setdefault(rota, []).append(len(consultas))
            if etapa == "antes":
                for _ in range(5):
                    self.emitir(condicao="2x")
        for rota, (antes, depois) in quantidades.items():
            self.assertLessEqual(depois, antes + 1, rota)


class ConciliacaoTests(CenarioCompras, TestCase):
    """Pedidos anteriores ao fluxo direto: diagnóstico somente leitura e conciliação explícita."""

    @classmethod
    def setUpTestData(cls):
        cls.criar_dados()

    def executar(self, *args, **opcoes):
        saida, erros = StringIO(), StringIO()
        call_command("conciliar_contas_compras", *args, stdout=saida, stderr=erros, **opcoes)
        return {linha["referencia"]: linha for linha in csv.DictReader(StringIO(saida.getvalue()), delimiter=";")}, erros.getvalue()

    def aplicar(self, **opcoes):
        with TemporaryDirectory() as pasta:
            return self.executar(
                aplicar=True, confirmar_banco=str(connection.settings_dict["NAME"]), usuario=self.admin.username,
                saida=str(Path(pasta) / "relatorio.csv"), **opcoes,
            )

    def legado(self, **cotacao):
        """Pedido antigo, sem nenhuma conta."""
        pedido = self.emitir(**cotacao)
        TituloPagar.objects.filter(pedido=pedido).delete()
        self.tornar_legado(pedido)
        return pedido

    def test_40_pedido_antigo_nao_gera_conta_ao_ser_salvo_nem_no_diagnostico(self):
        pedido = self.legado(condicao="2x")
        pedido.refresh_from_db()
        pedido.save()
        sincronizar_contas_pedido(pedido)
        linhas, erros = self.executar()
        self.assertEqual(linhas[pedido.numero]["decisao"], "APTO")
        self.assertIn("Nenhum dado foi alterado", erros)
        self.assertFalse(TituloPagar.objects.filter(pedido=pedido).exists())
        pedido.refresh_from_db()
        self.assertIsNone(pedido.contas_geradas_em)

    def test_aplicar_gera_somente_os_aptos_e_repetir_nao_duplica(self):
        apto = self.legado(condicao="2x")
        entregue = self.legado(preco="100.00", quantidade="10")
        self.receber(entregue, "NF-ANTIGA", quantidade="4", valor="400")
        for _ in range(2):
            self.aplicar()
            self.assertValores(apto, "500.00", "500.00")
            self.assertEqual(set(self.contas(apto).values_list("status", flat=True)), {Status.PREVISTA})
            self.assertFalse(self.contas(entregue).exists())
        linhas, _ = self.executar()
        self.assertEqual(linhas[entregue.numero]["decisao"], "REVISAR")
        self.assertEqual(linhas[apto.numero]["decisao"], "SEM ACAO")
        self.aplicar(revisado=True, pedido=[entregue.numero])
        self.assertValores(entregue, "1000.00")

    def test_conta_integral_aprovada_e_adotada_sem_perder_ajustes_do_financeiro(self):
        pedido = self.emitir()
        conta = self.contas(pedido).get()
        salvar_conferencia(conta, usuario=self.editor, dados={"plano_financeiro": self.outra_apropriacao})
        self.aprovar(conta, vencimento=date(2027, 8, 1))
        self.tornar_legado(pedido)
        self.aplicar()
        conta.refresh_from_db()
        self.assertEqual(
            (conta.status, conta.plano_financeiro, conta.vencimento, conta.valor_contratado),
            (Status.APROVADO, self.outra_apropriacao, date(2027, 8, 1), Decimal("1000.00")),
        )
        self.assertEqual(self.contas(pedido).get(), conta)

    def test_conta_paga_integral_permanece_e_nada_e_recriado(self):
        pedido = self.emitir()
        conta = self.contas(pedido).get()
        self.aprovar(conta)
        registrar_pagamento(titulo=conta, usuario=self.pagador)
        self.tornar_legado(pedido)
        linhas, _ = self.executar()
        self.assertIn("Já existe pagamento efetivado", linhas[pedido.numero]["diagnostico"])
        self.aplicar()
        conta.refresh_from_db()
        self.assertEqual(conta.status, Status.PAGO)
        self.assertEqual(self.contas(pedido).count(), 1)

    def test_conta_parcial_de_recebimento_exige_revisao_e_gera_so_o_saldo(self):
        pedido = self.legado(preco="100.00", quantidade="10")
        TituloPagar.objects.create(
            numero="FIN-PARCIAL", pedido=pedido, origem=TituloPagar.Origem.COMPRA, referencia_externa="COMPRA_LIBERACAO:999",
            valor_original=Decimal("400"), status=Status.PAGO, descricao="Entrega antiga",
        )
        self.aplicar()
        self.assertEqual(self.contas(pedido).count(), 1)
        with self.assertRaisesMessage(CommandError, "--revisado exige"):
            self.aplicar(revisado=True)
        self.aplicar(revisado=True, pedido=[pedido.numero])
        self.assertEqual(sorted(self.contas(pedido).values_list("valor_original", flat=True)), [Decimal("400"), Decimal("600")])

    def test_diagnostico_identifica_casos_ambiguos_e_a_aplicacao_em_massa_nao_os_altera(self):
        duplicado = self.emitir()
        self.tornar_legado(duplicado)
        TituloPagar.objects.create(
            numero="FIN-DUPLICADO", pedido=duplicado, origem=TituloPagar.Origem.COMPRA, valor_original=Decimal("1000"),
            descricao="Conta repetida",
        )
        composicao = self.legado()
        PedidoCompra.objects.filter(pk=composicao.pk).update(frete=Decimal("55"))
        parcelas = self.legado()
        ParcelaPrevistaPedido.objects.create(pedido=parcelas, ordem=1, valor=Decimal("700"), descricao="Sinal")
        ParcelaPrevistaPedido.objects.create(pedido=parcelas, ordem=2, valor=Decimal("100"), descricao="Final")
        cancelado = self.legado()
        PedidoCompra.objects.filter(pk=cancelado.pk).update(status=PedidoCompra.Status.CANCELADO)
        antecipado = self.legado()
        LiberacaoFinanceiraPedido.objects.create(
            pedido=antecipado, tipo=LiberacaoFinanceiraPedido.Tipo.ANTECIPACAO, referencia="SINAL", valor=Decimal("100"),
        )
        solta = TituloPagar.objects.create(
            numero="FIN-SOLTA", origem=TituloPagar.Origem.COMPRA, valor_original=Decimal("50"), descricao="Sem pedido",
        )
        antes = TituloPagar.objects.count()
        _, resumo = self.aplicar()
        self.assertIn("1  Pedido cancelado", resumo)
        linhas, _ = self.executar()
        for pedido, decisao, diagnostico in (
            (duplicado, "BLOQUEADO", "excedem o valor contratado"), (composicao, "REVISAR", "subtotal − descontos + frete"),
            (parcelas, "REVISAR", "não somam o total"), (cancelado, "SEM ACAO", "Pedido cancelado"),
            (antecipado, "REVISAR", "antecipação"),
        ):
            with self.subTest(diagnostico):
                self.assertEqual(linhas[pedido.numero]["decisao"], decisao)
                self.assertIn(diagnostico, linhas[pedido.numero]["diagnostico"])
        self.assertIn("sem vínculo", linhas[solta.numero]["diagnostico"])
        self.assertEqual(TituloPagar.objects.count(), antes)

    def test_aplicar_exige_banco_relatorio_e_usuario(self):
        for opcoes, mensagem in (
            ({}, "--confirmar-banco"), ({"confirmar_banco": "outro"}, "--confirmar-banco"),
            ({"confirmar_banco": str(connection.settings_dict["NAME"])}, "--saida"),
            ({"confirmar_banco": str(connection.settings_dict["NAME"]), "saida": "x.csv", "usuario": "inexistente"}, "--usuario"),
        ):
            with self.subTest(mensagem), self.assertRaisesMessage(CommandError, mensagem):
                self.executar(aplicar=True, **opcoes)


class ConcorrenciaTests(CenarioCompras, TransactionTestCase):
    """41: só roda em banco com bloqueio de linha (MySQL)."""

    def simultaneo(self, *acoes):
        barreira = Barrier(len(acoes))

        def executar(acao):
            close_old_connections()
            try:
                barreira.wait(timeout=10)
                return acao()
            except (ValidationError, ValueError) as erro:
                return erro
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(acoes)) as pool:
            return [futuro.result(timeout=60) for futuro in [pool.submit(executar, acao) for acao in acoes]]

    @skipUnlessDBFeature("has_select_for_update")
    def test_41_emissao_e_sincronizacao_simultaneas_geram_uma_conta_por_parcela(self):
        self.criar_dados()
        processo = self.processo()
        self.cotar(processo, condicao="3x")
        self.simultaneo(*[lambda: gerar_pedidos(processo, self.admin)] * 2)
        pedido = PedidoCompra.objects.get(processo=processo)
        self.simultaneo(*[lambda: list(sincronizar_contas_pedido(pedido))] * 3)
        self.assertEqual(TituloPagar.objects.filter(pedido=pedido).count(), 3)
        self.assertEqual(sum(self.contas(pedido).values_list("valor_original", flat=True)), Decimal("1000.00"))

    @skipUnlessDBFeature("has_select_for_update")
    def test_41_decisoes_envios_e_malotes_simultaneos_valem_uma_vez(self):
        self.criar_dados()
        conta = self.contas(self.emitir()).get()
        self.conferir(conta)
        self.simultaneo(*[lambda: enviar_para_aprovacao(conta, usuario=self.editor)] * 2)
        conta.refresh_from_db()
        self.assertEqual(conta.ciclo_aprovacao, 1)
        resultados = self.simultaneo(*[lambda: self.decidir(TituloPagar.objects.get(pk=conta.pk))] * 2)
        self.assertEqual(sum(isinstance(resultado, ValidationError) for resultado in resultados), 1)
        aprovacao = conta.aprovacoes.get()

        def emitir():
            cliente = self.client_class()
            cliente.force_login(self.pagador)
            return cliente.post(reverse("financeiro:relatorio_pagamento_emitir"), {
                "aprovacoes": [aprovacao.pk], f"meio_{aprovacao.pk}": "BOLETO",
            }).status_code

        self.simultaneo(emitir, emitir)
        self.assertEqual(conta.itens_relatorio_pagamento.count(), 1)
        self.simultaneo(*[lambda: registrar_pagamento(titulo=TituloPagar.objects.get(pk=conta.pk), usuario=self.pagador)] * 2)
        self.assertEqual(Pagamento.objects.filter(titulo=conta).count(), 1)


class MigracaoTests(TransactionTestCase):
    """47: aplica as migrations novas sobre a estrutura anterior, com histórico gravado."""

    ANTES = [("compras", "0044_solicitacoes_recebimentos"), ("financeiro", "0019_merge_20261207_0915")]
    DEPOIS = [("compras", "0045_contas_geradas_na_emissao"), ("financeiro", "0021_envio_resultado_incerto")]

    def migrar(self, alvo):
        executor = MigrationExecutor(connection)
        executor.migrate(alvo)
        return MigrationExecutor(connection).loader.project_state(alvo).apps

    @skipUnless(MigrationLoader(None, ignore_no_migrations=True).migrated_apps >= {"compras", "financeiro"}, "Banco de teste criado sem migrations.")
    def test_47_migrations_preservam_o_historico_e_sao_reversiveis(self):
        self.addCleanup(self.migrar, self.DEPOIS)
        apps = self.migrar(self.ANTES)
        obra = apps.get_model("obras", "Obra").objects.create(nome="Obra histórica", codigo="MIG-1")
        fornecedor = apps.get_model("cadastros", "Fornecedor").objects.create(nome="Fornecedor histórico")
        processo = apps.get_model("compras", "ProcessoCompra").objects.create(numero="PC-MIG", titulo="Histórico", obra=obra)
        pedido = apps.get_model("compras", "PedidoCompra").objects.create(
            numero="PED-MIG", processo=processo, obra=obra, fornecedor=fornecedor, valor_total=Decimal("500"),
        )
        for numero, status in (("FIN-MIG-1", Status.PAGO), ("FIN-MIG-2", Status.APROVADO)):
            apps.get_model("financeiro", "TituloPagar").objects.create(
                numero=numero, descricao="Conta histórica", pedido_id=pedido.pk, origem="COMPRA", status=status,
                valor_original=Decimal("250"),
            )
        antes = list(apps.get_model("financeiro", "TituloPagar").objects.order_by("pk").values())
        for titulo, erro in zip(antes, ("Controle Global indisponível: ReadTimeout.", "Obra não cadastrada.")):
            apps.get_model("financeiro", "EnvioControleGlobal").objects.create(
                titulo_id=titulo["id"], referencia=titulo["numero"], situacao="ERRO", tentativas=1, ultimo_erro=erro,
            )

        self.migrar(self.DEPOIS)
        self.assertEqual(
            list(EnvioControleGlobal.objects.order_by("referencia").values_list("resultado_incerto", flat=True)), [True, False],
        )
        self.assertIsNone(PedidoCompra.objects.get(pk=pedido.pk).contas_geradas_em)
        for registro in antes:
            self.assertEqual(TituloPagar.objects.filter(pk=registro["id"]).values(*registro).get(), registro)
        self.assertEqual(TituloPagar.objects.get(numero="FIN-MIG-1").dados_origem, {})

        apps = self.migrar(self.ANTES)
        self.assertEqual(list(apps.get_model("financeiro", "TituloPagar").objects.order_by("pk").values()), antes)
