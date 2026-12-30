import os
from collections import Counter

from django.conf import settings
from django.core import serializers
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, models, transaction

from compras.models import (
    AdjudicacaoCompra,
    AprovacaoCompra,
    CompatibilizacaoItem,
    ContratacaoCompra,
    ContratoCompra,
    CotacaoFornecedor,
    CotacaoFornecedorItem,
    GrandeFornecedorItem,
    GrandeFornecedorOferta,
    GrandeFornecedorParticipante,
    GrandeFornecedorProcesso,
    HistoricoCompraSuprimento,
    HistoricoNegociacaoItem,
    HistoricoProcessoCompra,
    HistoricoValorGrandeFornecedor,
    NecessidadeCompra,
    NegociacaoItem,
    ParcelaGrandeFornecedor,
    PedidoCompra,
    ProcessoCompra,
    ProcessoCompraAtividade,
    ReservaEstoqueCompra,
    SolicitacaoCotacaoFornecedor,
    TransicaoEtapaCompra,
)

# Qualquer registro destes impede a exclusão, inclusive cancelado: há efeito
# financeiro, contratual, de estoque ou no histórico de suprimentos.
BLOQUEIOS = (
    (PedidoCompra, "processo"),
    (ContratoCompra, "processo"),
    (ContratacaoCompra, "processo"),
    (ReservaEstoqueCompra, "necessidade__processo"),
    (ParcelaGrandeFornecedor, "fluxo__processo"),
    (HistoricoCompraSuprimento, "processo"),
)

# Dos dependentes para o processo, respeitando os vínculos PROTECT.
ORDEM_EXCLUSAO = (
    (HistoricoValorGrandeFornecedor, "oferta__item__fluxo__processo"),
    (GrandeFornecedorOferta, "item__fluxo__processo"),
    (GrandeFornecedorItem, "fluxo__processo"),
    (GrandeFornecedorParticipante, "fluxo__processo"),
    (GrandeFornecedorProcesso, "processo"),
    (AdjudicacaoCompra, "processo"),
    (AprovacaoCompra, "processo"),
    (HistoricoNegociacaoItem, "item_cotado__cotacao__processo"),
    (NegociacaoItem, "item_cotado__cotacao__processo"),
    (CompatibilizacaoItem, "item_cotado__cotacao__processo"),
    (CotacaoFornecedorItem, "cotacao__processo"),
    (CotacaoFornecedor, "processo"),
    (SolicitacaoCotacaoFornecedor, "processo"),
    (NecessidadeCompra, "processo"),
    (ProcessoCompraAtividade, "processo"),
    (TransicaoEtapaCompra, "processo"),
    (HistoricoProcessoCompra, "processo"),
    (ProcessoCompra, "pk"),
)


class Command(BaseCommand):
    help = (
        "Apaga definitivamente processos de compra sem pedido, contrato, reserva ou parcela. "
        "Sem --aplicar, apenas lista o que seria apagado."
    )

    def add_arguments(self, parser):
        parser.add_argument("numeros", nargs="+", help="Ex.: PC-2026-0324 PC-2026-0140")
        parser.add_argument("--aplicar", action="store_true", help="Apaga de fato. Exige --backup.")
        parser.add_argument("--backup", help="Arquivo JSON novo que receberá a cópia dos registros apagados.")

    def handle(self, *args, **options):
        numeros = sorted(set(options["numeros"]))
        aplicar, backup = options["aplicar"], options["backup"]
        if aplicar and not backup:
            raise CommandError("Informe --backup ARQUIVO.json para apagar.")

        banco = connection.settings_dict
        self.stdout.write(f"Banco: {banco['NAME']} em {banco['HOST'] or 'local'}")
        with transaction.atomic():
            consulta = ProcessoCompra.objects.filter(numero__in=numeros).order_by("numero")
            if aplicar:
                consulta = consulta.select_for_update()
            processos = list(consulta)
            faltantes = set(numeros) - {p.numero for p in processos}
            if faltantes:
                raise CommandError(f"Processo não encontrado: {', '.join(sorted(faltantes))}. Nada foi apagado.")

            impedimentos = []
            for processo in processos:
                impedimentos += self._relatar(processo)
            if impedimentos:
                raise CommandError("Exclusão bloqueada. Nada foi apagado.\n" + "\n".join(impedimentos))
            if not aplicar:
                self.stdout.write("\nSimulação: nada foi apagado. Para apagar, use --aplicar --backup ARQUIVO.json")
                return

            ids = [p.pk for p in processos]
            grupos = [
                (modelo, list(modelo._base_manager.filter(**{f"{caminho}__in": ids})))
                for modelo, caminho in ORDEM_EXCLUSAO
            ]
            self._gravar_backup(backup, [obj for _, objetos in reversed(grupos) for obj in objetos])

            esperado = Counter({modelo._meta.label: len(objetos) for modelo, objetos in grupos if objetos})
            apagado = Counter()
            for modelo, objetos in grupos:
                _, detalhes = modelo._base_manager.filter(pk__in=[obj.pk for obj in objetos]).delete()
                apagado.update({rotulo: total for rotulo, total in detalhes.items() if total})
            if apagado != esperado:
                raise CommandError(
                    f"Os registros apagados diferem dos listados; exclusão desfeita. "
                    f"Esperado: {dict(esperado)}. Obtido: {dict(apagado)}."
                )
        self.stdout.write(self.style.SUCCESS(f"\nApagados: {', '.join(numeros)}. Cópia dos registros: {backup}"))

    def _relatar(self, processo):
        self.stdout.write(
            f"\n{processo.numero} | {processo.titulo} | Obra: {processo.obra} | "
            f"{processo.get_etapa_atual_display()} / {processo.get_status_display()}"
        )
        for modelo, caminho in ORDEM_EXCLUSAO:
            objetos = list(modelo._base_manager.filter(**{caminho: processo.pk}))
            if objetos:
                self.stdout.write(f"  {modelo._meta.label}: {len(objetos)}")
            for campo in modelo._meta.fields:
                if isinstance(campo, models.FileField):
                    for objeto in objetos:
                        if arquivo := getattr(objeto, campo.name):
                            self.stdout.write(f"    Arquivo que permanece no disco: {arquivo.name}")
        if processo.item_cronograma_id:
            item = processo.item_cronograma
            datas = {
                campo: str(getattr(item, campo))
                for campo in (
                    "data_real_cotacao", "data_real_compatibilizacao",
                    "data_real_negociacao", "data_real_contratacao",
                )
                if getattr(item, campo)
            }
            self.stdout.write(
                f"  Suprimento do cronograma (não será alterado): id={item.pk}; "
                f"datas realizadas: {datas or 'nenhuma'}"
            )
        return [
            f"  {processo.numero} possui {total} registro(s) em {modelo._meta.label}."
            for modelo, caminho in BLOQUEIOS
            if (total := modelo._base_manager.filter(**{caminho: processo.pk}).count())
        ]

    def _gravar_backup(self, caminho, objetos):
        midia = os.path.realpath(settings.MEDIA_ROOT)
        if os.path.realpath(caminho).startswith(midia + os.sep):
            raise CommandError("Grave o backup fora da pasta de mídia pública. Nada foi apagado.")
        try:
            # "x" impede sobrescrever um backup anterior.
            with open(caminho, "x", encoding="utf-8", opener=lambda c, f: os.open(c, f, 0o600)) as arquivo:
                serializers.serialize("json", objetos, indent=2, stream=arquivo)
        except OSError as erro:
            raise CommandError(f"Não foi possível gravar o backup ({erro}). Nada foi apagado.") from erro
