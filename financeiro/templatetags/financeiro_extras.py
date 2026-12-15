from decimal import Decimal, InvalidOperation

from django import template

from financeiro.models import TituloPagar
from financeiro.services.painel import contadores_do_menu
from financeiro.services.permissoes import (
    permissao_modulo_financeiro_permite, permissoes_modulo_financeiro_ativas, possui_acao_financeiro,
)
from usuarios.services.navegacao import acesso_menu_financeiro, menu_financeiro

register = template.Library()


@register.filter
def moeda_br(valor):
    try:
        numero = Decimal(valor or 0)
    except (InvalidOperation, TypeError, ValueError):
        numero = Decimal("0")
    texto = f"{numero:,.2f}"
    texto = texto.replace(",", "X").replace(".", ",").replace("X", ".")
    return f"R$ {texto}"


@register.filter
def numero_br(valor, casas=2):
    try:
        numero = Decimal(valor or 0)
        casas = int(casas)
    except (InvalidOperation, TypeError, ValueError):
        return "0,00"
    texto = f"{numero:,.{casas}f}"
    return texto.replace(",", "X").replace(".", ",").replace("X", ".")


@register.filter
def preco_unitario(valor):
    """Centavos sempre; as casas seguintes só quando o preço contratado as usa."""
    texto = numero_br(valor, 4)
    return f"R$ {texto[:-2]}{texto[-2:].rstrip('0')}"


@register.filter
def status_fin_classe(status):
    if status in {"PAGO", "CONFERIDO", "EFETIVADO"}:
        return "success"
    if status == "APROVADO":
        return "accent"
    if status in {"REJEITADO", "CORRECAO_SOLICITADA", "DIVERGENCIA", "ESTORNADO"}:
        return "danger"
    if status == "AGUARDANDO_APROVACAO":
        return "warning"
    if status in {"PREVISTA", "CONFERENCIA"}:
        return "info"
    return "neutral"


@register.filter
def situacao_conferencia(titulo):
    """Etapa dentro da conferência, usada na fila e no detalhe."""
    if titulo.status == "REJEITADO":
        return {"rotulo": "Reprovada", "classe": "danger"}
    if titulo.status == "CORRECAO_SOLICITADA":
        return {"rotulo": "Correção solicitada", "classe": "danger"}
    if titulo.conferido_em:
        return {"rotulo": "Concluída", "classe": "success"}
    if titulo.pendencias_origem:
        return {"rotulo": "Com pendência", "classe": "warning"}
    return {"rotulo": "Pendente", "classe": "neutral"}


LINHAS_DE_TOTAIS = ("Subtotal dos itens", "Descontos", "Frete incluso", "Total do pedido", "Observações do pedido", "Grande Fornecedor")


def _linhas_do_que_se_paga(titulo):
    return [
        linha.strip() for linha in (titulo.especificacao_pagamento or "").splitlines()
        if linha.strip() and not linha.startswith(LINHAS_DE_TOTAIS)
    ] or [titulo.descricao]


@register.filter
def o_que_se_paga(titulo):
    """Itens da conta, sem repetir os totais já exibidos na composição comercial."""
    return "\n".join(_linhas_do_que_se_paga(titulo))


@register.filter
def resumo_conta(titulo):
    """Primeira linha do que está sendo pago, para as listagens. A composição completa fica no detalhe."""
    linhas = _linhas_do_que_se_paga(titulo)
    if titulo.origem == TituloPagar.Origem.COMPRA and len(linhas) > 1:
        return f"{linhas[0]} e mais {len(linhas) - 1}"
    return linhas[0]


@register.filter
def nome_usuario(usuario):
    return (usuario.get_full_name() or usuario.get_username()) if usuario else "—"


@register.simple_tag(takes_context=True)
def ordenar(context, campo):
    """Próxima ordenação de uma coluna: crescente e, no segundo clique, decrescente."""
    parametros = context["request"].GET.copy()
    parametros.pop("page", None)
    parametros["ordem"] = f"-{campo}" if context.get("ordem") == campo else campo
    return f"?{parametros.urlencode()}"


@register.simple_tag
def contadores_financeiro():
    return contadores_do_menu()


@register.simple_tag(takes_context=True)
def pode_financeiro(context, acao):
    request = context.get("request")
    return bool(request and possui_acao_financeiro(request.user, acao))


@register.simple_tag(takes_context=True)
def navegacao_financeiro(context):
    if "financeiro_menu" in context:
        return context["financeiro_menu"]

    request = context.get("request")
    if not request or not request.user.is_authenticated or not request.user.is_active:
        return {}
    usuario = request.user
    permissao = None if usuario.is_superuser else permissoes_modulo_financeiro_ativas().filter(usuario=usuario).first()

    def permite(acao):
        return usuario.is_superuser or (permissao is not None and permissao_modulo_financeiro_permite(permissao, acao))

    return menu_financeiro(request, acesso_menu_financeiro(permite))


# Eventos cuja descrição é a justificativa escrita por uma pessoa.
ROTULOS_EVENTOS = {
    "AJUSTE_VALOR": "Valor a pagar ajustado", "CONFERENCIA_FINALIZADA": "Conferência concluída",
    "CONFERENCIA_REABERTA": "Conferência reaberta", "APROVACAO_INVALIDADA": "Aprovação invalidada",
    "APROVADO": "Conta aprovada", "REJEITADO": "Conta reprovada", "CORRECAO_SOLICITADA": "Correção solicitada",
    "CANCELADO": "Conta cancelada", "CANCELADO_ORIGEM": "Conta cancelada pela origem",
    "SINCRONIZACAO_ORIGEM": "Alteração em Compras", "PENDENCIA_ORIGEM": "Pendência de Compras",
    "PENDENCIA_ORIGEM_TRATADA": "Pendência tratada",
}


@register.filter
def rotulo_do_evento(evento):
    return ROTULOS_EVENTOS.get(evento.evento, "")


ROTULOS_CAMPOS = {
    "valor_original": "Valor da parcela", "desconto": "Desconto", "juros": "Juros", "multa": "Multa",
    "outros_acrescimos": "Outros acréscimos", "vencimento": "Vencimento", "data_emissao": "Emissão do documento",
    "competencia": "Competência", "plano_financeiro": "Apropriação", "documento_numero": "Documento",
    "meio_pagamento": "Forma de pagamento", "observacao": "Observações",
}
CAMPOS_MONETARIOS = {"valor_original", "desconto", "juros", "multa", "outros_acrescimos"}


def _valor_do_historico(campo, valor):
    if not valor:
        return ""
    if campo in CAMPOS_MONETARIOS:
        return moeda_br(valor)
    if campo in {"vencimento", "data_emissao", "competencia"} and len(valor) == 10:
        return "/".join(reversed(valor.split("-")))
    if campo == "meio_pagamento":
        return dict(TituloPagar._meta.get_field(campo).choices).get(valor, valor)
    return valor


@register.filter
def mudancas_do_evento(evento):
    """Valores anteriores e novos gravados no histórico. Apropriação é registrada por código interno."""
    dados = evento.dados if isinstance(evento.dados, dict) else {}
    if evento.evento == "AJUSTE_VALOR":
        return [{
            "rotulo": "Valor a pagar", "anterior": moeda_br(dados.get("valor_financeiro_anterior")),
            "novo": moeda_br(dados.get("valor_novo")),
        }]
    alteracoes = dados.get("alteracoes")
    if not isinstance(alteracoes, dict):
        return []
    return [
        {"rotulo": ROTULOS_CAMPOS[campo], **(
            {"anterior": "anterior" if mudanca.get("anterior") else "", "novo": "atualizada"} if campo == "plano_financeiro"
            else {chave: _valor_do_historico(campo, mudanca.get(chave)) for chave in ("anterior", "novo")}
        )}
        for campo, mudanca in alteracoes.items() if campo in ROTULOS_CAMPOS and isinstance(mudanca, dict)
    ]


@register.simple_tag
def etapas_da_conta(titulo):
    """Posição da conta no fluxo. Contas avulsas não passam pela conferência."""
    if titulo.status == TituloPagar.Status.CANCELADO:
        return []
    etapas = [("Aprovação", TituloPagar.Status.AGUARDANDO_APROVACAO), ("Aprovada para pagamento", TituloPagar.Status.APROVADO),
              ("Paga", TituloPagar.Status.PAGO)]
    if titulo.exige_conferencia:
        etapas.insert(0, ("Conferência", "CONFERENCIA"))
    atual = "CONFERENCIA" if titulo.em_conferencia and titulo.exige_conferencia else titulo.status
    posicoes = [codigo for _, codigo in etapas]
    posicao = posicoes.index(atual) if atual in posicoes else -1
    concluido = titulo.status == TituloPagar.Status.PAGO
    return [
        {"rotulo": rotulo, "estado": "feita" if indice < posicao or (concluido and indice == posicao) else "atual" if indice == posicao else ""}
        for indice, (rotulo, _) in enumerate(etapas)
    ]
