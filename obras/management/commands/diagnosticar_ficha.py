"""Relatório para descobrir por que a ficha de moldagem não é gerada no servidor.

    python manage.py diagnosticar_ficha                  # concretagem com mais fotos de etiqueta
    python manage.py diagnosticar_ficha CONC-2026-0007   # uma concretagem específica

Não altera o banco nem envia arquivos, e não mostra senhas nem chaves.
"""
import faulthandler
import importlib
import os
import sys
import time
import traceback
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import connection, transaction
from django.db.models import Count, Q

TRAVADO_APOS = 60  # segundos sem terminar uma etapa: mostra a linha em que o código está


class Command(BaseCommand):
    help = "Diagnostica a geração da ficha de moldagem (somente leitura)."

    def add_arguments(self, parser):
        parser.add_argument("codigo", nargs="?", help="Código da concretagem, ex.: CONC-2026-0007")

    def handle(self, *args, codigo=None, **options):
        self.problemas = []
        self.stdout.write("=== DIAGNÓSTICO DA FICHA DE MOLDAGEM ===")
        self.etapa("Python", lambda: f"{sys.version.split()[0]} em {sys.prefix}")
        for nome in ("django", "pypdf", "reportlab", "PIL", "googleapiclient"):
            self.etapa(f"Biblioteca {nome}", lambda n=nome: getattr(importlib.import_module(n), "__version__", "instalada"))
        self.etapa("Modelo do SENAI", self.modelo)
        self.etapa("Pasta de arquivos", self.pasta)
        self.etapa("Migrações", self.migracoes)
        self.etapa("Segundo plano", self.segundo_plano)
        self.etapa("Acesso ao Drive", self.acesso_drive)
        self.etapa("Envios parados", self.pendentes)
        conc = self.etapa("Concretagem", lambda: self.escolher(codigo))
        if conc:
            self.etapa("Fotos das etiquetas", lambda: self.fotos(conc))
            self.etapa("Geração do PDF", lambda: self.gerar(conc))
        self.stdout.write("\n=== RESULTADO ===")
        for problema in self.problemas:
            self.stdout.write(f"- {problema}")
        if not self.problemas:
            self.stdout.write("Nenhum problema encontrado por aqui. Se o site ainda falhar, veja o Error log da aba Web.")

    def etapa(self, nome, funcao):
        self.stdout.write(f"\n[{nome}]")
        self.stdout.flush()
        inicio = time.monotonic()
        faulthandler.dump_traceback_later(TRAVADO_APOS, repeat=True, file=sys.__stderr__)
        try:
            resultado = funcao()
        except Exception as erro:
            self.problemas.append(f"{nome}: {type(erro).__name__}: {str(erro)[:300]}")
            self.stdout.write("  ERRO\n" + traceback.format_exc())
            return None
        finally:
            faulthandler.cancel_dump_traceback_later()
        self.stdout.write(f"  {resultado}  ({time.monotonic() - inicio:.1f} s)")
        return resultado

    def modelo(self):
        from pypdf import PdfReader

        from obras.services.concretagem.ficha import TEMPLATE_PATH

        paginas = len(PdfReader(str(TEMPLATE_PATH)).pages)
        return f"{TEMPLATE_PATH} · {TEMPLATE_PATH.stat().st_size} bytes · {paginas} páginas"

    def pasta(self):
        pasta = Path(settings.PRIVATE_MEDIA_ROOT)
        if not pasta.is_dir():
            raise FileNotFoundError(f"{pasta} não existe")
        if not os.access(pasta, os.W_OK):
            raise PermissionError(f"sem permissão de escrita em {pasta}")
        return pasta

    def migracoes(self):
        from django.db.migrations.executor import MigrationExecutor

        executor = MigrationExecutor(connection)
        faltam = [f"{m.app_label}.{m.name}" for m, _ in executor.migration_plan(executor.loader.graph.leaf_nodes())]
        if faltam:
            self.problemas.append(f"Migrações pendentes: {', '.join(faltam)}")
        return f"{len(faltam)} pendente(s) {', '.join(faltam)}"

    def segundo_plano(self):
        ligado = getattr(settings, "CONCRETAGEM_DRIVE_SEGUNDO_PLANO", True)
        if ligado and "PYTHONANYWHERE_DOMAIN" in os.environ:
            self.problemas.append(
                "O PythonAnywhere não executa segundo plano dentro do site: "
                "use CONCRETAGEM_DRIVE_SEGUNDO_PLANO=False no .env e clique em Reload."
            )
        return "ligado" if ligado else "desligado (envio na hora)"

    def acesso_drive(self):
        from obras.services.concretagem.drive import drive_habilitado

        if not drive_habilitado():
            return "desligado nas configurações"
        from core.services.arquivos_drive import metadados

        metadados(settings.CONCRETAGEM_DRIVE_ROOT_FOLDER_ID)
        return "pasta principal acessível"

    def pendentes(self):
        from obras.models import AnexoConcretagem

        lista = AnexoConcretagem.objects.filter(status="PENDENTE", ativo=True).exclude(etapa="ETIQUETA_CP")
        total = lista.count()
        if total:
            self.problemas.append(f"{total} arquivo(s) ainda não chegaram ao Drive.")
        for a in lista.select_related("concretagem").order_by("-criado_em")[:10]:
            self.stdout.write(f"  {a.concretagem.codigo} · {a.get_etapa_display()} · tentativas {a.tentativas} · {a.ultimo_erro or 'sem erro registrado'}")
        return f"{total} no total"

    def escolher(self, codigo):
        from obras.models import Concretagem

        if codigo:
            return Concretagem.objects.select_related("obra", "concreteira").get(codigo=codigo)
        conc = Concretagem.objects.select_related("obra", "concreteira").annotate(
            fotos=Count("anexos", filter=Q(anexos__etapa="ETIQUETA_CP", anexos__ativo=True)),
        ).order_by("-fotos", "-pk").first()
        if conc is None:
            raise LookupError("nenhuma concretagem cadastrada")
        return conc

    def fotos(self, conc):
        from obras.services.concretagem import drive

        fotos = conc.anexos.filter(etapa="ETIQUETA_CP", ativo=True)
        for a in fotos:
            inicio = time.monotonic()
            origem = "servidor" if a.arquivo else "Drive"
            try:
                tamanho = len(drive.ler_bytes(a))
            except Exception as erro:
                self.problemas.append(f"Foto {a.pk} ({origem}) não pôde ser lida: {type(erro).__name__}")
                self.stdout.write(f"  foto {a.pk} · {origem} · ERRO {type(erro).__name__}: {str(erro)[:200]}")
                continue
            self.stdout.write(f"  foto {a.pk} · {origem} · {tamanho / 1e6:.1f} MB · {time.monotonic() - inicio:.1f} s")
        return f"{conc.caminhoes.filter(ativo=True).count()} caminhão(ões), {len(fotos)} foto(s)"

    def gerar(self, conc):
        from obras.services.concretagem import ficha

        inicio = time.monotonic()
        with transaction.atomic():
            conteudo = ficha.gerar_pdf(conc)
            transaction.set_rollback(True)  # gerar_pdf cria o cabeçalho vazio quando não existe
        segundos = time.monotonic() - inicio
        if segundos > 30:
            self.problemas.append(f"O PDF é gerado, mas demora {segundos:.0f} s.")
        return f"PDF gerado com {len(conteudo) / 1e6:.1f} MB"
