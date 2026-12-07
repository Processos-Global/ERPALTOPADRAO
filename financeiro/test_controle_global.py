"""Integração Contas a Pagar → Controle Global (dados sintéticos; HTTP simulado)."""
import json
import time
from datetime import date
from decimal import Decimal
from io import StringIO
from unittest import mock

import requests
from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from cadastros.models import Fornecedor
from financeiro.models import EnvioControleGlobal, Pagamento, PlanoFinanceiro, TituloPagar
from financeiro.services.aprovacoes import decidir_titulo
from financeiro.services.controle_global import agendar_envio, assinar, enviar_titulo, montar_payload
from obras.models import Obra
from usuarios.models import ModuloSistema, NivelPermissao, PermissaoModulo

SEGREDO = "segredo-sintetico"
CG = override_settings(CONTROLE_GLOBAL_URL="http://cg.teste", CONTROLE_GLOBAL_SEGREDO=SEGREDO)


def resposta(status, dados):
    r = mock.Mock(status_code=status, content=json.dumps(dados).encode(), headers={})
    r.json.return_value = dados
    return r


@CG
class ControleGlobalTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        modelo = get_user_model()
        cls.aprovador = modelo.objects.create_user(username="cg-aprovador", email="gestor@sintetico.test")
        cls.solicitante = modelo.objects.create_user(username="cg-solicitante", email="solicitante@sintetico.test")
        PermissaoModulo.objects.create(usuario=cls.aprovador, modulo=ModuloSistema.FINANCEIRO, nivel=NivelPermissao.APROVACAO)
        cls.obra = Obra.objects.create(codigo="CG-SINT", nome="Obra sintética CG")
        cls.fornecedor = Fornecedor.objects.create(nome="Fornecedor sintético CG", documento="12.345.678/0001-90", pix="pix@sintetico.test")
        cls.plano = PlanoFinanceiro.objects.create(codigo="CG10", nome="Apropriação sintética")

    def novo_titulo(self, numero="CP-CG-0001"):
        return TituloPagar.objects.create(
            numero=numero, obra=self.obra, fornecedor=self.fornecedor, plano_financeiro=self.plano,
            descricao="Compra sintética", especificacao_pagamento="Itens sintéticos", meio_pagamento="PIX",
            valor_original=Decimal("150.00"), status=TituloPagar.Status.AGUARDANDO_APROVACAO,
            vencimento=date(2027, 1, 10), criado_por=self.solicitante, ciclo_aprovacao=1,
        )

    def aprovar(self, titulo, http):
        with mock.patch("financeiro.services.controle_global.requests.request", **http) as chamada:
            with self.captureOnCommitCallbacks(execute=True):
                decidir_titulo(titulo, usuario=self.aprovador, decisao="APROVADO", ciclo_esperado=1)
        return chamada

    def estado(self, status="AGUARDANDO_PAGAMENTO", **extra):
        return {"referencia": "CP-CG-0001", "solicitacao": "SOL-2026-000001", "titulo": "TIT-2026-000001",
                "status": status, "forma": "PIX", **extra}

    def webhook(self, dados, segredo=SEGREDO, timestamp=None):
        url = reverse("financeiro:controle_global_status")
        corpo = json.dumps(dados).encode()
        timestamp = str(timestamp or int(time.time()))
        return self.client.post(url, data=corpo, content_type="application/json", headers={
            "X-Saari-Timestamp": timestamp,
            "X-Saari-Assinatura": assinar("POST", url, corpo, timestamp, segredo),
        })

    # ------------------------------------------------------------ envio

    def test_aprovacao_envia_ao_controle_global(self):
        titulo = self.novo_titulo()
        chamada = self.aprovar(titulo, {"return_value": resposta(201, self.estado())})

        metodo, url = chamada.call_args.args
        self.assertEqual((metodo, url), ("POST", "http://cg.teste/financeiro/api/erp/titulos/"))
        enviado = json.loads(chamada.call_args.kwargs["data"])
        self.assertEqual(enviado["referencia"], "CP-CG-0001")
        self.assertEqual(enviado["valor"], "150.00")
        self.assertEqual(enviado["solicitante_email"], "solicitante@sintetico.test")
        self.assertEqual(enviado["aprovado_por_email"], "gestor@sintetico.test")
        self.assertEqual(enviado["obra_nome"], "Obra sintética CG")
        self.assertEqual(enviado["fornecedor"]["documento"], "12.345.678/0001-90")
        self.assertEqual(enviado["conta"]["pix"], "pix@sintetico.test")
        cabecalhos = chamada.call_args.kwargs["headers"]
        self.assertEqual(
            cabecalhos["X-Saari-Assinatura"],
            assinar("POST", "/financeiro/api/erp/titulos/", chamada.call_args.kwargs["data"], cabecalhos["X-Saari-Timestamp"], SEGREDO),
        )

        envio = EnvioControleGlobal.objects.get(titulo=titulo)
        self.assertEqual(envio.situacao, EnvioControleGlobal.Situacao.ENVIADO)
        self.assertEqual(envio.status_cg, "AGUARDANDO_PAGAMENTO")
        self.assertEqual(envio.titulo_cg, "TIT-2026-000001")
        titulo.refresh_from_db()
        self.assertEqual(titulo.status, TituloPagar.Status.APROVADO)

    @override_settings(CONTROLE_GLOBAL_URL="", CONTROLE_GLOBAL_SEGREDO="")
    def test_integracao_desligada_nao_envia(self):
        titulo = self.novo_titulo()
        chamada = self.aprovar(titulo, {"return_value": resposta(201, self.estado())})
        chamada.assert_not_called()
        self.assertFalse(EnvioControleGlobal.objects.exists())

    def test_falha_de_rede_marca_erro_sem_desfazer_aprovacao(self):
        titulo = self.novo_titulo()
        self.aprovar(titulo, {"side_effect": requests.ConnectionError()})
        envio = EnvioControleGlobal.objects.get(titulo=titulo)
        self.assertEqual(envio.situacao, EnvioControleGlobal.Situacao.ERRO)
        self.assertIn("indisponível", envio.ultimo_erro)
        titulo.refresh_from_db()
        self.assertEqual(titulo.status, TituloPagar.Status.APROVADO)

    def test_recusa_do_controle_global_mostra_motivo(self):
        titulo = self.novo_titulo()
        self.aprovar(titulo, {"return_value": resposta(422, {"erro": "Obra não cadastrada no Controle Global."})})
        envio = EnvioControleGlobal.objects.get(titulo=titulo)
        self.assertEqual(envio.situacao, EnvioControleGlobal.Situacao.ERRO)
        self.assertEqual(envio.ultimo_erro, "Obra não cadastrada no Controle Global.")

    # ------------------------------------------------------------ retorno

    def test_webhook_sem_assinatura_valida_e_recusado(self):
        self.aprovar(self.novo_titulo(), {"return_value": resposta(201, self.estado())})
        self.assertEqual(self.webhook(self.estado("PAGO"), segredo="outro").status_code, 401)
        self.assertEqual(self.webhook(self.estado("PAGO"), timestamp=int(time.time()) - 3600).status_code, 401)
        self.assertEqual(EnvioControleGlobal.objects.get().status_cg, "AGUARDANDO_PAGAMENTO")

    def test_webhook_atualiza_status_e_nao_regride(self):
        titulo = self.novo_titulo()
        self.aprovar(titulo, {"return_value": resposta(201, self.estado())})
        r = self.webhook(self.estado("PAGO", data_pagamento="2027-01-10", valor_pago="150.00"))
        self.assertEqual(r.status_code, 200)
        envio = EnvioControleGlobal.objects.get()
        self.assertEqual(envio.status_cg, "PAGO")
        self.assertTrue(titulo.historico.filter(evento="CONTROLE_GLOBAL_PAGO").exists())

        self.webhook(self.estado("AGUARDANDO_PAGAMENTO"))  # evento atrasado
        envio.refresh_from_db()
        self.assertEqual(envio.status_cg, "PAGO")

    def test_webhook_referencia_desconhecida(self):
        self.assertEqual(self.webhook(self.estado() | {"referencia": "NAO-EXISTE"}).status_code, 404)

    def test_pago_no_controle_global_baixa_a_conta(self):
        titulo = self.novo_titulo()
        self.aprovar(titulo, {"return_value": resposta(201, self.estado())})
        r = self.webhook(self.estado("PAGO", data_pagamento="2027-01-10", valor_pago="150.00", tem_comprovante=False))
        self.assertEqual(r.status_code, 200)
        titulo.refresh_from_db()
        self.assertEqual(titulo.status, TituloPagar.Status.PAGO)
        pagamento = Pagamento.objects.get(titulo=titulo)
        self.assertEqual((pagamento.valor, pagamento.data_pagamento, pagamento.forma), (Decimal("150.00"), date(2027, 1, 10), "PIX"))
        self.assertIsNone(pagamento.registrado_por)

        self.webhook(self.estado("PAGO", data_pagamento="2027-01-10", valor_pago="150.00"))  # repetido
        self.assertEqual(Pagamento.objects.filter(titulo=titulo).count(), 1)

    def test_pago_com_valor_divergente_nao_baixa(self):
        titulo = self.novo_titulo()
        self.aprovar(titulo, {"return_value": resposta(201, self.estado())})
        self.webhook(self.estado("PAGO", data_pagamento="2027-01-10", valor_pago="149.00"))
        titulo.refresh_from_db()
        self.assertEqual(titulo.status, TituloPagar.Status.APROVADO)
        self.assertFalse(Pagamento.objects.filter(titulo=titulo).exists())
        envio = EnvioControleGlobal.objects.get()
        self.assertEqual(envio.status_cg, "PAGO")
        self.assertIn("difere", envio.ultimo_erro)
        self.assertTrue(titulo.historico.filter(evento="CONTROLE_GLOBAL_DIVERGENCIA").exists())

    def test_comprovante_e_copiado_do_controle_global(self):
        titulo = self.novo_titulo()
        self.aprovar(titulo, {"return_value": resposta(201, self.estado())})
        arquivo = mock.Mock(status_code=200, content=b"%PDF-sintetico", headers={"Content-Disposition": 'attachment; filename="c.pdf"'})
        with mock.patch("financeiro.services.controle_global.requests.request", return_value=arquivo), \
                self.captureOnCommitCallbacks(execute=True):
            self.webhook(self.estado("PAGO", data_pagamento="2027-01-10", valor_pago="150.00", tem_comprovante=True))
        pagamento = Pagamento.objects.get(titulo=titulo)
        self.assertTrue(pagamento.comprovante.name.endswith(".pdf"))
        self.assertFalse(EnvioControleGlobal.objects.get().comprovante_pendente)
        pagamento.comprovante.delete(save=False)

    # ------------------------------------------------------------ envio: outros cenários

    def test_reprovar_ou_pedir_correcao_nao_envia(self):
        for numero, decisao, observacao in (("CP-CG-R", "REJEITADO", "Sem verba"), ("CP-CG-C", "CORRECAO_SOLICITADA", "Ajustar valor")):
            titulo = self.novo_titulo(numero)
            with mock.patch("financeiro.services.controle_global.requests.request") as chamada, \
                    self.captureOnCommitCallbacks(execute=True):
                decidir_titulo(titulo, usuario=self.aprovador, decisao=decisao, ciclo_esperado=1, observacao=observacao)
            chamada.assert_not_called()
        self.assertFalse(EnvioControleGlobal.objects.exists())

    def test_payload_prefere_dados_do_beneficiario_e_converte_forma(self):
        titulo = self.novo_titulo()
        TituloPagar.objects.filter(pk=titulo.pk).update(
            meio_pagamento="DEPOSITO", beneficiario_banco="001", beneficiario_agencia="0001",
            beneficiario_conta_corrente="12345-6", beneficiario_titular="Titular sintético",
        )
        titulo.refresh_from_db()
        enviado = montar_payload(titulo)
        self.assertEqual(enviado["forma"], "TRANSFERENCIA")
        self.assertEqual((enviado["conta"]["banco"], enviado["conta"]["agencia"], enviado["conta"]["conta"]), ("001", "0001", "12345-6"))
        self.assertEqual(enviado["conta"]["titular"], "Titular sintético")
        self.assertEqual(enviado["conta"]["pix"], "pix@sintetico.test")  # sem PIX do beneficiário: usa o do fornecedor
        self.assertIsNone(enviado["aprovado_em"])  # ainda sem aprovação

        TituloPagar.objects.filter(pk=titulo.pk).update(meio_pagamento="OUTRO", obra=None)
        titulo.refresh_from_db()
        enviado = montar_payload(titulo)
        self.assertEqual((enviado["forma"], enviado["obra_nome"]), ("OUTRO", ""))

    def test_conta_ja_enviada_nao_e_reenviada(self):
        titulo = self.novo_titulo()
        self.aprovar(titulo, {"return_value": resposta(201, self.estado())})
        with mock.patch("financeiro.services.controle_global.requests.request") as chamada, \
                self.captureOnCommitCallbacks(execute=True):
            agendar_envio(titulo)
            enviar_titulo(titulo.pk)
        chamada.assert_not_called()
        self.assertEqual(EnvioControleGlobal.objects.get().tentativas, 1)

    def test_reenvio_suspenso_se_a_conta_deixou_de_estar_aprovada(self):
        titulo = self.novo_titulo()
        self.aprovar(titulo, {"side_effect": requests.ConnectionError()})
        TituloPagar.objects.filter(pk=titulo.pk).update(status=TituloPagar.Status.CANCELADO)
        with mock.patch("financeiro.services.controle_global.requests.request") as chamada:
            envio = enviar_titulo(titulo.pk)
        chamada.assert_not_called()
        self.assertEqual(envio.situacao, EnvioControleGlobal.Situacao.ERRO)
        envio.refresh_from_db()
        self.assertIn("não está mais aprovada", envio.ultimo_erro)

    def test_falhas_seguidas_contam_tentativas_e_registram_um_evento(self):
        titulo = self.novo_titulo()
        self.aprovar(titulo, {"side_effect": requests.ConnectionError()})
        with mock.patch("financeiro.services.controle_global.requests.request", side_effect=requests.Timeout()):
            enviar_titulo(titulo.pk)
        envio = EnvioControleGlobal.objects.get()
        self.assertEqual(envio.tentativas, 2)
        self.assertIn("Timeout", envio.ultimo_erro)
        self.assertEqual(titulo.historico.filter(evento="CONTROLE_GLOBAL_ERRO").count(), 1)

    def test_resposta_estranha_do_controle_global_vira_erro(self):
        titulo = self.novo_titulo()
        sem_json = mock.Mock(status_code=201, content=b"<html>", headers={})
        sem_json.json.side_effect = ValueError
        self.aprovar(titulo, {"return_value": sem_json})
        envio = EnvioControleGlobal.objects.get()
        self.assertEqual(envio.situacao, EnvioControleGlobal.Situacao.ERRO)
        self.assertIn("inválida", envio.ultimo_erro)

        erro_500 = mock.Mock(status_code=500, content=b"<html>", headers={})
        erro_500.json.side_effect = ValueError
        with mock.patch("financeiro.services.controle_global.requests.request", return_value=erro_500):
            enviar_titulo(titulo.pk)
        envio.refresh_from_db()
        self.assertEqual(envio.ultimo_erro, "HTTP 500")

    # ------------------------------------------------------------ retorno: outros cenários

    def webhook_bruto(self, corpo, assinar_corpo=None):
        url = reverse("financeiro:controle_global_status")
        timestamp = str(int(time.time()))
        assinatura = assinar("POST", url, assinar_corpo if assinar_corpo is not None else corpo, timestamp, SEGREDO)
        return self.client.post(url, data=corpo, content_type="application/json", headers={
            "X-Saari-Timestamp": timestamp, "X-Saari-Assinatura": assinatura,
        })

    def test_webhook_recusa_pedidos_malformados(self):
        titulo = self.novo_titulo()
        self.aprovar(titulo, {"return_value": resposta(201, self.estado())})
        url = reverse("financeiro:controle_global_status")

        self.assertEqual(self.webhook_bruto(b"{nao e json").status_code, 400)
        self.assertEqual(self.webhook_bruto(b"[1, 2]").status_code, 400)
        self.assertEqual(self.webhook(self.estado("INVENTADO")).status_code, 400)
        self.assertEqual(self.webhook(self.estado("PAGO", valor_pago="abc")).status_code, 400)
        self.assertEqual(self.client.post(url, data="{}", content_type="application/json").status_code, 401)  # sem cabeçalhos
        adulterado = json.dumps(self.estado("PAGO", valor_pago="150.00")).encode()
        self.assertEqual(self.webhook_bruto(adulterado, assinar_corpo=b"{}").status_code, 401)
        self.assertEqual(self.client.get(url).status_code, 405)

        envio = EnvioControleGlobal.objects.get()
        self.assertEqual(envio.status_cg, "AGUARDANDO_PAGAMENTO")
        titulo.refresh_from_db()
        self.assertEqual(titulo.status, TituloPagar.Status.APROVADO)
        self.assertFalse(Pagamento.objects.exists())

    def test_ciclo_do_alto_padrao_vai_direto_ao_pagamento(self):
        titulo = self.novo_titulo()
        self.aprovar(titulo, {"return_value": resposta(201, self.estado())})
        envio = EnvioControleGlobal.objects.get()
        self.assertEqual(envio.status_cg, "AGUARDANDO_PAGAMENTO")
        self.assertEqual(envio.get_status_cg_display(), "Aguardando pagamento")

        r = self.webhook(self.estado("PAGO", data_pagamento="2027-01-10", valor_pago="150.00", tem_comprovante=False))
        self.assertEqual(r.status_code, 200)
        envio.refresh_from_db()
        self.assertEqual((envio.status_cg, envio.data_pagamento_cg), ("PAGO", date(2027, 1, 10)))
        self.assertEqual((envio.numero_mega, envio.validado_approvo_em), ("", None))  # sem Mega nem Approvo
        eventos = list(titulo.historico.filter(evento__startswith="CONTROLE_GLOBAL_").values_list("evento", flat=True))
        self.assertEqual(sorted(eventos), ["CONTROLE_GLOBAL_AGUARDANDO_PAGAMENTO", "CONTROLE_GLOBAL_ENVIADO", "CONTROLE_GLOBAL_PAGO"])
        titulo.refresh_from_db()
        self.assertEqual(titulo.status, TituloPagar.Status.PAGO)

    def test_cancelado_no_controle_global_nao_baixa(self):
        titulo = self.novo_titulo()
        self.aprovar(titulo, {"return_value": resposta(201, self.estado())})
        self.assertEqual(self.webhook(self.estado("CANCELADO")).status_code, 200)
        self.assertEqual(EnvioControleGlobal.objects.get().status_cg, "CANCELADO")
        titulo.refresh_from_db()
        self.assertEqual(titulo.status, TituloPagar.Status.APROVADO)
        self.assertFalse(Pagamento.objects.exists())

    def test_pago_sem_valor_informado_nao_baixa(self):
        titulo = self.novo_titulo()
        self.aprovar(titulo, {"return_value": resposta(201, self.estado())})
        self.webhook(self.estado("PAGO", data_pagamento="2027-01-10"))
        titulo.refresh_from_db()
        self.assertEqual(titulo.status, TituloPagar.Status.APROVADO)
        self.assertTrue(titulo.historico.filter(evento="CONTROLE_GLOBAL_DIVERGENCIA").exists())

    def test_comprovante_indisponivel_fica_pendente_e_o_comando_baixa_depois(self):
        titulo = self.novo_titulo()
        self.aprovar(titulo, {"return_value": resposta(201, self.estado())})
        with mock.patch("financeiro.services.controle_global.requests.request", return_value=mock.Mock(status_code=404, content=b"", headers={})), \
                self.captureOnCommitCallbacks(execute=True):
            self.webhook(self.estado("PAGO", data_pagamento="2027-01-10", valor_pago="150.00", tem_comprovante=True))
        self.assertTrue(EnvioControleGlobal.objects.get().comprovante_pendente)
        self.assertFalse(Pagamento.objects.get(titulo=titulo).comprovante)

        arquivo = mock.Mock(status_code=200, content=b"%PDF-sintetico", headers={})
        with mock.patch("financeiro.services.controle_global.requests.request", return_value=arquivo):
            call_command("sincronizar_controle_global", stdout=StringIO())
        pagamento = Pagamento.objects.get(titulo=titulo)
        self.assertTrue(pagamento.comprovante)
        self.assertFalse(EnvioControleGlobal.objects.get().comprovante_pendente)
        pagamento.comprovante.delete(save=False)

    # ------------------------------------------------------------ comando de sincronização

    def test_comando_reenvia_falhas_e_confere_status(self):
        com_erro = self.novo_titulo("CP-CG-ERRO")
        self.aprovar(com_erro, {"side_effect": requests.ConnectionError()})
        desistido = self.novo_titulo("CP-CG-LIMITE")
        self.aprovar(desistido, {"side_effect": requests.ConnectionError()})
        EnvioControleGlobal.objects.filter(titulo=desistido).update(tentativas=50)
        andamento = self.novo_titulo("CP-CG-ANDA")
        self.aprovar(andamento, {"return_value": resposta(201, self.estado(referencia="CP-CG-ANDA"))})
        sumido = self.novo_titulo("CP-CG-SUMIU")
        self.aprovar(sumido, {"return_value": resposta(201, self.estado(referencia="CP-CG-SUMIU"))})
        pago = self.novo_titulo("CP-CG-PAGO")
        self.aprovar(pago, {"return_value": resposta(201, self.estado("PAGO", referencia="CP-CG-PAGO"))})

        def cg(metodo, url, **_):
            if metodo == "POST":
                return resposta(201, self.estado(referencia=json.loads(_["data"])["referencia"]))
            if url.endswith("/CP-CG-ANDA/"):  # webhook do pagamento se perdeu: a conciliação recupera
                return resposta(200, self.estado("PAGO", referencia="CP-CG-ANDA", data_pagamento="2027-01-10", valor_pago="150.00"))
            return resposta(404, {"erro": "Referência não encontrada."})

        saida, erros = StringIO(), StringIO()
        with mock.patch("financeiro.services.controle_global.requests.request", side_effect=cg) as chamada:
            call_command("sincronizar_controle_global", stdout=saida, stderr=erros)

        urls = [c.args[1] for c in chamada.call_args_list]
        self.assertEqual(EnvioControleGlobal.objects.get(titulo=com_erro).situacao, EnvioControleGlobal.Situacao.ENVIADO)
        self.assertEqual(EnvioControleGlobal.objects.get(titulo=desistido).tentativas, 50)  # passou do limite: não tenta mais
        self.assertEqual(EnvioControleGlobal.objects.get(titulo=andamento).status_cg, "PAGO")
        andamento.refresh_from_db()
        self.assertEqual(andamento.status, TituloPagar.Status.PAGO)
        self.assertFalse(any("CP-CG-PAGO" in u for u in urls))  # pago não precisa conferir
        self.assertIn("CP-CG-SUMIU", erros.getvalue())  # erro numa conta não interrompe as outras
        self.assertIn("Enviados: 1", saida.getvalue())

    @override_settings(CONTROLE_GLOBAL_URL="", CONTROLE_GLOBAL_SEGREDO="")
    def test_comando_avisa_que_a_integracao_esta_desligada(self):
        with self.assertRaises(CommandError):
            call_command("sincronizar_controle_global", stdout=StringIO())

    # ------------------------------------------------------------ botão na tela da conta

    def test_botao_reenvia_ou_atualiza_e_exige_permissao(self):
        titulo = self.novo_titulo()
        self.aprovar(titulo, {"side_effect": requests.ConnectionError()})
        url = reverse("financeiro:titulo_reenviar_controle_global", args=[titulo.pk])

        leitor = get_user_model().objects.create_user(username="cg-leitor", email="leitor@sintetico.test")
        PermissaoModulo.objects.create(usuario=leitor, modulo=ModuloSistema.FINANCEIRO, nivel=NivelPermissao.LEITURA)
        self.client.force_login(leitor)
        with mock.patch("financeiro.services.controle_global.requests.request") as chamada:
            self.assertEqual(self.client.post(url).status_code, 403)
        chamada.assert_not_called()

        self.client.force_login(self.aprovador)
        self.assertEqual(self.client.get(url).status_code, 405)
        with mock.patch("financeiro.services.controle_global.requests.request", return_value=resposta(201, self.estado())):
            self.assertEqual(self.client.post(url).status_code, 302)
        self.assertEqual(EnvioControleGlobal.objects.get().situacao, EnvioControleGlobal.Situacao.ENVIADO)

        with mock.patch("financeiro.services.controle_global.requests.request",
                        return_value=resposta(200, self.estado("PAGO", data_pagamento="2027-01-10", valor_pago="150.00"))) as chamada:
            self.client.post(url)
        self.assertEqual(chamada.call_args.args[0], "GET")  # já enviada: o botão só consulta
        self.assertEqual(EnvioControleGlobal.objects.get().status_cg, "PAGO")
        titulo.refresh_from_db()
        self.assertEqual(titulo.status, TituloPagar.Status.PAGO)
