"""Validade dos itens já emitidos em malotes de pagamento."""

from django.utils import timezone

from financeiro.models import ItemRelatorioPagamento


def itens_vigentes():
    return ItemRelatorioPagamento.objects.filter(invalidado_em__isnull=True)


def invalidar_itens_do_titulo(titulo, motivo):
    """Retira a conta dos malotes vigentes sem reescrever o que foi emitido.

    O item continua no malote com os valores originais e o motivo da invalidação.
    Chamar com o título já bloqueado.
    """
    itens = list(itens_vigentes().filter(titulo=titulo).select_related("relatorio"))
    if itens:
        ItemRelatorioPagamento.objects.filter(pk__in=[item.pk for item in itens]).update(
            invalidado_em=timezone.now(), motivo_invalidacao=motivo[:300],
        )
    return [item.relatorio.numero for item in itens]
