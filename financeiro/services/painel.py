"""Indicadores da visão geral. Cada cartão usa o mesmo recorte da listagem para a qual aponta."""
from django.db.models import Case, CharField, Count, F, Q, Sum, Value, When
from django.db.models.functions import Coalesce, TruncMonth

from financeiro.models import Pagamento, TituloPagar
from financeiro.services.agenda import MOEDA, STATUS_VISIVEIS, saldo_titulo_sql
from financeiro.services.fluxo_caixa import filtro_titulos_abertos

INDICADORES = ("conferencia", "aprovacao", "aprovado", "vencido", "a_vencer")


def indicadores_painel(titulos, hoje, inicio, fim):
    """Posição atual das etapas e movimento do período, em duas consultas."""
    abertos = filtro_titulos_abertos()
    filtros = {
        "conferencia": TituloPagar.filtro_em_conferencia(),
        "aprovacao": Q(status=TituloPagar.Status.AGUARDANDO_APROVACAO),
        "aprovado": Q(status=TituloPagar.Status.APROVADO),
        "vencido": abertos & Q(vencimento__lt=hoje),
        "a_vencer": abertos & Q(vencimento__range=(max(inicio, hoje), fim)),
    }
    saldo = saldo_titulo_sql()
    totais = titulos.order_by().aggregate(**{
        f"{nome}_{medida}": agregador
        for nome, filtro in filtros.items()
        for medida, agregador in (("valor", Sum(saldo, filter=filtro)), ("quantidade", Count("pk", filter=filtro)))
    })
    pagos = Pagamento.objects.filter(
        status=Pagamento.Status.EFETIVADO, titulo__in=titulos, data_pagamento__range=(inicio, fim),
    ).aggregate(valor=Sum("valor"), quantidade=Count("pk"))
    resultado = {
        nome: {"valor": totais[f"{nome}_valor"] or 0, "quantidade": totais[f"{nome}_quantidade"]} for nome in INDICADORES
    }
    resultado["pago"] = {"valor": pagos["valor"] or 0, "quantidade": pagos["quantidade"]}
    return resultado


def contadores_do_menu():
    return TituloPagar.objects.aggregate(
        conferencia=Count("pk", filter=TituloPagar.filtro_em_conferencia()),
        aprovacoes=Count("pk", filter=Q(status=TituloPagar.Status.AGUARDANDO_APROVACAO)),
    )


# ------------------------------------------------------------- visões agrupadas

AGRUPAMENTOS = (
    ("status", "Situação"), ("obra", "Obra"), ("fornecedor", "Fornecedor"), ("vencimento", "Mês de vencimento"),
    ("pedido", "Pedido"), ("origem", "Origem"), ("apropriacao", "Apropriação"),
)


def agrupar_titulos(qs, visao, *, limite=100):
    """Resume um recorte de contas. Cada linha devolve os filtros que abrem as contas correspondentes."""
    liquido = F("valor_original") + F("juros") + F("multa") + F("outros_acrescimos") - F("desconto")
    medidas = {"quantidade": Count("pk"), "valor": Sum(liquido, output_field=MOEDA), "saldo": Sum(saldo_titulo_sql())}
    qs = qs.order_by()
    if visao == "status":
        situacao = Case(
            When(TituloPagar.filtro_em_conferencia(), then=Value("CONFERENCIA")),
            default=F("status"), output_field=CharField(),
        )
        rotulos = {**dict(TituloPagar.Status.choices), **dict(STATUS_VISIVEIS)}
        ordem = [codigo for codigo, _ in STATUS_VISIVEIS]
        linhas = qs.annotate(grupo=situacao).values("grupo").annotate(**medidas)
        linhas = sorted(linhas, key=lambda linha: ordem.index(linha["grupo"]) if linha["grupo"] in ordem else 99)
        return [{**linha, "rotulo": rotulos.get(linha["grupo"], linha["grupo"]), "filtro": {"status": linha["grupo"]}} for linha in linhas]
    if visao == "origem":
        rotulos = dict(TituloPagar.Origem.choices)
        linhas = qs.values("origem").annotate(**medidas).order_by("-valor")
        return [{**linha, "rotulo": rotulos.get(linha["origem"], linha["origem"]), "filtro": {"origem": linha["origem"]}} for linha in linhas]
    if visao == "vencimento":
        linhas = qs.annotate(grupo=TruncMonth("vencimento")).values("grupo").annotate(**medidas).order_by("grupo")
        return [{
            **linha, "rotulo": linha["grupo"].strftime("%m/%Y") if linha["grupo"] else "Sem vencimento",
            "filtro": {"periodo": "mes", "mes": linha["grupo"].strftime("%Y-%m")} if linha["grupo"] else {},
        } for linha in linhas]
    campo, rotulo, vazio = {
        "obra": ("obra_id", F("obra__nome"), "Sem obra"),
        "fornecedor": ("fornecedor_id", Coalesce("fornecedor__nome", "beneficiario_nome"), "Sem fornecedor"),
        "pedido": ("pedido_id", F("pedido__numero"), "Sem pedido"),
        "apropriacao": ("plano_financeiro_id", F("plano_financeiro__nome"), "Sem apropriação"),
    }[visao]
    linhas = qs.annotate(rotulo_grupo=rotulo).values(campo, "rotulo_grupo").annotate(**medidas).order_by("-valor", campo)[:limite]
    return [{
        **linha, "rotulo": linha["rotulo_grupo"] or vazio, "filtro": {visao: linha[campo]} if linha[campo] else {},
    } for linha in linhas]
