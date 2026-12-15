import json

from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from financeiro.models import EnvioControleGlobal
from financeiro.services.controle_global import (
    ErroControleGlobal, aplicar_estado, assinatura_valida, consultar_estado, tratar_envio_pendente,
)
from financeiro.services.permissoes import financeiro_acao_required


@csrf_exempt
@require_POST
def controle_global_status(request):
    """Webhook chamado pelo Controle Global a cada mudança de status do título.

    Não usa sessão nem CSRF: a autenticação é a assinatura HMAC do corpo.
    """
    if not assinatura_valida(request):
        return JsonResponse({"erro": "Assinatura inválida."}, status=401)
    try:
        dados = json.loads(request.body)
    except ValueError:
        return JsonResponse({"erro": "JSON inválido."}, status=400)
    if not isinstance(dados, dict):
        return JsonResponse({"erro": "JSON inválido."}, status=400)
    try:
        envio = aplicar_estado(dados)
    except ErroControleGlobal as erro:
        codigo = 404 if "não encontrada" in str(erro) else 400
        return JsonResponse({"erro": str(erro)}, status=codigo)
    return JsonResponse({"ok": True, "referencia": envio.referencia, "status": envio.status_cg})


@financeiro_acao_required("EDITAR_TITULOS")
@require_POST
def titulo_reenviar_controle_global(request, pk):
    envio = get_object_or_404(EnvioControleGlobal, titulo_id=pk)
    if envio.situacao == EnvioControleGlobal.Situacao.ENVIADO:
        try:
            consultar_estado(envio)
            messages.success(request, "Status atualizado com o Controle Global.")
        except ErroControleGlobal as erro:
            messages.error(request, f"Não foi possível consultar o Controle Global: {erro}")
    else:
        envio = tratar_envio_pendente(envio)
        if envio and envio.situacao == EnvioControleGlobal.Situacao.ENVIADO:
            messages.success(request, "Conta enviada ao Controle Global.")
        else:
            messages.error(request, f"Envio ao Controle Global falhou: {envio.ultimo_erro if envio else 'integração desligada.'}")
    return redirect("financeiro:titulo_detalhe", pk=pk)
