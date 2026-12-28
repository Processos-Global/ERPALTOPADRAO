"""Andamento da ficha de moldagem, para a tela mostrar enquanto o PDF é gerado e enviado.

Fica em arquivo no armazenamento privado: o processo que gera a ficha pode não ser
o mesmo que responde à consulta da tela. É informação descartável, sem tabela.
"""
import logging
import time
from pathlib import Path

from django.conf import settings
from django.core.cache.backends.filebased import FileBasedCache

logger = logging.getLogger(__name__)

FILA, GERANDO, ENVIANDO, PRONTO, ERRO = "FILA", "GERANDO", "ENVIANDO", "PRONTO", "ERRO"
ATIVOS = (FILA, GERANDO, ENVIANDO)
VALIDADE = 60 * 60
PARADO_APOS = 90  # segundos sem novidade


def _cache():
    return FileBasedCache(str(Path(settings.PRIVATE_MEDIA_ROOT) / "concretagem" / "progresso"), {})


def chave_drive(conc):
    return f"ficha-drive-{conc.pk}"


def chave_download(conc, usuario):
    return f"ficha-download-{conc.pk}-{usuario.pk}"


def registrar(chave, estado, percentual, texto, **extra):
    """Nunca levanta exceção: o andamento não pode impedir a geração da ficha."""
    dados = {"estado": estado, "percentual": percentual, "texto": texto, "em": time.time(), **extra}
    for tentativa in range(3):
        try:
            _cache().set(chave, dados, VALIDADE)
            return
        except OSError:  # no Windows, a leitura simultânea bloqueia a troca do arquivo
            time.sleep(0.05 * (tentativa + 1))
    logger.warning("Andamento %s não registrado", chave)


def ler(chave):
    try:
        dados = _cache().get(chave)
    except OSError:
        dados = None
    if not dados:
        return {"estado": "", "percentual": 0, "texto": "", "ativo": False, "parado": False}
    dados = dict(dados)
    sem_novidade = time.time() - dados.pop("em")
    ativo = dados["estado"] in ATIVOS
    dados["parado"] = ativo and sem_novidade > PARADO_APOS
    dados["ativo"] = ativo and not dados["parado"]
    if dados["parado"]:
        dados["texto"] = "A geração parou de responder. Tente novamente."
    return dados
