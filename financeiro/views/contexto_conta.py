"""Dados de uma conta apresentados na conferência, na aprovação e no detalhe."""
from decimal import Decimal

from compras.models import RecebimentoPedido
from financeiro.models import TituloPagar
from financeiro.services.conferencia import divergencias_do_titulo, pedidos_da_conta, pendencias_obrigatorias, titulos_relacionados

CONSULTA_CONTA = (
    "fornecedor", "obra", "plano_financeiro__pai", "pedido__processo__comprador", "pedido__processo__apropriacao",
    "pedido__responsavel", "pagamento", "conferido_por", "criado_por",
)


def contexto_da_conta(titulo):
    pedidos = list(
        pedidos_da_conta(titulo).select_related(
            "fornecedor", "obra", "responsavel", "processo__comprador", "processo__apropriacao",
        ).prefetch_related("itens", "anexos")
    )
    anexos = list(titulo.anexos.select_related("enviado_por"))
    vinculados = {anexo.arquivo.name for anexo in anexos} | {titulo.arquivo_documento.name if titulo.arquivo_documento else ""}
    # Em títulos antigos vinculados a uma entrega, só a nota daquela entrega é exibida.
    recebimentos = RecebimentoPedido.objects.filter(pedido__in=pedidos).select_related("pedido").order_by("pk")
    if titulo.recebimento_id:
        recebimentos = recebimentos.filter(pk=titulo.recebimento_id)
    notas = [r for r in recebimentos if r.arquivo_nota_fiscal]
    for nota in notas:
        nota.vinculada = nota.arquivo_nota_fiscal.name in vinculados
    relacionadas = []
    if titulo.pedido_id or titulo.exige_conferencia or (titulo.parcela_total or 1) > 1:
        relacionadas = list(titulos_relacionados(titulo).select_related("pagamento"))
    contratado = sum((pedido.valor_total for pedido in pedidos), Decimal("0"))
    total_parcelas = sum((conta.valor_liquido for conta in relacionadas), Decimal("0"))
    return {
        "titulo": titulo,
        "pedidos": pedidos,
        "pedido": pedidos[0] if len(pedidos) == 1 else None,
        "contratado": contratado,
        "anexos": anexos,
        "anexos_pedido": [anexo for pedido in pedidos for anexo in pedido.anexos.all()],
        "notas_fiscais_pedido": notas,
        "relacionadas": relacionadas,
        "total_parcelas": total_parcelas,
        "diferenca_parcelas": total_parcelas - contratado if pedidos and relacionadas else Decimal("0"),
        "divergencias": divergencias_do_titulo(titulo) if titulo.exige_conferencia else [],
        "obrigatorias": pendencias_obrigatorias(titulo) if titulo.em_conferencia and titulo.exige_conferencia else [],
        "ultima_devolucao": next((
            decisao for decisao in titulo.aprovacoes.select_related("usuario").order_by("-ciclo") if decisao.decisao != "APROVADO"
        ), None) if titulo.status in TituloPagar.STATUS_DEVOLVIDOS else None,
        "historico": titulo.historico.select_related("usuario").order_by("-criado_em", "-pk"),
        "malotes": titulo.itens_relatorio_pagamento.select_related("relatorio").order_by("-relatorio_id"),
    }
