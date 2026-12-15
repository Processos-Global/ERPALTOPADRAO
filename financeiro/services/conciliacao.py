"""Diagnóstico e conciliação dos pedidos anteriores à geração direta de contas.

O diagnóstico só lê. A conciliação ativa o fluxo direto de uma contratação
(``contas_geradas_em``) e deixa a sincronização gerar apenas o que falta. Nada é
apagado, e contratações ambíguas nunca são conciliadas em massa.
"""
from dataclasses import dataclass, field
from decimal import Decimal
from itertools import groupby

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import DecimalField, F, OuterRef, Prefetch, Q, Subquery, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from compras.models import PedidoCompra
from compras.services.pedidos import sincronizar_parcelas_previstas_condicao
from compras.services.valores import ZERO, quantizar_moeda
from financeiro.models import HistoricoTituloFinanceiro, LiberacaoFinanceiraPedido, TituloPagar
from financeiro.services.auditoria import registrar_evento
from financeiro.services.integracoes import adiar_sinais_financeiros_pedido, sincronizar_contas_pedido
from financeiro.services.obrigacoes import valores_das_parcelas

SITUACOES = {
    "SEM_CONTAS": "Pedido sem conta a pagar",
    "CONTA_INTEGRAL": "Contas cobrem o valor contratado",
    "CONTA_PARCIAL": "Contas cobrem parte do valor contratado",
    "COM_PAGAMENTO": "Já existe pagamento efetivado",
    "ANTECIPACAO": "Há antecipação registrada",
    "CANCELADO": "Pedido cancelado",
    "ENTREGA_SEM_CONTA": "Há entrega registrada e nenhuma conta",
    "VALOR_DIVERGENTE": "Contas excedem o valor contratado",
    "VALOR_INSUFICIENTE": "Contas diretas abaixo do valor contratado",
    "CONTA_CANCELADA": "Conta cancelada pelo Financeiro sem outra que cubra o valor",
    "DUPLICIDADE": "Possível duplicidade de contas",
    "PARCELAS_INCOMPATIVEIS": "Parcelas contratadas não somam o total",
    "PARCELAMENTO_DIFERENTE": "Contas não seguem o parcelamento contratado",
    "SEM_VINCULO": "Conta de Compras sem vínculo com pedido",
    "GF_DUPLICADO": "Grande Fornecedor com contas do cronograma e dos pedidos",
    "GF_EM_ANDAMENTO": "Contas do cronograma e dos pedidos já avançaram",
    "FRETE_DESCONTO": "Total diferente de subtotal − descontos + frete",
}
# Só o Financeiro pode dizer qual conta é devida: cancele a indevida e refaça o diagnóstico.
BLOQUEIAM = {"VALOR_DIVERGENTE", "DUPLICIDADE", "GF_EM_ANDAMENTO"}
# Podem ser conciliados, mas só depois de uma pessoa confirmar o que já foi pago.
EXIGEM_REVISAO = {
    "CONTA_PARCIAL", "ANTECIPACAO", "ENTREGA_SEM_CONTA", "PARCELAMENTO_DIFERENTE", "VALOR_INSUFICIENTE", "CONTA_CANCELADA",
    "PARCELAS_INCOMPATIVEIS", "GF_DUPLICADO", "FRETE_DESCONTO",
}
DIRETAS = {"COMPRA_PEDIDO", "COMPRA_PARCELA", "GF_PARCELA", "GF_RATEIO", "GF_SALDO", "GF_DIFERENCA"}


class Decisao:
    APTO = "APTO"
    REVISAR = "REVISAR"
    BLOQUEADO = "BLOQUEADO"
    SEM_ACAO = "SEM ACAO"


@dataclass
class Diagnostico:
    """Uma contratação: um pedido comum ou todos os pedidos de um Grande Fornecedor."""

    pedidos: list
    contas: list
    situacoes: list[str] = field(default_factory=list)
    detalhes: list[str] = field(default_factory=list)
    decisao: str = Decisao.SEM_ACAO
    contratado: Decimal = ZERO

    @property
    def referencia(self):
        processo = self.pedidos[0].processo
        return f"GF {processo.numero}" if processo.fluxo_grande_fornecedor else self.pedidos[0].numero

    @property
    def ativas(self):
        return [conta for conta in self.contas if conta.status != TituloPagar.Status.CANCELADO]

    @property
    def valor_contas(self):
        return sum((conta.valor_original for conta in self.ativas), ZERO)

    @property
    def valor_pago(self):
        return sum((conta.total_pago for conta in self.contas), ZERO)

    def marcar(self, codigo, detalhe=""):
        if codigo not in self.situacoes:
            self.situacoes.append(codigo)
        if detalhe:
            self.detalhes.append(detalhe)


def _referencia(conta):
    return (conta.referencia_externa or "").partition(":")[0]


def _repetidas(contas):
    """Mesmo documento, valor e parcela em contas diferentes da mesma contratação."""
    vistos, repetidas = {}, []
    for conta in contas:
        if not conta.documento_numero:
            continue
        chave = (conta.documento_numero.strip().casefold(), conta.valor_original, conta.parcela_ordem, conta.beneficiario_exibicao)
        if chave in vistos:
            repetidas.append((vistos[chave], conta))
        vistos.setdefault(chave, conta)
    return repetidas


def _segue_parcelamento(pedido, contas):
    """As contas diretas têm a mesma quantidade e os mesmos valores das parcelas contratadas."""
    diretas = {c.referencia_externa: c.valor_original for c in contas if _referencia(c) in {"COMPRA_PEDIDO", "COMPRA_PARCELA"}}
    parcelas = list(pedido.parcelas_previstas.all())
    if not parcelas:
        esperadas = {f"COMPRA_PEDIDO:{pedido.pk}": pedido.valor_total}
    else:
        valores = valores_das_parcelas(pedido.valor_total, parcelas)
        esperadas = {f"COMPRA_PARCELA:{p.pk}": valor for p, valor in zip(parcelas, valores) if valor > ZERO}
    return not diretas or diretas == esperadas


def _avancou(conta):
    return conta.esta_pago or conta.status in {TituloPagar.Status.AGUARDANDO_APROVACAO, TituloPagar.Status.APROVADO}


def _analisar(pedidos, contas, canceladas_pelo_financeiro=frozenset()):
    analise = Diagnostico(pedidos=pedidos, contas=contas)
    vigentes = [pedido for pedido in pedidos if pedido.status != PedidoCompra.Status.CANCELADO]
    analise.contratado = sum((pedido.valor_total for pedido in vigentes), ZERO)
    ativas = analise.ativas
    grande_fornecedor = pedidos[0].processo.fluxo_grande_fornecedor

    if analise.valor_pago:
        analise.marcar("COM_PAGAMENTO", f"Pago R$ {analise.valor_pago:.2f}.")
    if not vigentes:
        analise.marcar("CANCELADO")
        if ativas:
            analise.detalhes.append(f"{len(ativas)} conta(s) vigente(s) em pedido cancelado: confirme se são devidas.")
        return analise

    for pedido in vigentes:
        esperado = quantizar_moeda(pedido.subtotal - pedido.descontos + pedido.frete)
        if esperado != pedido.valor_total:
            analise.marcar("FRETE_DESCONTO", f"{pedido.numero}: calculado R$ {esperado:.2f}, gravado R$ {pedido.valor_total:.2f}.")
        parcelas = list(pedido.parcelas_previstas.all())
        soma = sum(valores_das_parcelas(pedido.valor_total, parcelas), ZERO)
        if parcelas and not grande_fornecedor and soma != pedido.valor_total:
            analise.marcar("PARCELAS_INCOMPATIVEIS", f"{pedido.numero}: parcelas somam R$ {soma:.2f}.")
        if any(
            liberacao.tipo == LiberacaoFinanceiraPedido.Tipo.ANTECIPACAO
            and liberacao.status != LiberacaoFinanceiraPedido.Status.CANCELADA
            for liberacao in pedido.liberacoes_financeiras.all()
        ):
            analise.marcar("ANTECIPACAO")

    do_cronograma = [conta for conta in ativas if conta.origem == TituloPagar.Origem.GRANDE_FORNECEDOR]
    dos_pedidos = [conta for conta in ativas if conta.origem != TituloPagar.Origem.GRANDE_FORNECEDOR]
    if grande_fornecedor and do_cronograma and dos_pedidos:
        analise.marcar("GF_DUPLICADO", "Conciliar mantém a fonte que já avançou e cancela a previsão repetida.")
        if any(map(_avancou, do_cronograma)) and any(_avancou(c) or _referencia(c) not in DIRETAS for c in dos_pedidos):
            analise.marcar("GF_EM_ANDAMENTO")
    prefixos = {_referencia(conta) for conta in ativas}
    if len({pedido.pk for pedido in vigentes}) == 1 and {"COMPRA_PEDIDO", "COMPRA_PARCELA"} <= prefixos:
        if analise.valor_contas > analise.contratado:
            analise.marcar("DUPLICIDADE", "Conta integral e parcelas vigentes ao mesmo tempo.")
    for primeira, segunda in _repetidas(ativas):
        analise.marcar("DUPLICIDADE", f"{primeira.numero} e {segunda.numero} têm o mesmo documento, valor e parcela.")

    if not ativas:
        analise.marcar("SEM_CONTAS")
        if any(pedido.recebimentos.all() for pedido in vigentes):
            analise.marcar("ENTREGA_SEM_CONTA", "Confirme se a entrega não foi paga fora do sistema.")
    elif analise.valor_contas == analise.contratado:
        analise.marcar("CONTA_INTEGRAL")
        if not grande_fornecedor and not _segue_parcelamento(vigentes[0], ativas):
            analise.marcar(
                "PARCELAMENTO_DIFERENTE",
                "Conciliar substituiria as contas em aberto pelas parcelas contratadas; contas pagas seriam mantidas.",
            )
    elif "GF_DUPLICADO" in analise.situacoes:
        pass  # a soma em dobro é o próprio sintoma
    elif analise.valor_contas > analise.contratado:
        analise.marcar("VALOR_DIVERGENTE", f"Contas excedem o contratado em R$ {analise.valor_contas - analise.contratado:.2f}.")
    elif prefixos & DIRETAS:
        # A conta direta deveria valer o total: a diferença não é um saldo de entregas.
        analise.marcar("VALOR_INSUFICIENTE", f"Faltam R$ {analise.contratado - analise.valor_contas:.2f} nas contas da contratação.")
    else:
        analise.marcar("CONTA_PARCIAL", f"Saldo sem conta: R$ {analise.contratado - analise.valor_contas:.2f}.")

    if analise.valor_contas < analise.contratado:
        canceladas = [c.numero for c in contas if c.pk in canceladas_pelo_financeiro and _referencia(c) in DIRETAS]
        if canceladas:
            analise.marcar("CONTA_CANCELADA", f"Conciliar reabre em conferência: {', '.join(canceladas)}.")

    if all(pedido.contas_geradas_em for pedido in vigentes):
        return analise  # já está no fluxo direto: só diagnóstico
    situacoes = set(analise.situacoes)
    if situacoes & BLOQUEIAM or not analise.contratado:
        analise.decisao = Decisao.BLOQUEADO
    elif situacoes & EXIGEM_REVISAO:
        analise.decisao = Decisao.REVISAR
    else:
        analise.decisao = Decisao.APTO
    return analise


def _pedidos_do_diagnostico(*, numeros=(), obra=None):
    pedidos = PedidoCompra.objects.select_related("processo", "obra", "fornecedor").prefetch_related(
        "parcelas_previstas", "liberacoes_financeiras", "recebimentos",
        Prefetch("titulos_financeiros", queryset=TituloPagar.objects.select_related("pagamento", "fornecedor").order_by("pk")),
    )
    if obra:
        pedidos = pedidos.filter(obra_id=obra)
    if numeros:
        # Um Grande Fornecedor só pode ser avaliado com todos os pedidos da contratação.
        pedidos = pedidos.filter(
            Q(numero__in=numeros) | Q(processo__fluxo_grande_fornecedor=True, processo__pedidos__numero__in=numeros)
        ).distinct()
    return pedidos


def _analisar_pedidos(pedidos):
    pedidos = list(pedidos)
    processos_gf = {f"GF {p.processo.numero}" for p in pedidos if p.processo.fluxo_grande_fornecedor}
    contas_gf = {}
    for conta in TituloPagar.objects.filter(
        origem=TituloPagar.Origem.GRANDE_FORNECEDOR, origem_detalhe__in=processos_gf,
    ).select_related("pagamento", "fornecedor").order_by("pk"):
        contas_gf.setdefault(conta.origem_detalhe, {})[conta.pk] = conta

    canceladas = set(HistoricoTituloFinanceiro.objects.filter(
        evento="CANCELADO", titulo__status=TituloPagar.Status.CANCELADO,
        titulo__origem__in=TituloPagar.ORIGENS_COM_CONFERENCIA,
    ).values_list("titulo_id", flat=True))

    def grupo(pedido):
        return (1, pedido.processo_id) if pedido.processo.fluxo_grande_fornecedor else (0, pedido.pk)

    for _, membros in groupby(sorted(pedidos, key=lambda pedido: (grupo(pedido), pedido.pk)), key=grupo):
        membros = list(membros)
        contas = {conta.pk: conta for pedido in membros for conta in pedido.titulos_financeiros.all()}
        contas |= contas_gf.get(f"GF {membros[0].processo.numero}", {})
        yield _analisar(membros, [contas[pk] for pk in sorted(contas)], canceladas)


def diagnosticar(*, numeros=(), obra=None):
    return list(_analisar_pedidos(_pedidos_do_diagnostico(numeros=numeros, obra=obra)))


def contratacoes_sem_cobertura():
    """Contratações antigas cujas contas não chegam ao valor contratado, com ou sem entregas futuras.

    É o aviso permanente da fila de conferência: só sai daqui o que for conciliado.
    """
    antigos = PedidoCompra.objects.filter(contas_geradas_em=None, valor_total__gt=0).exclude(status=PedidoCompra.Status.CANCELADO)
    cobertura = TituloPagar.objects.filter(pedido_id=OuterRef("pk")).exclude(
        status=TituloPagar.Status.CANCELADO,
    ).order_by().values("pedido_id").annotate(total=Sum("valor_original")).values("total")
    referencias = list(
        antigos.filter(processo__fluxo_grande_fornecedor=False)
        .annotate(coberto=Coalesce(Subquery(cobertura), ZERO, output_field=DecimalField(max_digits=18, decimal_places=2)))
        .filter(coberto__lt=F("valor_total")).order_by("numero").values_list("numero", flat=True)
    )
    processos = antigos.filter(processo__fluxo_grande_fornecedor=True).values("processo_id")
    referencias += [
        analise.referencia
        for analise in _analisar_pedidos(_pedidos_do_diagnostico().filter(processo_id__in=processos))
        if analise.valor_contas < analise.contratado
    ]
    return referencias


def contas_sem_vinculo(*, obra=None):
    """Contas identificadas como Compras que não apontam para nenhum pedido."""
    contas = TituloPagar.objects.filter(origem=TituloPagar.Origem.COMPRA, pedido__isnull=True).exclude(
        status=TituloPagar.Status.CANCELADO,
    ).select_related("obra", "fornecedor", "pagamento").order_by("pk")
    return contas.filter(obra_id=obra) if obra else contas


def _liberar_referencias_canceladas(analise):
    """Contas substituídas pelas rotinas anteriores podem voltar com a mesma referência.

    A cancelada de propósito pelo Financeiro só volta quando nada cobre o seu valor, e
    esse caso sempre exige revisão.
    """
    reabrir = "CONTA_CANCELADA" in analise.situacoes
    deliberadas = set(HistoricoTituloFinanceiro.objects.filter(
        evento="CANCELADO", titulo__in=[conta.pk for conta in analise.contas],
    ).values_list("titulo_id", flat=True))
    for conta in analise.contas:
        if conta.status != TituloPagar.Status.CANCELADO or _referencia(conta) not in DIRETAS:
            continue
        if reabrir or conta.pk not in deliberadas:
            conta.dados_origem = {**(conta.dados_origem or {}), "cancelada_pela_origem": True}
            conta.save(update_fields=["dados_origem", "atualizado_em"])


def _diferenca_sinalizada(analise):
    """Conta paga ou enviada não é reescrita: a diferença fica como pendência na própria conta."""
    return analise.valor_contas < analise.contratado and any(
        pendencia.get("codigo") in {"alteracao_travada", "estrutura_travada"}
        for conta in analise.ativas for pendencia in conta.pendencias_origem
    )


@transaction.atomic
def conciliar(diagnostico, *, usuario, revisado=False):
    """Ativa o fluxo direto de uma contratação e gera somente as contas que faltam."""
    ids = [pedido.pk for pedido in diagnostico.pedidos]
    list(PedidoCompra.objects.select_for_update().filter(pk__in=ids).order_by("pk").values_list("pk", flat=True))
    # A decisão é refeita com os registros bloqueados: o relatório pode estar velho.
    atual, = _analisar_pedidos(_pedidos_do_diagnostico().filter(pk__in=ids))
    if atual.decisao != Decisao.APTO and not (revisado and atual.decisao == Decisao.REVISAR):
        raise ValidationError(f"{atual.referencia}: {atual.decisao.lower()}. {' '.join(atual.detalhes)}".strip())
    antes = {conta.pk for conta in atual.contas}
    agora = timezone.now()
    PedidoCompra.objects.filter(pk__in=ids, contas_geradas_em__isnull=True).update(contas_geradas_em=agora)
    _liberar_referencias_canceladas(atual)
    if "PARCELAS_INCOMPATIVEIS" in atual.situacoes:
        with adiar_sinais_financeiros_pedido():
            for pedido in atual.pedidos:
                sincronizar_parcelas_previstas_condicao(pedido)  # parcelas personalizadas não são alteradas
    for pedido in atual.pedidos:
        sincronizar_contas_pedido(pedido, usuario=usuario, motivo="Conciliação dos pedidos anteriores ao fluxo direto.")

    depois = next(_analisar_pedidos(_pedidos_do_diagnostico().filter(pk__in=ids)))
    if depois.valor_contas != depois.contratado and not _diferenca_sinalizada(depois):
        raise ValidationError(
            f"{atual.referencia}: as contas somariam R$ {depois.valor_contas:.2f} para R$ {depois.contratado:.2f} contratados. "
            "Nada foi gravado."
        )
    criadas = [conta for conta in depois.contas if conta.pk not in antes]
    for conta in depois.ativas:
        registrar_evento(
            conta, "CONCILIACAO_COMPRAS",
            "Conta gerada na conciliação do pedido." if conta.pk not in antes else "Conta existente mantida na conciliação do pedido.",
            usuario, {"situacoes": atual.situacoes, "revisado": revisado},
        )
    return criadas
