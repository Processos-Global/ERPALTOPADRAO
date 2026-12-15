"""Riscos de publicação: pedidos históricos, conciliação, Controle Global e malote.

Dados sintéticos. As chamadas ao Controle Global são simuladas.
"""
import json
from datetime import date
from decimal import Decimal
from unittest import mock

import requests
from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from cadastros.models import Fornecedor
from compras.models import GrandeFornecedorProcesso, ParcelaGrandeFornecedor, ParcelaPrevistaPedido, PedidoCompra
from compras.services.pedidos import cancelar_pedido, gerar_pedidos
from financeiro.models import EnvioControleGlobal, LiberacaoFinanceiraPedido, RelatorioPagamento, TituloPagar
from financeiro.services.aprovacoes import enviar_para_aprovacao
from financeiro.services.conciliacao import Decisao, conciliar, contratacoes_sem_cobertura, diagnosticar
from financeiro.services.conferencia import envio_externo_ativo, resolver_pendencias_origem
from financeiro.services.controle_global import enviar_titulo, tratar_envio_pendente
from financeiro.services.liberacoes import autorizar_liberacao
from financeiro.services.pagamentos import registrar_pagamento
from financeiro.services.titulos import atualizar_titulo, cancelar_titulo
from financeiro.test_contas_de_compras import CenarioCompras

Status = TituloPagar.Status
CG = override_settings(CONTROLE_GLOBAL_URL="http://cg.teste", CONTROLE_GLOBAL_SEGREDO="segredo-sintetico")
HTTP = "financeiro.services.controle_global.requests.request"


def resposta_cg(conta, status=201, **dados):
    dados = {"referencia": conta.numero, "solicitacao": "SOL-1", "titulo": "TIT-1", "status": "AGUARDANDO_PAGAMENTO", **dados}
    resposta = mock.Mock(status_code=status, headers={}, content=json.dumps(dados).encode())
    resposta.json.return_value = dados
    return resposta


class Base(CenarioCompras, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.criar_dados()

    def diagnostico(self, pedido):
        return diagnosticar(numeros=[pedido.numero])[0]

    def conciliar(self, pedido, revisado=True):
        return conciliar(self.diagnostico(pedido), usuario=self.admin, revisado=revisado)

    def legado(self, **cotacao):
        """Estado real de produção: pedido antigo com a previsão integral ainda em aberto."""
        pedido = self.emitir(**cotacao)
        self.tornar_legado(pedido)
        return pedido

    def receber_legado(self, pedido, numero, *, quantidade, valor, status=Status.PAGO):
        """Recebimento do fluxo anterior: cancela a previsão e cria a conta da nota."""
        recebimento = self.receber(pedido, numero, quantidade=quantidade, valor=valor)
        for conta in TituloPagar.objects.filter(pedido=pedido, status=Status.PREVISTA, recebimento=None):
            conta.status, conta.cancelado_em = Status.CANCELADO, timezone.now()
            conta.save()
            conta.historico.create(evento="SUBSTITUIDO_RECEBIMENTO", descricao="Previsão substituída.")
        liberacao = LiberacaoFinanceiraPedido.objects.create(
            pedido=pedido, recebimento=recebimento, tipo="RECEBIMENTO", referencia=f"RECEBIMENTO:{recebimento.pk}",
            valor=Decimal(valor), valor_origem=Decimal(valor), status="AUTORIZADA",
        )
        liberacao.titulo = TituloPagar.objects.create(
            numero=f"FIN-{numero}", pedido=pedido, recebimento=recebimento, obra=pedido.obra, fornecedor=pedido.fornecedor,
            origem="COMPRA", referencia_externa=f"COMPRA_LIBERACAO:{liberacao.pk}", descricao=numero,
            valor_original=Decimal(valor), status=status,
        )
        liberacao.save()
        return liberacao.titulo

    def sem_cobertura(self):
        return set(contratacoes_sem_cobertura())


class MaloteFormaAprovadaTests(Base):
    def setUp(self):
        self.conta = self.contas(self.emitir()).get()
        self.aprovar(self.conta)
        self.client.force_login(self.pagador)

    def emitir_com(self, **extras):
        aprovacao = self.conta.aprovacoes.get()
        return self.client.post(reverse("financeiro:relatorio_pagamento_emitir"), {"aprovacoes": [aprovacao.pk], **extras})

    def test_emissao_usa_a_forma_aprovada_sem_o_campo_na_tela(self):
        tela = self.client.get(reverse("financeiro:relatorios_pagamento"))
        self.assertNotContains(tela, 'name="meio_')
        self.assertContains(tela, "Boleto")
        self.emitir_com()
        self.assertEqual(RelatorioPagamento.objects.get().itens.get().forma_pagamento, "Boleto")

    def test_requisicao_adulterada_nao_altera_a_forma_aprovada(self):
        antes = TituloPagar.objects.filter(pk=self.conta.pk).values().get()
        self.emitir_com(**{f"meio_{self.conta.aprovacoes.get().pk}": "PIX"})
        self.assertFalse(RelatorioPagamento.objects.exists())
        self.assertEqual(TituloPagar.objects.filter(pk=self.conta.pk).values().get(), antes)

    def test_conta_antiga_sem_forma_volta_para_correcao_e_nao_e_emitida(self):
        TituloPagar.objects.filter(pk=self.conta.pk).update(meio_pagamento="")
        resposta = self.emitir_com()
        self.assertIn("aprovada sem forma de pagamento", " ".join(map(str, get_messages(resposta.wsgi_request))))
        self.assertFalse(RelatorioPagamento.objects.exists())

    def test_conta_sem_forma_nao_e_aprovada(self):
        conta = self.contas(self.emitir()).get()
        self.enviar(conta)
        TituloPagar.objects.filter(pk=conta.pk).update(meio_pagamento="")
        with self.assertRaisesMessage(ValidationError, "forma de pagamento"):
            self.decidir(conta)


class PedidosHistoricosTests(Base):
    def test_saldo_futuro_de_pedido_parcialmente_recebido_e_avisado_e_conciliado(self):
        pedido = self.legado(preco="100.00", quantidade="10")
        self.assertNotIn(pedido.numero, self.sem_cobertura())
        self.receber_legado(pedido, "NF-A", quantidade="4", valor="400")
        self.assertIn(pedido.numero, self.sem_cobertura())
        self.receber(pedido, "NF-B", quantidade="3", valor="300")  # entrega já na versão nova
        self.assertEqual(self.contas(pedido).count(), 1)  # nada é criado sem conciliação
        self.client.force_login(self.editor)
        self.assertEqual(self.client.get(reverse("financeiro:conferencia")).context["pedidos_legados"], 1)

        self.assertEqual(self.diagnostico(pedido).decisao, Decisao.REVISAR)
        self.conciliar(pedido)
        self.assertEqual(sorted(self.contas(pedido).values_list("valor_original", flat=True)), [Decimal("400"), Decimal("600")])
        self.assertNotIn(pedido.numero, self.sem_cobertura())
        saldo = self.contas(pedido).get(status=Status.PREVISTA)
        self.assertEqual((saldo.valor_contratado, saldo.ciclo_aprovacao), (Decimal("600.00"), 0))

    def test_previsao_cancelada_pela_rotina_antiga_de_parcelas_nao_impede_a_conciliacao(self):
        pedido = self.legado(condicao="2x")
        # A sincronização antiga mudava apenas o status, sem data nem evento.
        TituloPagar.objects.filter(pedido=pedido).update(status=Status.CANCELADO)
        self.assertEqual(self.diagnostico(pedido).decisao, Decisao.APTO)
        self.conciliar(pedido, revisado=False)
        self.assertValores(pedido, "500.00", "500.00")
        self.assertEqual(TituloPagar.objects.filter(pedido=pedido).count(), 2)

    def test_conta_cancelada_pelo_financeiro_so_volta_com_revisao(self):
        pedido = self.legado()
        cancelar_titulo(self.contas(pedido).get(), usuario=self.editor, motivo="Pago por outro meio")
        self.assertIn(pedido.numero, self.sem_cobertura())
        diagnostico = self.diagnostico(pedido)
        self.assertIn("CONTA_CANCELADA", diagnostico.situacoes)
        self.assertEqual(diagnostico.decisao, Decisao.REVISAR)
        with self.assertRaises(ValidationError):
            self.conciliar(pedido, revisado=False)
        self.assertFalse(self.contas(pedido).exists())
        self.conciliar(pedido)
        self.assertValores(pedido, "1000.00")

    def test_cancelar_pedido_historico_retira_a_previsao_da_fila(self):
        pedido = self.legado()
        cancelar_pedido(pedido=pedido, usuario=self.admin, motivo="Desistência")
        self.assertFalse(self.contas(pedido).exists())
        self.assertNotIn(pedido.numero, self.sem_cobertura())

    def test_parcela_paga_e_parcela_em_aberto_sao_mantidas(self):
        pedido = self.emitir(condicao="2x")
        paga, aberta = self.contas(pedido)
        self.aprovar(paga)
        registrar_pagamento(titulo=paga, usuario=self.pagador)
        self.tornar_legado(pedido)
        self.assertEqual(self.diagnostico(pedido).decisao, Decisao.APTO)
        self.conciliar(pedido, revisado=False)
        self.assertEqual(list(self.contas(pedido).values_list("pk", "status")), [(paga.pk, Status.PAGO), (aberta.pk, Status.PREVISTA)])

    def test_antecipacao_paga_gera_somente_o_restante(self):
        pedido = self.legado()
        self.contas(pedido).update(status=Status.CANCELADO)
        liberacao = LiberacaoFinanceiraPedido.objects.create(
            pedido=pedido, tipo="ANTECIPACAO", referencia="SINAL", valor=Decimal("300"), valor_origem=Decimal("300"), status="AUTORIZADA",
        )
        TituloPagar.objects.create(
            numero="FIN-SINAL", pedido=pedido, origem="COMPRA", referencia_externa=f"COMPRA_LIBERACAO:{liberacao.pk}",
            valor_original=Decimal("300"), status=Status.PAGO, descricao="Sinal",
        )
        self.assertIn("ANTECIPACAO", self.diagnostico(pedido).situacoes)
        self.conciliar(pedido)
        self.assertEqual(sorted(self.contas(pedido).values_list("valor_original", flat=True)), [Decimal("300"), Decimal("700")])

    def test_conta_paga_menor_que_o_contratado_vira_pendencia_visivel(self):
        pedido = self.emitir()
        conta = self.contas(pedido).get()
        self.aprovar(conta)
        registrar_pagamento(titulo=conta, usuario=self.pagador)
        self.tornar_legado(pedido)
        PedidoCompra.objects.filter(pk=pedido.pk).update(subtotal=Decimal("1200"), valor_total=Decimal("1200"))
        self.assertEqual(self.diagnostico(pedido).decisao, Decisao.REVISAR)
        self.conciliar(pedido)
        conta.refresh_from_db()
        self.assertEqual((conta.status, conta.valor_original), (Status.PAGO, Decimal("1000.00")))
        self.assertIn("alteracao_travada", {p["codigo"] for p in conta.pendencias_origem})

    def test_composicao_divergente_nao_deixa_o_pedido_sem_saida(self):
        pedido = self.legado()
        TituloPagar.objects.filter(pedido=pedido).delete()
        PedidoCompra.objects.filter(pk=pedido.pk).update(frete=Decimal("55"))
        self.assertEqual(self.diagnostico(pedido).decisao, Decisao.REVISAR)
        self.conciliar(pedido)
        self.assertValores(pedido, "1000.00")
        self.assertIn("subtotal − descontos + frete", " ".join(p["texto"] for p in self.contas(pedido).get().pendencias_origem))

    def test_parcelas_automaticas_desatualizadas_sao_recalculadas(self):
        pedido = self.legado(condicao="2x")
        TituloPagar.objects.filter(pedido=pedido).delete()
        ParcelaPrevistaPedido.objects.filter(pedido=pedido).update(valor=Decimal("600"))
        self.assertEqual(self.diagnostico(pedido).decisao, Decisao.REVISAR)
        self.conciliar(pedido)
        self.assertValores(pedido, "500.00", "500.00")

    @CG
    def test_conta_historica_ja_enviada_ao_controle_global_nao_e_tocada(self):
        pedido = self.emitir()
        conta = self.contas(pedido).get()
        self.enviar(conta)
        with mock.patch(HTTP, return_value=resposta_cg(conta)), self.captureOnCommitCallbacks(execute=True):
            self.decidir(conta)
        self.tornar_legado(pedido)
        self.conciliar(pedido, revisado=False)
        conta.refresh_from_db()
        self.assertEqual((conta.status, conta.valor_original), (Status.APROVADO, Decimal("1000.00")))
        self.assertEqual(self.contas(pedido).count(), 1)


class GrandeFornecedorHistoricoTests(Base):
    def setUp(self):
        self.proc = self.processo(grande_fornecedor=True)
        self.fluxo = GrandeFornecedorProcesso.objects.create(processo=self.proc, fornecedor_escolhido=self.fornecedor)

    def contratar_legado(self, *, cronograma=True):
        """O fluxo anterior mantinha contas do pedido e do cronograma para a mesma contratação."""
        self.cotar(self.proc, preco="1000.00")
        pedido, = gerar_pedidos(self.proc, self.admin)
        if cronograma:
            for ordem in (1, 2):
                ParcelaGrandeFornecedor.objects.create(fluxo=self.fluxo, ordem=ordem, descricao=f"Etapa {ordem}", percentual=50)
        self.tornar_legado(pedido)
        TituloPagar.objects.filter(origem="GRANDE_FORNECEDOR").update(dados_origem={}, valor_contratado=None, pedido=None)
        TituloPagar.objects.filter(pedido=pedido).update(status=Status.PREVISTA, cancelado_em=None)
        return pedido

    def vigentes(self):
        return TituloPagar.objects.exclude(status=Status.CANCELADO)

    def test_contas_em_dobro_nao_avancam_e_sao_unificadas_na_conciliacao(self):
        pedido = self.contratar_legado()
        self.assertEqual(sum(self.vigentes().values_list("valor_original", flat=True)), Decimal("2000.00"))
        conta = self.vigentes().first()
        self.conferir(conta)
        with self.assertRaisesMessage(ValidationError, "conciliad"):
            enviar_para_aprovacao(conta, usuario=self.editor)
        TituloPagar.objects.filter(pk=conta.pk).update(conferido_em=None, conferido_por=None, conferencia="NAO_CONFERIDO")
        self.assertEqual(self.diagnostico(pedido).decisao, Decisao.REVISAR)
        self.conciliar(pedido)
        self.assertEqual(list(self.vigentes().values_list("origem", "valor_original")), [("GRANDE_FORNECEDOR", Decimal("500.00"))] * 2)

    def test_cronograma_parcialmente_pago_prevalece_sobre_a_previsao_do_pedido(self):
        pedido = self.contratar_legado()
        primeira = self.vigentes().filter(origem="GRANDE_FORNECEDOR").order_by("parcela_ordem").first()
        TituloPagar.objects.filter(pk=primeira.pk).update(status=Status.PAGO)
        self.conciliar(pedido)
        self.assertEqual(sum(self.vigentes().values_list("valor_original", flat=True)), Decimal("1000.00"))
        self.assertTrue(self.vigentes().filter(pk=primeira.pk, status=Status.PAGO).exists())

    def test_duas_fontes_em_andamento_ficam_bloqueadas(self):
        pedido = self.contratar_legado()
        for origem in ("COMPRA", "GRANDE_FORNECEDOR"):
            TituloPagar.objects.filter(pk=self.vigentes().filter(origem=origem).first().pk).update(status=Status.PAGO)
        self.assertEqual(self.diagnostico(pedido).decisao, Decisao.BLOQUEADO)

    def test_entrega_liberada_com_cronograma_gera_so_o_saldo(self):
        pedido = self.contratar_legado()
        TituloPagar.objects.filter(pedido=pedido).update(status=Status.CANCELADO)
        TituloPagar.objects.create(
            numero="FIN-GF-NF", pedido=pedido, origem="COMPRA", referencia_externa="COMPRA_LIBERACAO:77",
            valor_original=Decimal("400"), status=Status.PAGO, descricao="Entrega antiga",
        )
        self.conciliar(pedido)
        self.assertEqual(sorted(self.vigentes().values_list("valor_original", flat=True)), [Decimal("400"), Decimal("600")])

    def test_salvar_cronograma_antigo_sem_pedido_nao_cancela_as_contas(self):
        parcela = ParcelaGrandeFornecedor.objects.create(fluxo=self.fluxo, ordem=1, descricao="Sinal", valor=Decimal("900"))
        conta = TituloPagar.objects.create(
            numero="FIN-GF-ANTIGA", origem="GRANDE_FORNECEDOR", origem_detalhe=f"GF {self.proc.numero}",
            referencia_externa=f"GF_PARCELA:{parcela.pk}", valor_original=Decimal("900"), status=Status.PREVISTA, descricao="Sinal",
        )
        parcela.save()
        conta.refresh_from_db()
        self.assertEqual(conta.status, Status.PREVISTA)

    def test_novo_pedido_em_contratacao_antiga_espera_a_conciliacao(self):
        pedido = self.contratar_legado()
        antes = set(self.vigentes().values_list("pk", "valor_original"))
        self.cotar(self.proc, preco="300.00", fornecedor=Fornecedor.objects.create(nome="Segundo sintético", documento="33.333.333/0001-91"))
        gerar_pedidos(self.proc, self.admin)
        self.assertEqual(set(self.vigentes().values_list("pk", "valor_original")), antes)
        self.conciliar(pedido)
        self.assertEqual(sum(self.vigentes().values_list("valor_original", flat=True)), Decimal("1300.00"))

    def test_contratacao_antiga_sem_conta_aparece_no_aviso(self):
        self.contratar_legado(cronograma=False)
        TituloPagar.objects.all().delete()
        self.assertEqual(self.sem_cobertura(), {f"GF {self.proc.numero}"})

    def test_liberacao_antiga_nao_soma_ao_cronograma(self):
        pedido = self.contratar_legado()
        liberacao = LiberacaoFinanceiraPedido.objects.create(
            pedido=pedido, tipo="CONDICAO", referencia="MARCO", valor=Decimal("400"), valor_origem=Decimal("400"),
        )
        with self.assertRaisesMessage(ValidationError, "cronograma"):
            autorizar_liberacao(liberacao, usuario=self.admin)


@CG
class AlteracaoAposAprovacaoTests(Base):
    def setUp(self):
        self.pedido = self.emitir()
        self.conta = self.contas(self.pedido).get()
        self.enviar(self.conta)

    def aprovar_com(self, **http):
        with mock.patch(HTTP, **http) as chamada, self.captureOnCommitCallbacks(execute=True):
            self.decidir(self.conta)
        self.conta.refresh_from_db()
        return chamada

    def alterar_pedido(self, total="1100"):
        self.pedido.refresh_from_db()
        self.pedido.valor_total = Decimal(total)
        self.pedido.save()
        self.conta.refresh_from_db()

    def test_envio_sem_resposta_conclusiva_bloqueia_a_reescrita(self):
        sem_json = mock.Mock(status_code=201, headers={}, content=b"<html>")
        sem_json.json.side_effect = ValueError
        erro_500 = mock.Mock(status_code=500, headers={}, content=b"")
        erro_500.json.side_effect = ValueError
        self.aprovar_com(side_effect=requests.ReadTimeout())
        for http in ({"side_effect": requests.ConnectionError()}, {"return_value": sem_json}, {"return_value": erro_500}):
            with mock.patch(HTTP, **http):
                enviar_titulo(self.conta.pk)
            self.assertTrue(envio_externo_ativo(self.conta))
        with self.assertRaisesMessage(ValueError, "Controle Global"):
            atualizar_titulo(self.conta, usuario=self.editor, dados={"desconto": Decimal("1")})
        self.alterar_pedido()
        self.assertEqual((self.conta.status, self.conta.valor_original), (Status.APROVADO, Decimal("1000.00")))
        self.assertIn("alteracao_travada", {p["codigo"] for p in self.conta.pendencias_origem})

    def test_recusa_definitiva_libera_a_correcao_e_o_reenvio_leva_os_dados_novos(self):
        self.aprovar_com(return_value=resposta_cg(self.conta, 422, erro="Fornecedor inválido."))
        self.assertFalse(envio_externo_ativo(self.conta))
        self.alterar_pedido()
        self.assertEqual((self.conta.status, self.conta.valor_original), (Status.PREVISTA, Decimal("1100.00")))
        self.enviar(self.conta)
        chamada = self.aprovar_com(return_value=resposta_cg(self.conta))
        self.assertEqual(json.loads(chamada.call_args.kwargs["data"])["valor"], "1100.00")

    def test_conta_fica_travada_durante_o_envio(self):
        travas = []

        def cg(*args, **kwargs):
            travas.append(envio_externo_ativo(self.conta))
            return resposta_cg(self.conta, 422, erro="Recusado.")

        self.aprovar_com(side_effect=cg)
        with mock.patch(HTTP, side_effect=cg):
            enviar_titulo(self.conta.pk)
        self.assertEqual(travas, [True, True])

    def test_envio_incerto_de_conta_que_deixou_a_aprovacao_e_apenas_consultado(self):
        self.aprovar_com(side_effect=requests.ReadTimeout())
        TituloPagar.objects.filter(pk=self.conta.pk).update(status=Status.PREVISTA)
        envio = EnvioControleGlobal.objects.select_related("titulo").get()
        with mock.patch(HTTP, return_value=resposta_cg(self.conta, 200)) as chamada:
            self.assertEqual(tratar_envio_pendente(envio).situacao, "ENVIADO")
        self.assertEqual(chamada.call_args.args[0], "GET")
        self.assertTrue(envio_externo_ativo(self.conta))

        EnvioControleGlobal.objects.update(situacao="ERRO", resultado_incerto=True)
        with mock.patch(HTTP, return_value=resposta_cg(self.conta, 404)):
            tratar_envio_pendente(EnvioControleGlobal.objects.select_related("titulo").get())
        self.assertFalse(envio_externo_ativo(self.conta))

    def test_alteracao_nao_tratada_impede_o_malote_ate_o_registro_do_tratamento(self):
        self.aprovar_com(return_value=resposta_cg(self.conta))
        cancelar_pedido(pedido=self.pedido, usuario=self.admin, motivo="Desistência")
        self.conta.refresh_from_db()
        self.assertEqual(self.conta.status, Status.APROVADO)  # não há cancelamento remoto
        self.emitir_malote(self.conta)
        self.assertFalse(RelatorioPagamento.objects.exists())
        resolver_pendencias_origem(self.conta, usuario=self.editor, observacao="Devido conforme acordo.")
        self.emitir_malote(self.conta)
        self.assertEqual(RelatorioPagamento.objects.count(), 1)

    def test_conta_enviada_e_ja_emitida_em_malote_mantem_o_item_e_abre_pendencia(self):
        self.aprovar_com(return_value=resposta_cg(self.conta))
        self.emitir_malote(self.conta)
        self.alterar_pedido()
        item = self.conta.itens_relatorio_pagamento.get()
        self.assertEqual((item.valor, item.invalidado_em), (Decimal("1000.00"), None))
        self.assertTrue(self.conta.pendencias_origem)
        self.assertEqual(self.contas(self.pedido).count(), 1)

    @override_settings(CONTROLE_GLOBAL_URL="", CONTROLE_GLOBAL_SEGREDO="")
    def test_conta_em_malote_sem_envio_externo_volta_para_conferencia(self):
        self.aprovar_com(side_effect=AssertionError)
        self.emitir_malote(self.conta)
        self.alterar_pedido()
        self.assertEqual(self.conta.status, Status.PREVISTA)
        self.assertIsNotNone(self.conta.itens_relatorio_pagamento.get().invalidado_em)
        with self.assertRaises(ValidationError):
            registrar_pagamento(titulo=self.conta, usuario=self.pagador, data_pagamento=date(2027, 1, 5))
