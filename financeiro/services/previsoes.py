import calendar
from datetime import date, timedelta
from decimal import Decimal

from django.db import transaction

from compras.models import GrandeFornecedorProcesso, PedidoCompra
from financeiro.models import DespesaRecorrente, PrevisaoFinanceira, TituloPagar
from financeiro.services.auditoria import registrar_evento
from financeiro.services.conferencia import envio_externo_ativo
from financeiro.services.malotes import invalidar_itens_do_titulo
from financeiro.services.numeracao import gerar_numero
from financeiro.services.obrigacoes import (
    nome_fornecedor, sincronizar_contas_grande_fornecedor, sincronizar_contas_pedido,
)


STATUS_PROTEGIDOS = {
    TituloPagar.Status.AGUARDANDO_APROVACAO,
    TituloPagar.Status.APROVADO,
    TituloPagar.Status.PAGO,
}


def _valor_parcela_pedido(pedido, parcela):
    if parcela.valor is not None:
        return parcela.valor
    if parcela.percentual is not None:
        return (pedido.valor_total * parcela.percentual / Decimal("100")).quantize(Decimal("0.01"))
    return Decimal("0")


def _data_parcela_pedido(pedido, parcela):
    if parcela.data_prevista:
        return parcela.data_prevista
    if parcela.dias is not None:
        return pedido.data + timedelta(days=parcela.dias)
    if parcela.evento_gatilho == parcela.Gatilho.ENTREGA:
        return pedido.previsao_entrega_atual or pedido.previsao_entrega_original
    return None


def _status_integrado_atual(conta, *, cancelado=False, liberado=False):
    if conta and conta.status == TituloPagar.Status.PAGO:
        return conta.status
    if cancelado:
        return TituloPagar.Status.CANCELADO
    if conta and conta.status in STATUS_PROTEGIDOS:
        return conta.status
    if liberado:
        return TituloPagar.Status.AGUARDANDO_APROVACAO
    return TituloPagar.Status.PREVISTA


def _upsert_conta_integrada(*, referencia, defaults, cancelado=False, liberado=False):
    """Integrações cuja origem já aprova a obrigação, como medições de mão de obra.

    Compras e Grandes Fornecedores usam ``financeiro.services.obrigacoes``.
    """
    conta = TituloPagar.objects.select_for_update().filter(referencia_externa=referencia).first()
    criada = conta is None
    if criada:
        conta = TituloPagar(
            numero=gerar_numero("TITULO"),
            referencia_externa=referencia,
            status=TituloPagar.Status.PREVISTA,
        )

    # Uma obrigação já paga é documento financeiro histórico: a sincronização
    # nunca reescreve beneficiário, valor, vencimento ou conteúdo.
    if not criada and conta.status == TituloPagar.Status.PAGO:
        return conta
    if not criada and envio_externo_ativo(conta):
        registrar_evento(
            conta, "ORIGEM_ALTERADA_APOS_ENVIO",
            "A origem foi sincronizada após o envio ao Controle Global. A conta foi mantida; trate a diferença por lá.", None,
        )
        return conta

    criticos = {
        "valor_original", "vencimento", "fornecedor", "beneficiario_nome",
        "beneficiario_documento", "obra", "pedido", "plano_financeiro",
    }
    alteracoes_criticas = {}
    for campo, valor in defaults.items():
        if campo == "vencimento" and valor is None and not criada and conta.vencimento:
            continue
        anterior = getattr(conta, campo, None)
        if not criada and campo in criticos and anterior != valor:
            alteracoes_criticas[campo] = {"anterior": str(anterior or ""), "novo": str(valor or "")}
        setattr(conta, campo, valor)

    status_anterior = conta.status
    if cancelado:
        conta.status = TituloPagar.Status.CANCELADO
    elif alteracoes_criticas and status_anterior in {TituloPagar.Status.APROVADO, TituloPagar.Status.REJEITADO}:
        conta.ciclo_aprovacao += 1
        conta.status = TituloPagar.Status.AGUARDANDO_APROVACAO
    else:
        conta.status = _status_integrado_atual(conta, cancelado=cancelado, liberado=liberado)

    conta.save()
    if cancelado and status_anterior == TituloPagar.Status.APROVADO:
        invalidar_itens_do_titulo(conta, "A origem cancelou a conta depois da aprovação.")
    if criada:
        registrar_evento(conta, "CRIADO_INTEGRACAO", "Conta criada automaticamente pela origem integrada.", None)
    elif alteracoes_criticas:
        registrar_evento(
            conta,
            "SINCRONIZACAO_ORIGEM",
            "Dados financeiros foram atualizados pela origem integrada.",
            None,
            alteracoes_criticas,
        )
        if status_anterior == TituloPagar.Status.APROVADO:
            invalidar_itens_do_titulo(conta, "A origem alterou dados da conta depois da aprovação.")
            registrar_evento(
                conta,
                "APROVACAO_REABERTA",
                "A aprovação foi reaberta após alteração de valor, vencimento ou beneficiário na origem.",
                None,
            )
    return conta


# Alias para chamadas legadas.
sincronizar_previsoes_pedido = sincronizar_contas_pedido


@transaction.atomic
def sincronizar_conta_mao_obra(
    *,
    referencia,
    fornecedor,
    obra,
    valor,
    vencimento,
    descricao,
    documento_numero="",
    beneficiario_documento="",
    beneficiario_nome="",
    parcela_ordem=None,
    parcela_total=None,
    parcela_descricao="",
    liberada=True,
    cancelada=False,
):
    """Ponto único de integração do módulo de M.O.

    O módulo que aprova a medição/solicitação deve chamar esta função com uma
    referência estável (ex.: `MEDICAO:123`). Chamadas repetidas atualizam a
    mesma Conta a Pagar, sem duplicação.
    """
    if not referencia:
        raise ValueError("A integração de M.O. exige uma referência externa estável.")
    if not fornecedor:
        raise ValueError("Pagamento de M.O. exige fornecedor/prestador cadastrado.")
    if not obra:
        raise ValueError("Pagamento de M.O. exige obra.")
    beneficiario_nome = beneficiario_nome or nome_fornecedor(fornecedor)
    return _upsert_conta_integrada(
        referencia=f"MO:{referencia}",
        cancelado=cancelada,
        liberado=liberada,
        defaults={
            "origem": TituloPagar.Origem.MAO_OBRA,
            "origem_detalhe": str(referencia),
            "fornecedor": fornecedor,
            "beneficiario_nome": beneficiario_nome,
            "beneficiario_documento": beneficiario_documento,
            "obra": obra,
            "descricao": descricao,
            "documento_numero": documento_numero,
            "valor_original": valor,
            "vencimento": vencimento,
            "parcela_ordem": parcela_ordem,
            "parcela_total": parcela_total,
            "parcela_descricao": parcela_descricao,
            "gatilho_pagamento": "Medição / solicitação aprovada",
        },
    )


@transaction.atomic
def sincronizar_todas_integracoes():
    total_compras = 0
    total_gf = 0
    # Pedidos anteriores ao fluxo direto dependem de conciliação explícita.
    for pedido in PedidoCompra.objects.filter(
        contas_geradas_em__isnull=False, processo__fluxo_grande_fornecedor=False,
    ).exclude(status=PedidoCompra.Status.CANCELADO):
        total_compras += sincronizar_contas_pedido(pedido).count()
    for fluxo in GrandeFornecedorProcesso.objects.select_related("processo"):
        total_gf += sincronizar_contas_grande_fornecedor(fluxo).count()
    hoje = date.today()
    fim = hoje + timedelta(days=365)
    recorrentes = gerar_previsoes_recorrentes(hoje, fim)
    return {"compras": total_compras, "grandes_fornecedores": total_gf, "recorrentes": recorrentes}


def _data_segura(ano, mes, dia):
    ultimo = calendar.monthrange(ano, mes)[1]
    return date(ano, mes, min(max(dia, 1), ultimo))


@transaction.atomic
def gerar_previsoes_recorrentes(inicio, fim, usuario=None):
    """Mantido somente para despesas ainda não formalizadas como Conta a Pagar."""
    criadas = 0
    recorrentes = DespesaRecorrente.objects.filter(ativo=True, inicio__lte=fim).order_by("id")
    for despesa in recorrentes:
        cursor = date(inicio.year, inicio.month, 1)
        while cursor <= fim:
            vencimento = _data_segura(cursor.year, cursor.month, despesa.dia_vencimento)
            if vencimento >= despesa.inicio and (not despesa.fim or vencimento <= despesa.fim) and inicio <= vencimento <= fim:
                _, criada = PrevisaoFinanceira.objects.get_or_create(
                    despesa_recorrente=despesa,
                    competencia=date(cursor.year, cursor.month, 1),
                    defaults={
                        "origem": PrevisaoFinanceira.Origem.RECORRENTE,
                        "certeza": PrevisaoFinanceira.Certeza.PREVISTO,
                        "descricao": despesa.descricao,
                        "obra": despesa.obra,
                        "fornecedor": despesa.fornecedor,
                        "plano_financeiro": despesa.plano_financeiro,
                        "data_prevista": vencimento,
                        "valor_previsto": despesa.valor,
                        "ativa": True,
                        "criado_por": usuario,
                    },
                )
                criadas += int(criada)
            cursor = date(cursor.year + (cursor.month == 12), 1 if cursor.month == 12 else cursor.month + 1, 1)
    return criadas
