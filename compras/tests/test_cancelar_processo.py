from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from cadastros.models import Fornecedor
from compras.models import AdjudicacaoCompra, ContratoCompra, PedidoCompra, ProcessoCompra
from compras.services.comercial import processo_em_fase_comercial
from compras.services.etapas import decidir_aprovacao, retornar_processo_etapa_anterior
from compras.services.grandes_fornecedores import decidir_aprovacao as gf_decidir_aprovacao
from compras.services.processos import cancelar_processo
from obras.models import Obra
from usuarios.models import ModuloSistema, NivelPermissao, PermissaoModulo

from .test_contratacao import adjudicar


class CancelarProcessoTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.usuario = get_user_model().objects.create_superuser(username="cancela-admin")
        cls.obra = Obra.objects.create(nome="Obra cancelamento", codigo="OB-CANC")
        cls.fornecedor = Fornecedor.objects.create(nome="Fornecedor cancelamento")
        cls.processo = ProcessoCompra.objects.create(
            numero="PC-CANC-1", obra=cls.obra, titulo="Lona sintética",
            status=ProcessoCompra.Status.SOLICITACAO_COTACAO,
        )
        cls.gf = ProcessoCompra.objects.create(
            numero="PC-CANC-GF", obra=cls.obra, titulo="Aço sintético", fluxo_grande_fornecedor=True,
            etapa_atual=ProcessoCompra.Etapa.COMPATIBILIZACAO,
            status=ProcessoCompra.Status.EM_COMPATIBILIZACAO,
        )

    def setUp(self):
        self.client.force_login(self.usuario)

    def url(self, processo):
        return reverse("compras:cancelar_processo", args=[processo.pk])

    def test_cancela_pela_tela_nos_dois_fluxos(self):
        for processo, rota in ((self.processo, "detalhe_processo"), (self.gf, "grande_fornecedor_matriz")):
            with self.subTest(processo=processo.numero):
                tela = reverse(f"compras:{rota}", args=[processo.pk])
                self.assertContains(self.client.get(tela), self.url(processo))
                self.client.post(self.url(processo), {"motivo": "Aberto por engano"})
                processo.refresh_from_db()
                self.assertEqual(processo.status, ProcessoCompra.Status.CANCELADO)
                self.assertEqual(processo.cancelado_por, self.usuario)
                self.assertIsNotNone(processo.cancelado_em)
                self.assertTrue(processo.historico.filter(tipo="PROCESSO_CANCELADO").exists())
                resposta = self.client.get(tela)
                self.assertContains(resposta, "Aberto por engano")
                self.assertNotContains(resposta, self.url(processo))

    def test_exige_motivo_e_post(self):
        self.client.post(self.url(self.processo), {"motivo": "  "})
        self.assertEqual(self.client.get(self.url(self.processo)).status_code, 405)
        self.processo.refresh_from_db()
        self.assertEqual(self.processo.status, ProcessoCompra.Status.SOLICITACAO_COTACAO)

    def test_exige_permissao(self):
        leitor = get_user_model().objects.create_user(username="cancela-leitor")
        PermissaoModulo.objects.create(usuario=leitor, modulo=ModuloSistema.COMPRAS, nivel=NivelPermissao.LEITURA)
        self.client.force_login(leitor)
        tela = self.client.get(reverse("compras:detalhe_processo", args=[self.processo.pk]))
        self.assertNotContains(tela, self.url(self.processo))
        self.assertEqual(self.client.post(self.url(self.processo), {"motivo": "x"}).status_code, 403)

    def test_pedido_ativo_bloqueia_e_cancelado_libera(self):
        pedido = PedidoCompra.objects.create(
            numero="PED-CANC-1", processo=self.processo, obra=self.obra, fornecedor=self.fornecedor,
        )
        with self.assertRaisesMessage(ValidationError, "PED-CANC-1"):
            cancelar_processo(processo=self.processo, usuario=self.usuario, motivo="Engano")
        PedidoCompra.objects.filter(pk=pedido.pk).update(status=PedidoCompra.Status.CANCELADO)
        cancelar_processo(processo=self.processo, usuario=self.usuario, motivo="Engano")

    def test_contrato_assinado_bloqueia(self):
        ContratoCompra.objects.create(
            numero="CT-CANC-1", processo=self.processo, obra=self.obra, fornecedor=self.fornecedor,
            criado_por=self.usuario, status=ContratoCompra.Status.ASSINADO, valor_total=10, data_contrato="2026-01-01",
        )
        with self.assertRaisesMessage(ValidationError, "CT-CANC-1"):
            cancelar_processo(processo=self.processo, usuario=self.usuario, motivo="Engano")

    def test_cancela_selecoes_e_impede_reabrir(self):
        adjudicar(self.processo, self.fornecedor)
        for processo in (self.processo, self.gf):
            ProcessoCompra.objects.filter(pk=processo.pk).update(etapa_atual=ProcessoCompra.Etapa.APROVACAO)
            cancelar_processo(processo=processo, usuario=self.usuario, motivo="Engano")
            processo.refresh_from_db()
            self.assertFalse(processo_em_fase_comercial(processo))
            with self.assertRaises(ValidationError):
                cancelar_processo(processo=processo, usuario=self.usuario, motivo="De novo")
        self.assertFalse(AdjudicacaoCompra.objects.filter(processo=self.processo, cancelada=False).exists())
        with self.assertRaises(ValidationError):
            retornar_processo_etapa_anterior(self.processo, self.usuario, gestor=True)
        with self.assertRaises(ValidationError):
            decidir_aprovacao(self.processo, self.usuario, "REPROVADO", "Motivo")
        with self.assertRaises(ValidationError):
            gf_decidir_aprovacao(processo=self.gf, decisao="REPROVADO", usuario=self.usuario, observacao="Motivo")
