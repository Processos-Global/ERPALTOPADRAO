from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from cadastros.models import Fornecedor
from compras.models import RecebimentoPedido
from financeiro.forms.conferencia import AnexosConferenciaForm, ConferenciaForm
from financeiro.models import TituloPagar
from financeiro.services.agenda import _inteiro_positivo
from financeiro.services.aprovacoes import enviar_para_aprovacao
from financeiro.services.conciliacao import contratacoes_sem_cobertura
from financeiro.services.conferencia import (
    anexar_documentos, aplicar_data_base, compartilhar_documentos, definir_parcelamento, devolver_para_conferencia,
    finalizar_conferencia, resolver_pendencias_origem, salvar_conferencia, vincular_nota_recebimento,
)
from financeiro.services.fila_conferencia import (
    DOCUMENTACAO, SITUACOES, ordenar_conferencia, recorte_conferencia, resumo_titulos,
)
from financeiro.services.permissoes import financeiro_acao_required, possui_acao_financeiro
from obras.models import Obra

from .contexto_conta import CONSULTA_CONTA, contexto_da_conta


def _erros(exc):
    return " ".join(exc.messages)


@financeiro_acao_required("VISUALIZAR")
@require_safe
def conferencia_lista(request):
    qs, filtros = recorte_conferencia(request.GET)
    contas, ordem = ordenar_conferencia(qs, request.GET.get("ordem"))
    pagina = Paginator(contas.select_related("obra", "fornecedor", "pedido__responsavel", "criado_por", "pagamento"), 40).get_page(
        request.GET.get("page"),
    )
    pode_editar = possui_acao_financeiro(request.user, "EDITAR_TITULOS")
    return render(request, "financeiro/conferencia_lista.html", {
        "page_obj": pagina, "filtros": filtros, "ordem": ordem, "resumo": resumo_titulos(qs),
        "situacoes": SITUACOES, "documentacoes": DOCUMENTACAO,
        "origens": [(codigo, rotulo) for codigo, rotulo in TituloPagar.Origem.choices
                    if codigo in TituloPagar.ORIGENS_COM_CONFERENCIA or codigo == TituloPagar.Origem.MANUAL],
        "obras": Obra.objects.order_by("nome"),
        "fornecedor_selecionado": Fornecedor.objects.filter(pk=_inteiro_positivo(filtros.get("fornecedor"))).first(),
        "pode_editar": pode_editar,
        "pode_enviar_lote": pode_editar and any(conta.conferido_em for conta in pagina),
        "pedidos_legados": len(contratacoes_sem_cobertura()) if pode_editar else 0,
    })


def _conta(pk):
    return get_object_or_404(TituloPagar.objects.select_related(*CONSULTA_CONTA), pk=pk)


@financeiro_acao_required("VISUALIZAR")
@require_http_methods(["GET", "POST"])
def conferencia_detalhe(request, pk):
    titulo = _conta(pk)
    if not titulo.exige_conferencia or not titulo.em_conferencia:
        if request.method == "POST":
            messages.error(request, "A conta não está mais em conferência. Nenhum dado foi alterado.")
        return redirect("financeiro:titulo_detalhe", pk=pk)
    pode_editar = possui_acao_financeiro(request.user, "EDITAR_TITULOS")
    if request.method == "POST":
        if not pode_editar:
            raise PermissionDenied("Você não possui permissão para executar esta ação no Financeiro.")
        # O ModelForm altera a própria instância; o serviço compara com a versão gravada.
        form = ConferenciaForm(request.POST, instance=_conta(pk))
        if form.is_valid():
            dados = dict(form.cleaned_data)
            motivo = dados.pop("motivo_ajuste", "")
            finalizar = request.POST.get("acao") == "finalizar"
            try:
                with transaction.atomic():
                    salvar_conferencia(titulo, usuario=request.user, dados=dados, motivo=motivo)
                    if finalizar:
                        finalizar_conferencia(titulo, usuario=request.user, justificativa=request.POST.get("justificativa", ""))
            except ValidationError as exc:
                if hasattr(exc, "error_dict"):
                    for campo, erros in exc.error_dict.items():
                        form.add_error(campo, erros)
                else:
                    for erro in exc.messages:
                        form.add_error(None, erro)
            else:
                messages.success(
                    request,
                    f"Conferência da conta {titulo.numero} concluída. O envio para aprovação depende da sua confirmação."
                    if finalizar else f"Conferência da conta {titulo.numero} salva. A conta permanece em conferência.",
                )
                return redirect("financeiro:conferencia_detalhe", pk=pk)
        titulo = _conta(pk)
    else:
        form = ConferenciaForm(instance=_conta(pk), somente_leitura=not pode_editar)
    contexto = contexto_da_conta(titulo)
    parcelas_sem_data = [
        conta for conta in contexto["relacionadas"]
        if not conta.vencimento and conta.em_conferencia and not conta.conferido_em
        and ((conta.dados_origem or {}).get("base") or {}).get("dias") is not None
    ]
    pode_parcelar = bool(
        pode_editar and contexto["pedido"] and contexto["pedido"].contas_geradas_em
        and titulo.origem == TituloPagar.Origem.COMPRA
        and contexto["relacionadas"] and all(conta.em_conferencia for conta in contexto["relacionadas"])
    )
    return render(request, "financeiro/conferencia_detalhe.html", {
        **contexto, "form": form, "form_anexos": AnexosConferenciaForm(), "pode_editar": pode_editar,
        "parcelas_sem_data": parcelas_sem_data, "pode_parcelar": pode_parcelar,
        "justificativa": request.POST.get("justificativa", titulo.justificativa_conferencia),
    })


def _executar(request, pk, acao, sucesso, *, ancora=""):
    """Executa um serviço da conferência e devolve o resultado na própria tela."""
    titulo = get_object_or_404(TituloPagar, pk=pk)
    try:
        resultado = acao(titulo)
    except ValidationError as exc:
        messages.error(request, _erros(exc))
    else:
        messages.success(request, sucesso(resultado) if callable(sucesso) else sucesso)
    resposta = redirect("financeiro:conferencia_detalhe", pk=pk)
    if ancora:
        resposta["Location"] += f"#{ancora}"
    return resposta


@financeiro_acao_required("EDITAR_TITULOS")
@require_POST
def conferencia_anexar(request, pk):
    form = AnexosConferenciaForm(request.POST, request.FILES)
    if not form.is_valid():
        messages.error(request, " ".join(erro for erros in form.errors.values() for erro in erros))
        return redirect("financeiro:conferencia_detalhe", pk=pk)

    def sucesso(resultado):
        criados, compartilhados = resultado
        texto = f"{len(criados)} documento(s) anexado(s)."
        return f"{texto} Documentação reaproveitada em {compartilhados} parcela(s)." if compartilhados else texto

    return _executar(request, pk, lambda titulo: anexar_documentos(titulo, usuario=request.user, **form.cleaned_data), sucesso, ancora="documentos")


@financeiro_acao_required("EDITAR_TITULOS")
@require_POST
def conferencia_vincular_nota(request, pk, recebimento_pk):
    recebimento = get_object_or_404(RecebimentoPedido, pk=recebimento_pk)
    return _executar(
        request, pk,
        lambda titulo: vincular_nota_recebimento(
            titulo, recebimento, usuario=request.user, compartilhar=request.POST.get("compartilhar") == "1",
        ),
        "Nota fiscal de Compras vinculada à conta.", ancora="documentos",
    )


@financeiro_acao_required("EDITAR_TITULOS")
@require_POST
def conferencia_compartilhar(request, pk):
    return _executar(
        request, pk, lambda titulo: compartilhar_documentos(titulo, usuario=request.user),
        lambda total: f"Documentação reaproveitada em {total} parcela(s)." if total else "As demais parcelas já possuem estes documentos.",
        ancora="documentos",
    )


@financeiro_acao_required("EDITAR_TITULOS")
@require_POST
def conferencia_data_base(request, pk):
    data_base = parse_date(request.POST.get("data_base") or "")
    if not data_base:
        messages.error(request, "Informe a data a partir da qual os prazos contratados são contados.")
        return redirect("financeiro:conferencia_detalhe", pk=pk)
    return _executar(
        request, pk, lambda titulo: aplicar_data_base(titulo, usuario=request.user, data_base=data_base),
        lambda total: f"Vencimento calculado em {total} parcela(s).", ancora="parcelas",
    )


def _valor_informado(texto):
    """Aceita 1.234,56 e 1234.56."""
    texto = (texto or "").replace("R$", "").strip()
    if "," in texto:
        texto = texto.replace(".", "").replace(",", ".")
    try:
        valor = Decimal(texto)
    except InvalidOperation:
        return None
    return valor if valor.is_finite() else None


@financeiro_acao_required("EDITAR_TITULOS")
@require_POST
def conferencia_parcelamento(request, pk):
    titulo = get_object_or_404(TituloPagar.objects.select_related("pedido"), pk=pk)
    valores, datas = request.POST.getlist("parcela_valor"), request.POST.getlist("parcela_data")
    linhas = [(_valor_informado(valor), parse_date(data or "")) for valor, data in zip(valores, datas) if valor.strip() or data]
    if not titulo.pedido_id:
        messages.error(request, "Somente contas de pedidos possuem parcelamento contratado.")
        return redirect("financeiro:conferencia_detalhe", pk=pk)
    try:
        definir_parcelamento(titulo.pedido, linhas=linhas, usuario=request.user)
    except ValidationError as exc:
        messages.error(request, _erros(exc))
        return redirect("financeiro:conferencia_detalhe", pk=pk)
    messages.success(request, f"Parcelamento do pedido {titulo.pedido.numero} definido em {len(linhas)} parcela(s).")
    destino = TituloPagar.objects.filter(pedido_id=titulo.pedido_id).exclude(
        status=TituloPagar.Status.CANCELADO,
    ).order_by("parcela_ordem", "pk").first()
    return redirect("financeiro:conferencia_detalhe", pk=destino.pk)


@financeiro_acao_required("EDITAR_TITULOS")
@require_POST
def conferencia_reabrir(request, pk):
    titulo = get_object_or_404(TituloPagar, pk=pk)
    try:
        devolver_para_conferencia(titulo, usuario=request.user, motivo=request.POST.get("motivo", ""))
    except ValidationError as exc:
        messages.error(request, _erros(exc))
        return redirect("financeiro:titulo_detalhe", pk=pk)
    messages.success(request, f"A conta {titulo.numero} voltou para a conferência. A aprovação anterior não vale mais.")
    return redirect("financeiro:conferencia_detalhe", pk=pk)


@financeiro_acao_required("EDITAR_TITULOS")
@require_POST
def conta_tratar_pendencia(request, pk):
    titulo = get_object_or_404(TituloPagar, pk=pk)
    try:
        resolver_pendencias_origem(titulo, usuario=request.user, observacao=request.POST.get("observacao", ""))
        messages.success(request, "Tratamento da pendência registrado no histórico.")
    except ValidationError as exc:
        messages.error(request, _erros(exc))
    return redirect("financeiro:titulo_detalhe", pk=pk)


@financeiro_acao_required("EDITAR_TITULOS")
@require_POST
def conferencia_enviar_lote(request):
    """Envia as contas selecionadas cuja conferência já foi concluída."""
    ids = {pk for valor in request.POST.getlist("titulo") if (pk := _inteiro_positivo(valor))}
    if not ids:
        messages.warning(request, "Selecione ao menos uma conta com a conferência concluída.")
        return redirect("financeiro:conferencia")
    enviadas, erros = 0, []
    for titulo in TituloPagar.objects.filter(pk__in=ids).order_by("pk"):
        if not titulo.em_conferencia:
            continue
        try:
            enviar_para_aprovacao(titulo, usuario=request.user)
            enviadas += 1
        except ValidationError as exc:
            erros.append(f"{titulo.numero}: {_erros(exc)}")
    if enviadas:
        messages.success(request, f"{enviadas} conta(s) enviada(s) para aprovação.")
    for erro in erros[:5]:
        messages.error(request, erro)
    if len(erros) > 5:
        messages.error(request, f"Outras {len(erros) - 5} conta(s) não foram enviadas.")
    return redirect("financeiro:conferencia")
