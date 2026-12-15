"""Recorte da fila de conferência, compartilhado pela tela, pela exportação e pelo painel."""
from django.db.models import Count, Exists, F, OuterRef, Q, Sum

from compras.models import RecebimentoPedido
from financeiro.models import AnexoTituloPagar, TituloPagar
from financeiro.services.agenda import _data, filtrar_titulos_base, saldo_titulo_sql

SITUACOES = (
    ("pendente", "Pendente"), ("concluida", "Concluída, aguardando envio"),
    ("devolvida", "Reprovada ou com correção"), ("divergencia", "Com pendência de Compras"),
)
DOCUMENTACAO = (("sem", "Sem documento"), ("com", "Com documento"), ("compras", "NF disponível em Compras"))
ORDENACOES = {
    "numero": "numero", "pedido": "pedido__numero", "obra": "obra__nome", "fornecedor": "beneficiario_nome",
    "parcela": "parcela_ordem", "valor": "valor_original", "vencimento": "vencimento",
}


def recorte_conferencia(parametros):
    filtros = parametros.copy()
    filtros["status"] = "CONFERENCIA"
    qs = filtrar_titulos_base(filtros).annotate(
        tem_documento=Q(Exists(AnexoTituloPagar.objects.filter(titulo_id=OuterRef("pk")))) | ~Q(arquivo_documento=""),
        tem_nf_compras=Exists(
            RecebimentoPedido.objects.filter(pedido_id=OuterRef("pedido_id")).exclude(arquivo_nota_fiscal="")
            .exclude(arquivo_nota_fiscal__isnull=True)
        ),
    )
    situacao = filtros.get("situacao")
    if situacao == "pendente":
        qs = qs.filter(status=TituloPagar.Status.PREVISTA, conferido_em__isnull=True)
    elif situacao == "concluida":
        qs = qs.filter(conferido_em__isnull=False)
    elif situacao == "devolvida":
        qs = qs.filter(status__in=TituloPagar.STATUS_DEVOLVIDOS)
    elif situacao == "divergencia":
        qs = qs.filter(dados_origem__pendencias__0__isnull=False)
    documentacao = filtros.get("documentacao")
    if documentacao in {"sem", "com"}:
        qs = qs.filter(tem_documento=documentacao == "com")
    elif documentacao == "compras":
        qs = qs.filter(tem_documento=False, tem_nf_compras=True)
    if filtros.get("vencimento") == "sem":
        qs = qs.filter(vencimento__isnull=True)
    for parametro, campo in (
        ("vencimento_de", "vencimento__gte"), ("vencimento_ate", "vencimento__lte"),
        ("criada_de", "criado_em__date__gte"), ("criada_ate", "criado_em__date__lte"),
    ):
        if filtros.get(parametro):
            data = _data(filtros[parametro])
            qs = qs.filter(**{campo: data}) if data else qs.none()
    return qs, filtros


def ordenar_conferencia(qs, ordem):
    """Vencimento pendente vai para o fim: ele mesmo é uma pendência visível na fila."""
    ordem = ordem or ""
    campo = ORDENACOES.get(ordem.lstrip("-"))
    if campo is None:
        ordem, campo = "vencimento", "vencimento"
    expressao = F(campo).desc(nulls_last=True) if ordem.startswith("-") else F(campo).asc(nulls_last=True)
    return qs.order_by(expressao, "pedido_id", "parcela_ordem", "pk"), ordem


def resumo_titulos(qs):
    """Quantidade e saldo de um recorte, na mesma regra usada por todas as listagens."""
    totais = qs.order_by().aggregate(quantidade=Count("pk"), valor=Sum(saldo_titulo_sql()))
    return {"quantidade": totais["quantidade"], "valor": totais["valor"] or 0}
