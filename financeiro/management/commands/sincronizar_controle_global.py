"""Reenvia ao Controle Global as contas com envio pendente/erro e confere o status
das que estão em andamento (rede de segurança caso algum webhook se perca).

Agendar no servidor, por exemplo a cada 15 minutos:
    python manage.py sincronizar_controle_global
"""
from django.core.management.base import BaseCommand, CommandError

from financeiro.models import EnvioControleGlobal
from financeiro.services.controle_global import (
    ErroControleGlobal, baixar_comprovante, consultar_estado, integracao_ativa, tratar_envio_pendente,
)

MAX_TENTATIVAS = 50


class Command(BaseCommand):
    help = "Sincroniza Contas a Pagar aprovadas com o Controle Global (reenvio e conciliação de status)."

    def add_arguments(self, parser):
        parser.add_argument("--limite", type=int, default=200, help="Máximo de contas por etapa.")

    def handle(self, *args, limite, **options):
        if not integracao_ativa():
            raise CommandError("Integração desligada: defina CONTROLE_GLOBAL_URL e CONTROLE_GLOBAL_SEGREDO.")

        enviados = falhas = 0
        pendentes = EnvioControleGlobal.objects.exclude(situacao=EnvioControleGlobal.Situacao.ENVIADO).filter(
            tentativas__lt=MAX_TENTATIVAS,
        ).select_related("titulo").order_by("ultima_tentativa_em")[:limite]
        for envio in pendentes:
            resultado = tratar_envio_pendente(envio)
            if resultado and resultado.situacao == EnvioControleGlobal.Situacao.ENVIADO:
                enviados += 1
            else:
                falhas += 1

        conferidos = erros = 0
        em_andamento = EnvioControleGlobal.objects.filter(situacao=EnvioControleGlobal.Situacao.ENVIADO).exclude(
            status_cg__in=[EnvioControleGlobal.StatusCG.PAGO, EnvioControleGlobal.StatusCG.CANCELADO],
        ).order_by("atualizado_cg_em")[:limite]
        for envio in em_andamento:
            try:
                consultar_estado(envio)
                conferidos += 1
            except ErroControleGlobal as erro:
                erros += 1
                self.stderr.write(f"{envio.referencia}: {erro}")

        comprovantes = 0
        for envio_id in EnvioControleGlobal.objects.filter(comprovante_pendente=True).values_list("pk", flat=True)[:limite]:
            comprovantes += int(baixar_comprovante(envio_id))

        self.stdout.write(self.style.SUCCESS(
            f"Enviados: {enviados} · falhas de envio: {falhas} · status conferidos: {conferidos} · "
            f"erros de consulta: {erros} · comprovantes baixados: {comprovantes}"
        ))
