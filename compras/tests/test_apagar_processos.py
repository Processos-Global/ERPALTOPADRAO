import tempfile
from io import StringIO
from pathlib import Path

from django.core import serializers
from django.core.management import CommandError, call_command
from django.test import TestCase

from cadastros.models import Fornecedor
from compras.models import (
    CompatibilizacaoItem,
    CotacaoFornecedorItem,
    GrandeFornecedorItem,
    GrandeFornecedorOferta,
    GrandeFornecedorParticipante,
    GrandeFornecedorProcesso,
    HistoricoProcessoCompra,
    NecessidadeCompra,
    PedidoCompra,
    ProcessoCompra,
    TransicaoEtapaCompra,
)
from obras.models import Obra

from .test_contratacao import adjudicar


class ApagarProcessosCompraTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.obra = Obra.objects.create(nome="Obra exclusão", codigo="OB-APAGA")
        cls.fornecedor = Fornecedor.objects.create(nome="Fornecedor exclusão")
        cls.comum, cls.gf, cls.outro = (
            ProcessoCompra.objects.create(
                numero=f"PC-APAGA-{n}", obra=cls.obra, titulo="Sintético", fluxo_grande_fornecedor=n == 2,
            )
            for n in (1, 2, 3)
        )
        for processo in (cls.comum, cls.outro):
            adjudicar(processo, cls.fornecedor)
            HistoricoProcessoCompra.objects.create(processo=processo, tipo="TESTE", descricao="x")
        CompatibilizacaoItem.objects.create(
            item_cotado=CotacaoFornecedorItem.objects.get(cotacao__processo=cls.comum)
        )
        fluxo = GrandeFornecedorProcesso.objects.create(processo=cls.gf)
        participante = GrandeFornecedorParticipante.objects.create(fluxo=fluxo, fornecedor=cls.fornecedor)
        item = GrandeFornecedorItem.objects.create(
            fluxo=fluxo, item="Aço", unidade="KG", quantidade=1, participante_aprovado=participante,
        )
        GrandeFornecedorOferta.objects.create(item=item, participante=participante)

    def setUp(self):
        pasta = tempfile.TemporaryDirectory()
        self.addCleanup(pasta.cleanup)
        self.backup = Path(pasta.name) / "copia.json"

    def executar(self, *args):
        saida = StringIO()
        call_command("apagar_processos_compra", *args, stdout=saida)
        return saida.getvalue()

    def test_simulacao_nao_apaga(self):
        self.assertIn("nada foi apagado", self.executar("PC-APAGA-1", "PC-APAGA-2"))
        self.assertEqual(ProcessoCompra.objects.count(), 3)

    def test_apaga_somente_os_informados_e_backup_restaura(self):
        self.executar("PC-APAGA-1", "PC-APAGA-2", "--aplicar", "--backup", str(self.backup))
        self.assertEqual(list(ProcessoCompra.objects.all()), [self.outro])
        self.assertEqual(NecessidadeCompra.objects.count(), 1)
        self.assertEqual(HistoricoProcessoCompra.objects.count(), 1)
        self.assertFalse(GrandeFornecedorItem.objects.exists())
        self.assertFalse(TransicaoEtapaCompra.objects.exclude(processo=self.outro).exists())
        for objeto in serializers.deserialize("json", self.backup.read_text(encoding="utf-8")):
            objeto.save()
        self.assertEqual(ProcessoCompra.objects.count(), 3)
        self.assertEqual(GrandeFornecedorOferta.objects.count(), 1)

    def test_pedido_bloqueia_todo_o_lote(self):
        PedidoCompra.objects.create(
            numero="PED-APAGA", processo=self.comum, obra=self.obra, fornecedor=self.fornecedor,
        )
        with self.assertRaisesMessage(CommandError, "compras.PedidoCompra"):
            self.executar("PC-APAGA-1", "PC-APAGA-2", "--aplicar", "--backup", str(self.backup))
        self.assertEqual(ProcessoCompra.objects.count(), 3)

    def test_numero_inexistente_backup_ausente_ou_ja_existente_nao_apagam(self):
        self.backup.write_text("anterior", encoding="utf-8")
        for args in (
            ("PC-APAGA-1", "PC-NAO-EXISTE", "--aplicar", "--backup", str(self.backup) + "2"),
            ("PC-APAGA-1", "--aplicar"),
            ("PC-APAGA-1", "--aplicar", "--backup", str(self.backup)),
        ):
            with self.subTest(args=args), self.assertRaises(CommandError):
                self.executar(*args)
        self.assertEqual(ProcessoCompra.objects.count(), 3)
        self.assertEqual(self.backup.read_text(encoding="utf-8"), "anterior")
