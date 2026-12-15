"""Integração Contas a Pagar → Controle Global.

Fluxo:
1. O gestor aprova a conta no ERP (``decidir_titulo``) → ``agendar_envio``.
2. Depois do commit, ``enviar_titulo`` faz POST no Controle Global, que cria a
   solicitação já aprovada e o título direto em AGUARDANDO_PAGAMENTO (o Alto
   Padrão não tem Mega nem Approvo).
3. A cada mudança de status lá, o Controle Global chama o webhook do ERP
   (``aplicar_estado``). O comando ``sincronizar_controle_global`` reenvia o que
   falhou e confere o status dos títulos em andamento.
4. Status PAGO no Controle Global → baixa automática da conta no ERP.

As chamadas nos dois sentidos são assinadas com HMAC-SHA256 sobre
``timestamp\\nMÉTODO\\ncaminho\\ncorpo`` usando um segredo compartilhado.
"""
import hashlib
import hmac
import json
import logging
import time
from decimal import Decimal, InvalidOperation
from urllib.parse import quote, urlsplit

import requests
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from financeiro.models import EnvioControleGlobal, Pagamento, TituloPagar
from financeiro.services.auditoria import registrar_evento

logger = logging.getLogger(__name__)

TOLERANCIA_ASSINATURA = 300  # segundos
CABECALHO_TEMPO = "X-Saari-Timestamp"
CABECALHO_ASSINATURA = "X-Saari-Assinatura"
CAMINHO_API_CG = "/financeiro/api/erp/titulos/"

# Ordem do andamento no Controle Global: eventos atrasados não fazem o status voltar.
ORDEM_STATUS = {
    "AGUARDANDO_LANCAMENTO_MEGA": 1,
    "AGUARDANDO_VALIDACAO_APPROVO": 2,
    "AGUARDANDO_PAGAMENTO": 3,
    "PAGO": 4,
    "CANCELADO": 4,
}

FORMA_PARA_CG = {
    "BOLETO": "BOLETO",
    "PIX": "PIX",
    "TRANSFERENCIA": "TRANSFERENCIA",
    "DEPOSITO": "TRANSFERENCIA",
}
FORMA_DO_CG = {
    "BOLETO": Pagamento.Forma.BOLETO,
    "PIX": Pagamento.Forma.PIX,
    "TRANSFERENCIA": Pagamento.Forma.TRANSFERENCIA,
}


class ErroControleGlobal(Exception):
    """``incerto`` indica que o Controle Global pode ter recebido a conta."""

    def __init__(self, mensagem="", *, incerto=False):
        super().__init__(mensagem)
        self.incerto = incerto


# ---------------------------------------------------------------- assinatura

def integracao_ativa():
    return bool(settings.CONTROLE_GLOBAL_URL and settings.CONTROLE_GLOBAL_SEGREDO)


def assinar(metodo, caminho, corpo, timestamp, segredo=None):
    segredo = segredo if segredo is not None else settings.CONTROLE_GLOBAL_SEGREDO
    if isinstance(corpo, str):
        corpo = corpo.encode()
    mensagem = f"{timestamp}\n{metodo.upper()}\n{caminho}\n".encode() + (corpo or b"")
    return hmac.new(segredo.encode(), mensagem, hashlib.sha256).hexdigest()


def assinatura_valida(request):
    segredo = settings.CONTROLE_GLOBAL_SEGREDO
    if not segredo:
        return False
    timestamp = request.headers.get(CABECALHO_TEMPO, "")
    recebida = request.headers.get(CABECALHO_ASSINATURA, "")
    if not timestamp.isdigit() or abs(time.time() - int(timestamp)) > TOLERANCIA_ASSINATURA:
        return False
    esperada = assinar(request.method, request.path, request.body, timestamp, segredo)
    return hmac.compare_digest(esperada, recebida)


def _chamar(metodo, caminho, payload=None):
    url = f"{settings.CONTROLE_GLOBAL_URL}{caminho}"
    corpo = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else b""
    timestamp = str(int(time.time()))
    cabecalhos = {
        CABECALHO_TEMPO: timestamp,
        CABECALHO_ASSINATURA: assinar(metodo, urlsplit(url).path, corpo, timestamp),
    }
    if payload is not None:
        cabecalhos["Content-Type"] = "application/json"
    try:
        resposta = requests.request(metodo, url, data=corpo or None, headers=cabecalhos, timeout=settings.CONTROLE_GLOBAL_TIMEOUT)
    except requests.RequestException as erro:
        raise ErroControleGlobal(
            f"Controle Global indisponível: {erro.__class__.__name__}.", incerto=not isinstance(erro, requests.ConnectTimeout),
        ) from erro
    return resposta


def _mensagem_erro(resposta):
    try:
        return str(resposta.json().get("erro") or "")[:500] or f"HTTP {resposta.status_code}"
    except ValueError:
        return f"HTTP {resposta.status_code}"


# ---------------------------------------------------------------- envio

def _texto(valor):
    return (valor or "").strip()


def montar_payload(titulo):
    fornecedor = titulo.fornecedor
    aprovacao = titulo.aprovacoes.filter(ciclo=titulo.ciclo_aprovacao).select_related("usuario").first()
    documento = _texto(titulo.beneficiario_documento) or _texto(getattr(fornecedor, "documento", ""))
    return {
        "referencia": titulo.numero,
        "solicitante_email": _texto(getattr(titulo.criado_por, "email", "")),
        "aprovado_por_email": _texto(getattr(getattr(aprovacao, "usuario", None), "email", "")),
        "aprovado_em": aprovacao.criado_em.isoformat() if aprovacao else None,
        "descricao": (titulo.descricao or "")[:255],
        "justificativa": titulo.especificacao_pagamento or titulo.observacao or "",
        "valor": str(titulo.valor_liquido.quantize(Decimal("0.01"))),
        "vencimento": titulo.vencimento.isoformat() if titulo.vencimento else None,
        "forma": FORMA_PARA_CG.get(titulo.meio_pagamento, "OUTRO"),
        "documento_numero": titulo.documento_numero or "",
        "apropriacao_codigo": getattr(titulo.plano_financeiro, "codigo", "") or "",
        "obra_nome": titulo.obra.nome if titulo.obra_id else "",
        "fornecedor": {
            "nome": _texto(getattr(fornecedor, "nome", "")) or _texto(titulo.beneficiario_nome),
            "fantasia": _texto(getattr(fornecedor, "nome_fantasia", "")),
            "documento": documento,
            "email": _texto(getattr(fornecedor, "email", "")),
            "telefone": _texto(getattr(fornecedor, "telefone", "")),
            "estado": _texto(getattr(fornecedor, "estado", "")),
            "municipio": _texto(getattr(fornecedor, "cidade", "")),
        },
        "conta": {
            "banco": _texto(titulo.beneficiario_banco) or _texto(getattr(fornecedor, "banco", "")),
            "agencia": _texto(titulo.beneficiario_agencia) or _texto(getattr(fornecedor, "agencia", "")),
            "conta": _texto(titulo.beneficiario_conta_corrente) or _texto(getattr(fornecedor, "conta_corrente", "")),
            "tipo": _texto(titulo.beneficiario_operacao) or _texto(getattr(fornecedor, "operacao_bancaria", "")),
            "titular": _texto(titulo.beneficiario_titular) or _texto(getattr(fornecedor, "titular_conta", "")) or _texto(titulo.beneficiario_exibicao),
            "documento_titular": documento,
            "pix": _texto(titulo.beneficiario_pix) or _texto(getattr(fornecedor, "pix", "")),
        },
    }


def agendar_envio(titulo):
    """Chamado dentro da transação da aprovação. Envia depois do commit."""
    if not integracao_ativa():
        return None
    envio, _ = EnvioControleGlobal.objects.get_or_create(titulo=titulo, defaults={"referencia": titulo.numero})
    if envio.situacao != EnvioControleGlobal.Situacao.ENVIADO:
        EnvioControleGlobal.objects.filter(pk=envio.pk).update(situacao=EnvioControleGlobal.Situacao.PENDENTE)
        transaction.on_commit(lambda pk=titulo.pk: enviar_titulo(pk))
    return envio


def enviar_titulo(titulo_id):
    """Envia (ou reenvia) a conta ao Controle Global. Nunca levanta exceção."""
    if not integracao_ativa():
        return None
    with transaction.atomic():
        # PENDENTE trava a conta: nada pode mudá-la entre a leitura dos dados e a resposta.
        TituloPagar.objects.select_for_update().get(pk=titulo_id)
        titulo = TituloPagar.objects.select_related("fornecedor", "obra", "plano_financeiro", "criado_por").get(pk=titulo_id)
        envio, _ = EnvioControleGlobal.objects.get_or_create(titulo=titulo, defaults={"referencia": titulo.numero})
        if envio.situacao == EnvioControleGlobal.Situacao.ENVIADO:
            return envio
        aprovada = titulo.status in {TituloPagar.Status.APROVADO, TituloPagar.Status.PAGO}
        if aprovada:
            EnvioControleGlobal.objects.filter(pk=envio.pk).update(situacao=EnvioControleGlobal.Situacao.PENDENTE)
    if not aprovada:
        _registrar_falha(envio, "A conta não está mais aprovada; envio suspenso.", incerto=envio.resultado_incerto)
        return envio
    try:
        resposta = _chamar("POST", CAMINHO_API_CG, montar_payload(titulo))
        if resposta.status_code not in (200, 201):
            raise ErroControleGlobal(_mensagem_erro(resposta), incerto=not 400 <= resposta.status_code < 500)
        dados = resposta.json()
    except (ErroControleGlobal, ValueError) as erro:
        # Aceite com corpo ilegível também é incerto: a conta provavelmente foi criada lá.
        _registrar_falha(envio, str(erro) or "Resposta inválida do Controle Global.", incerto=getattr(erro, "incerto", True))
        return envio

    agora = timezone.now()
    EnvioControleGlobal.objects.filter(pk=envio.pk).update(
        situacao=EnvioControleGlobal.Situacao.ENVIADO, tentativas=envio.tentativas + 1,
        ultimo_erro="", resultado_incerto=False, ultima_tentativa_em=agora, enviado_em=agora, atualizado_em=agora,
    )
    registrar_evento(titulo, "CONTROLE_GLOBAL_ENVIADO",
                     f"Enviada ao Controle Global ({dados.get('solicitacao') or '—'} · {dados.get('titulo') or '—'}).",
                     None, {"solicitacao_cg": dados.get("solicitacao"), "titulo_cg": dados.get("titulo")})
    try:
        aplicar_estado(dados)
    except ErroControleGlobal as erro:
        logger.warning("Estado do Controle Global não aplicado para %s: %s", titulo.numero, erro)
    return EnvioControleGlobal.objects.get(pk=envio.pk)


def tratar_envio_pendente(envio):
    """Reenvia a conta aprovada. Se ela deixou a aprovação com envio incerto, apenas consulta o Controle Global."""
    aprovada = envio.titulo.status in {TituloPagar.Status.APROVADO, TituloPagar.Status.PAGO}
    if aprovada or not envio.resultado_incerto or not integracao_ativa():
        return enviar_titulo(envio.titulo_id)
    try:
        resposta = _chamar("GET", f"{CAMINHO_API_CG}{quote(envio.referencia, safe='')}/")
        if resposta.status_code == 200:
            return aplicar_estado(resposta.json())
        if resposta.status_code == 404:
            _registrar_falha(envio, "A conta não consta no Controle Global e não está mais aprovada; envio suspenso.")
    except (ErroControleGlobal, ValueError) as erro:
        logger.warning("Envio incerto não esclarecido para %s: %s", envio.referencia, erro)
    return EnvioControleGlobal.objects.get(pk=envio.pk)


def _registrar_falha(envio, mensagem, *, incerto=False):
    agora = timezone.now()
    primeira_falha = envio.situacao != EnvioControleGlobal.Situacao.ERRO
    EnvioControleGlobal.objects.filter(pk=envio.pk).update(
        situacao=EnvioControleGlobal.Situacao.ERRO, tentativas=envio.tentativas + 1,
        ultimo_erro=mensagem[:1000], resultado_incerto=incerto, ultima_tentativa_em=agora, atualizado_em=agora,
    )
    if primeira_falha:
        registrar_evento(envio.titulo, "CONTROLE_GLOBAL_ERRO", f"Falha ao enviar ao Controle Global: {mensagem}"[:500])
    logger.warning("Envio ao Controle Global falhou para %s: %s", envio.referencia, mensagem)


# ---------------------------------------------------------------- retorno

def _decimal(valor):
    if valor in (None, ""):
        return None
    try:
        return Decimal(str(valor)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        raise ErroControleGlobal("Valor pago inválido.")


def aplicar_estado(dados):
    """Aplica no ERP o estado de um título do Controle Global. Idempotente."""
    referencia = str(dados.get("referencia") or "")
    status = str(dados.get("status") or "")
    if status not in ORDEM_STATUS:
        raise ErroControleGlobal("Status desconhecido.")
    baixar_depois = False
    with transaction.atomic():
        envio = EnvioControleGlobal.objects.select_for_update().select_related("titulo").filter(referencia=referencia).first()
        if not envio:
            raise ErroControleGlobal("Referência não encontrada no ERP.")
        anterior = envio.status_cg
        if anterior and ORDEM_STATUS[status] < ORDEM_STATUS.get(anterior, 0):
            return envio  # evento atrasado

        envio.situacao = EnvioControleGlobal.Situacao.ENVIADO
        envio.solicitacao_cg = str(dados.get("solicitacao") or envio.solicitacao_cg)[:32]
        envio.titulo_cg = str(dados.get("titulo") or envio.titulo_cg)[:32]
        envio.status_cg = status
        envio.numero_mega = str(dados.get("numero_mega") or envio.numero_mega)[:100]
        envio.data_lancamento_mega = parse_date(dados.get("data_lancamento") or "") or envio.data_lancamento_mega
        envio.validado_approvo_em = parse_datetime(dados.get("validado_approvo_em") or "") or envio.validado_approvo_em
        envio.data_pagamento_cg = parse_date(dados.get("data_pagamento") or "") or envio.data_pagamento_cg
        envio.valor_pago_cg = _decimal(dados.get("valor_pago")) or envio.valor_pago_cg
        envio.atualizado_cg_em = timezone.now()

        titulo = TituloPagar.objects.select_for_update().get(pk=envio.titulo_id)
        if status != anterior:
            descricao = f"Controle Global: {EnvioControleGlobal.StatusCG(status).label}"
            if status == "AGUARDANDO_VALIDACAO_APPROVO" and envio.numero_mega:
                descricao += f" (Mega nº {envio.numero_mega})"
            registrar_evento(titulo, f"CONTROLE_GLOBAL_{status}", descricao[:500], None, {
                "status_anterior": anterior, "status_novo": status,
                "titulo_cg": envio.titulo_cg, "numero_mega": envio.numero_mega,
            })

        if status == "PAGO" and titulo.status != TituloPagar.Status.PAGO:
            baixar_depois = _baixar_pagamento(envio, titulo, dados)
        envio.save()

    if baixar_depois:
        transaction.on_commit(lambda pk=envio.pk: baixar_comprovante(pk))
    return envio


def _baixar_pagamento(envio, titulo, dados):
    from financeiro.services.pagamentos import registrar_pagamento

    valor_pago = envio.valor_pago_cg
    if valor_pago is None or valor_pago != titulo.valor_liquido:
        mensagem = (f"Pagamento no Controle Global de {valor_pago} difere do valor da conta "
                    f"({titulo.valor_liquido}). Baixa automática não realizada; confira manualmente.")
        envio.ultimo_erro = mensagem
        registrar_evento(titulo, "CONTROLE_GLOBAL_DIVERGENCIA", mensagem[:500])
        return False
    try:
        registrar_pagamento(
            titulo=titulo,
            data_pagamento=envio.data_pagamento_cg or timezone.localdate(),
            forma=FORMA_DO_CG.get(str(dados.get("forma") or ""), Pagamento.Forma.OUTRO),
            usuario=None,
            referencia_bancaria=f"Controle Global {envio.titulo_cg}"[:120],
            observacao=f"Baixa automática pelo Controle Global ({envio.titulo_cg}).",
        )
    except ValidationError as erro:
        mensagem = "Baixa automática não realizada: " + "; ".join(erro.messages)
        envio.ultimo_erro = mensagem[:1000]
        registrar_evento(titulo, "CONTROLE_GLOBAL_DIVERGENCIA", mensagem[:500])
        return False
    envio.ultimo_erro = ""
    envio.comprovante_pendente = bool(dados.get("tem_comprovante"))
    return envio.comprovante_pendente


def baixar_comprovante(envio_id):
    """Copia o comprovante do Controle Global para o Pagamento do ERP."""
    envio = EnvioControleGlobal.objects.select_related("titulo").get(pk=envio_id)
    if not envio.comprovante_pendente or not integracao_ativa():
        return False
    pagamento = Pagamento.objects.filter(titulo_id=envio.titulo_id, status=Pagamento.Status.EFETIVADO).first()
    if not pagamento or pagamento.comprovante:
        EnvioControleGlobal.objects.filter(pk=envio.pk).update(comprovante_pendente=False)
        return False
    try:
        resposta = _chamar("GET", f"{CAMINHO_API_CG}{quote(envio.referencia, safe='')}/comprovante/")
    except ErroControleGlobal as erro:
        logger.warning("Comprovante do Controle Global não baixado (%s): %s", envio.referencia, erro)
        return False
    if resposta.status_code != 200 or not resposta.content:
        logger.warning("Comprovante do Controle Global não baixado (%s): HTTP %s", envio.referencia, resposta.status_code)
        return False
    nome = _nome_arquivo(resposta, envio)
    pagamento.comprovante.save(nome, ContentFile(resposta.content), save=False)
    pagamento.save(update_fields=["comprovante"])
    EnvioControleGlobal.objects.filter(pk=envio.pk).update(comprovante_pendente=False)
    registrar_evento(envio.titulo, "CONTROLE_GLOBAL_COMPROVANTE", "Comprovante de pagamento recebido do Controle Global.")
    return True


def _nome_arquivo(resposta, envio):
    disposicao = resposta.headers.get("Content-Disposition", "")
    extensao = ".pdf"
    if "filename=" in disposicao:
        nome = disposicao.split("filename=", 1)[1].strip().strip('"')
        if "." in nome:
            extensao = "." + nome.rsplit(".", 1)[1][:5].lower()
    return f"comprovante_{envio.referencia}{extensao}"


def consultar_estado(envio):
    """Busca no Controle Global o estado atual (conciliação)."""
    resposta = _chamar("GET", f"{CAMINHO_API_CG}{quote(envio.referencia, safe='')}/")
    if resposta.status_code != 200:
        raise ErroControleGlobal(_mensagem_erro(resposta))
    try:
        return aplicar_estado(resposta.json())
    except ValueError as erro:
        raise ErroControleGlobal("Resposta inválida do Controle Global.") from erro
