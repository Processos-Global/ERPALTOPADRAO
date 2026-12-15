from decimal import Decimal

from django.db.models import Count, Q
from django.http import QueryDict
from django.shortcuts import render
from django.utils import timezone

from cadastros.models import Fornecedor
from financeiro.models import PlanoFinanceiro, TituloPagar
from financeiro.services.agenda import _inteiro_positivo, filtrar_titulos_base, periodo_vencimento
from financeiro.services.fila_conferencia import recorte_conferencia
from financeiro.services.fluxo_caixa import filtro_titulos_abertos, serie_desembolsos
from financeiro.services.painel import indicadores_painel
from financeiro.services.permissoes import financeiro_acao_required, possui_acao_financeiro
from obras.models import Obra

PERIODOS_PAINEL = (
    ("este_mes", "Este mês"), ("hoje", "Hoje"), ("7", "Próximos 7 dias"), ("30", "Próximos 30 dias"),
    ("mes", "Mês específico"), ("intervalo", "Intervalo de datas"),
)


def _semanas_de_desembolso(hoje, dimensoes):
    serie = serie_desembolsos(
        inicio=hoje, dias=27, obra_id=dimensoes["obra"], fornecedor=dimensoes["fornecedor"],
        classe=dimensoes["classe"], apropriacao=dimensoes["apropriacao"], origem=dimensoes["origem"],
    )["serie"]
    return [
        {"inicio": semana[0]["data"], "fim": semana[-1]["data"], "saida": sum((dia["saida"] for dia in semana), Decimal("0"))}
        for semana in (serie[indice:indice + 7] for indice in range(0, len(serie), 7))
    ]


def _pendencias_da_conferencia(filtros):
    qs, _ = recorte_conferencia(filtros)
    return qs.order_by().aggregate(
        sem_vencimento=Count("pk", filter=Q(vencimento__isnull=True)),
        sem_documento=Count("pk", filter=Q(tem_documento=False)),
        devolvidas=Count("pk", filter=Q(status__in=TituloPagar.STATUS_DEVOLVIDOS)),
        concluidas=Count("pk", filter=Q(conferido_em__isnull=False)),
    )


@financeiro_acao_required("VISUALIZAR")
def dashboard(request):
    hoje = timezone.localdate()
    dimensoes = {campo: _inteiro_positivo(request.GET.get(campo)) for campo in ("obra", "fornecedor", "classe", "apropriacao")}
    origem = request.GET.get("origem", "")
    dimensoes["origem"] = origem if origem in TituloPagar.Origem.values else ""
    filtros_links = QueryDict(mutable=True)
    filtros_links.update({chave: str(valor) for chave, valor in dimensoes.items() if valor})
    titulos = filtrar_titulos_base(filtros_links)

    parametros = request.GET.copy()
    if parametros.get("periodo") not in dict(PERIODOS_PAINEL):
        parametros["periodo"] = "este_mes"
    periodo, inicio, fim = periodo_vencimento(parametros, hoje)
    periodo_invalido = not inicio or not fim or inicio > fim
    if periodo_invalido:
        _, inicio, fim = periodo_vencimento({"periodo": "este_mes"}, hoje)

    indicadores = indicadores_painel(titulos, hoje, inicio, fim)
    proximos = titulos.filter(filtro_titulos_abertos(), vencimento__range=(max(inicio, hoje), fim))
    semanas = _semanas_de_desembolso(hoje, dimensoes)
    return render(request, "financeiro/dashboard.html", {
        "indicadores": indicadores,
        "pendencias": _pendencias_da_conferencia(filtros_links),
        "agenda": proximos.select_related("fornecedor", "obra", "pagamento").order_by("vencimento", "id")[:10],
        "periodos": PERIODOS_PAINEL, "periodo": periodo, "periodo_invalido": periodo_invalido,
        "filtros": parametros, "mes_entrada": parametros.get("mes", ""),
        "inicio": inicio, "fim": fim, "inicio_iso": inicio.isoformat(), "fim_iso": fim.isoformat(),
        "a_vencer_de": max(inicio, hoje).isoformat(),
        "dimensoes": dimensoes, "filtros_links": filtros_links,
        "obras": Obra.objects.order_by("nome"), "origens": TituloPagar.Origem.choices,
        "fornecedor_selecionado": Fornecedor.objects.filter(pk=dimensoes["fornecedor"]).first(),
        "classes_financeiras": PlanoFinanceiro.objects.filter(ativo=True, pai__isnull=True),
        "apropriacoes": PlanoFinanceiro.objects.filter(ativo=True, pai__isnull=False).select_related("pai"),
        "desembolsos": semanas, "maior_desembolso": max(semana["saida"] for semana in semanas) or Decimal("1"),
        "total_desembolsos": sum((semana["saida"] for semana in semanas), Decimal("0")),
        "pode_aprovar": possui_acao_financeiro(request.user, "APROVAR"),
        "pode_pagar": possui_acao_financeiro(request.user, "PAGAR"),
    })
