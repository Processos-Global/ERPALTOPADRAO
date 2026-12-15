"""Geração das contas a pagar a partir da contratação em Compras.

A emissão do pedido (ou a contratação do Grande Fornecedor) é o único fato que
cria obrigações. Recebimentos, notas fiscais, gatilhos e liberações não criam,
não aprovam nem bloqueiam contas.

Cada título guarda a última versão comercial sincronizada em
``dados_origem["base"]``. Comparar a nova versão com essa base, e não com o
título, permite distinguir uma mudança real em Compras de um simples save e
preservar o que o Financeiro já ajustou.
"""
from dataclasses import dataclass, field
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from compras.models import (
    GrandeFornecedorItem, GrandeFornecedorProcesso, ParcelaGrandeFornecedor, PedidoCompra, RecebimentoPedido,
)
from compras.services.condicoes import interpretar_condicao
from compras.services.valores import CENTAVO, ZERO, formatar_moeda, quantizar_moeda
from financeiro.models import PrevisaoFinanceira, TituloPagar
from financeiro.services.auditoria import registrar_evento
from financeiro.services.conferencia import (
    SEM_BENEFICIARIO, envio_externo_ativo, possui_documentos, reabrir_conferencia_se_concluida, vincular_documentos,
)
from financeiro.services.malotes import invalidar_itens_do_titulo
from financeiro.services.numeracao import gerar_numero


ROTULOS = {
    "valor_original": "valor contratado", "vencimento": "vencimento previsto", "plano_financeiro": "apropriação",
    "fornecedor": "fornecedor", "obra": "obra", "beneficiario_nome": "beneficiário",
    "beneficiario_documento": "documento do beneficiário", "condicao": "condição de pagamento",
    "itens": "itens contratados",
}
CAMPOS_FINANCEIROS = (
    "valor_original", "vencimento", "plano_financeiro", "fornecedor", "obra",
    "beneficiario_nome", "beneficiario_documento",
)
CAMPOS_BANCARIOS = (
    "beneficiario_banco", "beneficiario_agencia", "beneficiario_conta_corrente",
    "beneficiario_operacao", "beneficiario_pix", "beneficiario_titular",
)
SEM_EMAIL = "O solicitante do pedido não possui e-mail cadastrado, exigido pelo Controle Global."


def filtro_contas_diretas():
    """Contas cuja referência é o próprio pedido ou uma de suas parcelas."""
    return Q(referencia_externa__startswith="COMPRA_PEDIDO:") | Q(referencia_externa__startswith="COMPRA_PARCELA:")


def exigir_fonte_unica(titulo):
    """Contratações antigas de Grandes Fornecedores podem ter contas do cronograma e dos pedidos para a mesma dívida."""
    if titulo.origem == TituloPagar.Origem.GRANDE_FORNECEDOR:
        pedidos = PedidoCompra.objects.filter(processo__numero=(titulo.origem_detalhe or "").removeprefix("GF "))
    elif titulo.origem == TituloPagar.Origem.COMPRA and titulo.pedido_id and titulo.pedido.processo.fluxo_grande_fornecedor:
        pedidos = PedidoCompra.objects.filter(processo_id=titulo.pedido.processo_id)
    else:
        return
    antigos = list(pedidos.exclude(status=PedidoCompra.Status.CANCELADO).filter(contas_geradas_em=None).select_related("processo"))
    if not antigos:
        return
    vigentes = TituloPagar.objects.exclude(status=TituloPagar.Status.CANCELADO)
    if (
        vigentes.filter(pedido__in=pedidos, origem=TituloPagar.Origem.COMPRA).exists()
        and vigentes.filter(
            origem=TituloPagar.Origem.GRANDE_FORNECEDOR, origem_detalhe=f"GF {antigos[0].processo.numero}",
        ).exists()
    ):
        raise ValidationError(
            f"O Grande Fornecedor {antigos[0].processo.numero} tem contas do cronograma e dos pedidos para a mesma contratação. "
            "Ele precisa ser conciliado antes do envio, para evitar pagamento em dobro."
        )


@dataclass
class Obrigacao:
    """Uma parcela contratada, com uma referência estável na origem."""

    referencia: str
    campos: dict
    identidade: dict
    itens: str = ""
    dias: int | None = None
    avisos: list[str] = field(default_factory=list)
    meio_pagamento: str = ""

    def base(self):
        return {
            **{campo: _serializar(self.campos.get(campo)) for campo in CAMPOS_FINANCEIROS},
            "condicao": self.identidade.get("condicao_pagamento", ""),
            "itens": self.itens, "dias": self.dias, "avisos": self.avisos,
        }


def nome_fornecedor(fornecedor):
    return (getattr(fornecedor, "nome_exibicao", None) or str(fornecedor)) if fornecedor else ""


def _serializar(valor):
    if valor in (None, ""):
        return None
    if hasattr(valor, "pk"):
        return valor.pk
    if isinstance(valor, Decimal):
        return format(valor, ".2f")
    return valor.isoformat() if hasattr(valor, "isoformat") else valor


def dados_bancarios(fornecedor):
    if not fornecedor:
        return dict.fromkeys(CAMPOS_BANCARIOS, "")
    return {
        "beneficiario_banco": fornecedor.banco or "", "beneficiario_agencia": fornecedor.agencia or "",
        "beneficiario_conta_corrente": fornecedor.conta_corrente or "",
        "beneficiario_operacao": fornecedor.operacao_bancaria or "", "beneficiario_pix": fornecedor.pix or "",
        "beneficiario_titular": fornecedor.titular_conta or "",
    }


# ------------------------------------------------------------- pendências

def _sinalizar(titulo, codigo, texto, *, evento="PENDENCIA_ORIGEM", usuario=None):
    pendencias = [p for p in titulo.pendencias_origem if p.get("codigo") != codigo]
    pendencias.append({"codigo": codigo, "texto": texto, "em": timezone.now().isoformat()})
    titulo.dados_origem = {**(titulo.dados_origem or {}), "pendencias": pendencias}
    titulo.save(update_fields=["dados_origem", "atualizado_em"])
    registrar_evento(titulo, evento, texto[:500], usuario, {"codigo": codigo})


def _sinalizar_uma_vez(titulo, chave, assinatura, texto, usuario=None):
    """Evita repetir o mesmo alerta a cada save do pedido, mesmo depois de tratado."""
    dados = titulo.dados_origem or {}
    if dados.get(chave) == assinatura:
        return
    titulo.dados_origem = {**dados, chave: assinatura}
    _sinalizar(titulo, chave, texto, usuario=usuario)


def _cancelar_pela_origem(titulo, *, motivo, usuario=None):
    titulo.status = TituloPagar.Status.CANCELADO
    titulo.cancelado_em = timezone.now()
    titulo.dados_origem = {**(titulo.dados_origem or {}), "cancelada_pela_origem": True, "pendencias": []}
    titulo.save(update_fields=["status", "cancelado_em", "dados_origem", "atualizado_em"])
    malotes = invalidar_itens_do_titulo(titulo, motivo)
    registrar_evento(titulo, "CANCELADO_ORIGEM", motivo[:500], usuario, {"malotes_invalidados": malotes})


def _travado(titulo):
    """Conta que não pode ser reescrita: paga ou já em poder do Controle Global."""
    return titulo.esta_pago or envio_externo_ativo(titulo)


# ------------------------------------------------------------- aplicação

def _criar(obrigacao, *, solicitante, usuario):
    agora = timezone.now().isoformat()
    titulo = TituloPagar.objects.create(
        numero=gerar_numero("TITULO"), referencia_externa=obrigacao.referencia, status=TituloPagar.Status.PREVISTA,
        valor_contratado=obrigacao.campos["valor_original"], criado_por=solicitante,
        meio_pagamento=obrigacao.meio_pagamento,
        dados_origem={"base": obrigacao.base(), "pendencias": [
            {"codigo": f"aviso{indice}", "texto": aviso, "em": agora} for indice, aviso in enumerate(obrigacao.avisos)
        ]},
        **obrigacao.identidade, **obrigacao.campos, **dados_bancarios(obrigacao.campos.get("fornecedor")),
    )
    registrar_evento(
        titulo, "CRIADO_INTEGRACAO", "Conta gerada automaticamente pela contratação em Compras.", usuario,
        {"referencia": obrigacao.referencia, "valor_contratado": _serializar(titulo.valor_original)},
    )
    return titulo


def _base_do_titulo(titulo):
    """Títulos anteriores ao fluxo direto não têm base: os valores vigentes a substituem."""
    base = {campo: _serializar(getattr(titulo, campo)) for campo in CAMPOS_FINANCEIROS}
    return {**base, "condicao": titulo.condicao_pagamento, "itens": None, "dias": None, "avisos": []}


def _descrever(campo, anterior, novo):
    if campo == "valor_original":
        return f"valor contratado de {formatar_moeda(anterior)} para {formatar_moeda(novo)}"
    return ROTULOS[campo]


def _reativar(titulo, usuario):
    titulo.status, titulo.cancelado_em = TituloPagar.Status.PREVISTA, None
    titulo.conferencia = TituloPagar.Conferencia.NAO_CONFERIDO
    titulo.conferido_em = titulo.conferido_por = None
    titulo.dados_origem = {**titulo.dados_origem, "cancelada_pela_origem": False}
    titulo.save()
    registrar_evento(titulo, "REATIVADO_ORIGEM", "A parcela voltou a fazer parte da contratação.", usuario)


def _aplicar(obrigacao, *, solicitante, usuario):
    """Cria ou atualiza um único título. Repetir com os mesmos dados não grava nada."""
    titulo = TituloPagar.objects.select_for_update().filter(referencia_externa=obrigacao.referencia).first()
    if titulo is None:
        return _criar(obrigacao, solicitante=solicitante, usuario=usuario), True
    if titulo.status == TituloPagar.Status.CANCELADO:
        if not (titulo.dados_origem or {}).get("cancelada_pela_origem"):
            return titulo, False  # cancelamento deliberado do Financeiro
        _reativar(titulo, usuario)

    dados = titulo.dados_origem or {}
    possui_base = bool(dados.get("base"))
    anterior = dados.get("base") or _base_do_titulo(titulo)
    nova = obrigacao.base()
    mudou = {campo for campo in nova if anterior.get(campo) != nova[campo]}
    if not possui_base:
        # Adoção de conta anterior ao fluxo direto: só o valor contratado prevalece sobre
        # o que o Financeiro já tratou. Em conferência, completa-se o que estava vazio.
        adotados = {"valor_original"}
        if titulo.em_conferencia:
            adotados |= {"avisos"} | {campo for campo in CAMPOS_FINANCEIROS if anterior.get(campo) is None}
        mudou &= adotados
    if nova["vencimento"] is None:
        mudou.discard("vencimento")  # a ausência de data comercial não apaga a informada
    relevantes = [campo for campo in ROTULOS if campo in mudou]
    alteracoes = "; ".join(_descrever(campo, anterior.get(campo), nova[campo]) for campo in relevantes)

    if _travado(titulo):
        if relevantes:
            destino = "está paga" if titulo.esta_pago else "já foi enviada ao Controle Global"
            titulo.dados_origem = {**dados, "base": nova}
            _sinalizar(
                titulo, "alteracao_travada",
                f"Compras alterou {alteracoes}, mas esta conta {destino} e não foi modificada. "
                "A diferença precisa de tratamento financeiro específico.",
                usuario=usuario,
            )
        return titulo, False

    identidade_mudou = any(getattr(titulo, campo) != valor for campo, valor in obrigacao.identidade.items())
    if possui_base and not mudou and not identidade_mudou:
        return titulo, False

    conflitos = _atualizar_campos(titulo, obrigacao, anterior, mudou)
    titulo.valor_contratado = obrigacao.campos["valor_original"]
    titulo.dados_origem = {**dados, "base": nova}
    titulo.save()

    if relevantes:
        texto = f"Compras alterou {alteracoes}." if possui_base else f"A conciliação ajustou {alteracoes}."
        if conflitos:
            texto += f" O ajuste financeiro foi preservado em: {', '.join(conflitos)}."
        _sinalizar(titulo, "alteracao_comercial", texto, evento="SINCRONIZACAO_ORIGEM", usuario=usuario)
        reabrir_conferencia_se_concluida(
            titulo, usuario=usuario, motivo=f"{texto} A conta voltou para a conferência.",
            dados={"anterior": {c: anterior.get(c) for c in relevantes}, "novo": {c: nova[c] for c in relevantes}},
        )
    if "avisos" in mudou:
        for indice, aviso in enumerate(obrigacao.avisos):
            _sinalizar(titulo, f"aviso{indice}", aviso, usuario=usuario)
    return titulo, False


def _atualizar_campos(titulo, obrigacao, anterior, mudou):
    """Aplica a nova versão comercial e devolve os campos em que o ajuste financeiro prevaleceu."""
    for campo, valor in obrigacao.identidade.items():
        setattr(titulo, campo, valor)
    trocou_fornecedor = "fornecedor" in mudou
    conflitos = []
    for campo in CAMPOS_FINANCEIROS:
        if campo not in mudou and not (trocou_fornecedor and campo.startswith("beneficiario_")):
            continue
        ajustado = _serializar(getattr(titulo, campo)) != anterior.get(campo)
        # Dados do beneficiário anterior nunca servem para um novo fornecedor.
        if ajustado and not trocou_fornecedor:
            conflitos.append(ROTULOS[campo])
            continue
        setattr(titulo, campo, obrigacao.campos.get(campo))
    if trocou_fornecedor:
        for campo, valor in dados_bancarios(obrigacao.campos.get("fornecedor")).items():
            setattr(titulo, campo, valor)
    return conflitos


def _aplicar_conjunto(existentes, obrigacoes, *, solicitante, usuario, motivo_substituicao):
    """Faz os títulos corresponderem às obrigações contratadas, sem perder nem duplicar valores."""
    referencias = {obrigacao.referencia for obrigacao in obrigacoes}
    ativos = [titulo for titulo in existentes if titulo.status != TituloPagar.Status.CANCELADO]
    obsoletos = [titulo for titulo in ativos if titulo.referencia_externa not in referencias]
    if any(_travado(titulo) for titulo in obsoletos):
        # Reestruturar agora duplicaria parte de uma dívida já paga ou enviada.
        assinatura = "|".join(sorted(f"{o.referencia}={_serializar(o.campos['valor_original'])}" for o in obrigacoes))
        for titulo in ativos:
            _sinalizar_uma_vez(
                titulo, "estrutura_travada", assinatura,
                "O parcelamento mudou em Compras, mas o pedido já possui conta paga ou enviada ao Controle Global. "
                "As contas foram mantidas e precisam de tratamento financeiro específico.", usuario,
            )
        return

    criados = []
    for obrigacao in obrigacoes:
        titulo, criado = _aplicar(obrigacao, solicitante=solicitante, usuario=usuario)
        if criado:
            criados.append(titulo)
    for obsoleto in obsoletos:
        anexos = list(obsoleto.anexos.all())
        for criado in criados:
            if vincular_documentos(anexos, criado, usuario=usuario):
                registrar_evento(
                    criado, "DOCUMENTO_COMPARTILHADO", f"Documentação herdada da conta {obsoleto.numero}.", usuario,
                    {"titulo_origem_id": obsoleto.pk},
                )
        _cancelar_pela_origem(obsoleto, motivo=motivo_substituicao, usuario=usuario)


# ------------------------------------------------------------- pedido

def _quantidade(valor):
    """1500.0000 → 1.500; 8.4000 → 8,4."""
    texto = f"{valor:,.4f}".rstrip("0").rstrip(".")
    return texto.translate(str.maketrans(",.", ".,"))


def especificacao_pedido(pedido, itens):
    linhas = []
    for item in itens:
        linha = f"{item.descricao} · {_quantidade(item.quantidade)} {item.unidade}"
        if item.especificacao:
            linha += f" · Especificação: {item.especificacao.strip()}"
        linhas.append(linha)
    linhas += [
        f"Subtotal dos itens: {formatar_moeda(pedido.subtotal)}", f"Descontos: {formatar_moeda(pedido.descontos)}",
        f"Frete incluso no total: {formatar_moeda(pedido.frete)}", f"Total do pedido (com frete): {formatar_moeda(pedido.valor_total)}",
    ]
    if pedido.observacoes:
        linhas.append(f"Observações do pedido: {pedido.observacoes.strip()}")
    return "\n".join(linhas)


def valores_das_parcelas(total, parcelas):
    """Valores contratados por parcela. O resíduo de arredondamento dos percentuais fica na última."""
    valores = [
        parcela.valor if parcela.valor is not None
        else quantizar_moeda(total * parcela.percentual / 100) if parcela.percentual is not None
        else ZERO
        for parcela in parcelas
    ]
    percentuais = [indice for indice, p in enumerate(parcelas) if p.valor is None and p.percentual is not None]
    residuo = total - sum(valores, ZERO)
    if percentuais and abs(residuo) <= CENTAVO * len(percentuais):
        valores[percentuais[-1]] += residuo
    return valores


def solicitante_do_pedido(pedido, usuario=None):
    """Quem emitiu o pedido responde pela conta, inclusive no Controle Global."""
    candidatos = [c for c in (pedido.responsavel, pedido.processo.comprador, usuario) if c]
    return next((c for c in candidatos if c.email), candidatos[0] if candidatos else None)


def _avisos_do_pedido(pedido, solicitante):
    avisos = [] if solicitante and solicitante.email else [SEM_EMAIL]
    if quantizar_moeda(pedido.subtotal - pedido.descontos + pedido.frete) != pedido.valor_total:
        avisos.append("O total do pedido não corresponde a subtotal − descontos + frete. Confira os valores em Compras.")
    return avisos


def _obrigacoes_do_pedido(pedido, solicitante):
    total = pedido.valor_total or ZERO
    if total <= ZERO:
        return []
    fornecedor = pedido.fornecedor
    itens = list(pedido.itens.order_by("pk"))
    assinatura = "; ".join(
        f"{i.necessidade_id}:{i.quantidade:.4f}x{i.valor_unitario:.4f}-{i.desconto:.2f}" for i in itens
    )
    especificacao = especificacao_pedido(pedido, itens)
    avisos = _avisos_do_pedido(pedido, solicitante)

    def obrigacao(referencia, valor, descricao, *, ordem=1, quantidade=1, gatilho="", vencimento=None, dias=None, extras=()):
        return Obrigacao(
            referencia=referencia,
            campos={
                "valor_original": valor, "vencimento": vencimento, "fornecedor": fornecedor, "obra": pedido.obra,
                "plano_financeiro": pedido.processo.apropriacao, "beneficiario_nome": nome_fornecedor(fornecedor),
                "beneficiario_documento": fornecedor.documento or "",
            },
            identidade={
                "origem": TituloPagar.Origem.COMPRA, "origem_detalhe": f"Pedido {pedido.numero}", "pedido": pedido,
                "descricao": f"{pedido.numero} · {descricao}"[:300], "especificacao_pagamento": especificacao,
                "parcela_ordem": ordem, "parcela_total": quantidade, "parcela_descricao": descricao[:255],
                "gatilho_pagamento": gatilho[:120], "condicao_pagamento": pedido.condicao_pagamento or "",
            },
            itens=assinatura, dias=dias, avisos=[*avisos, *extras],
        )

    # Pedidos conciliados podem conservar títulos de entregas anteriores; só o saldo é gerado.
    coberto = TituloPagar.objects.filter(pedido=pedido, origem=TituloPagar.Origem.COMPRA).exclude(
        status=TituloPagar.Status.CANCELADO,
    ).exclude(Q(referencia_externa__isnull=False) & filtro_contas_diretas()).aggregate(
        total=Sum("valor_original"),
    )["total"] or ZERO
    unico = f"COMPRA_PEDIDO:{pedido.pk}"
    if coberto:
        return [obrigacao(unico, total - coberto, "Saldo contratado")] if total > coberto else []

    parcelas = list(pedido.parcelas_previstas.order_by("ordem", "pk"))
    if not parcelas:
        interpretada = interpretar_condicao(pedido.condicao_pagamento)
        extras = () if interpretada.segura else (interpretada.motivo,)
        dias = interpretada.parcelas[0].dias if interpretada.quantidade == 1 else None
        return [obrigacao(unico, total, "Pagamento único", dias=dias, extras=extras)]

    valores = valores_das_parcelas(total, parcelas)
    diferenca = total - sum(valores, ZERO)
    extras = (
        f"As parcelas contratadas somam {formatar_moeda(total - diferenca)} e o pedido totaliza {formatar_moeda(total)}.",
    ) if diferenca else ()
    validas = [(parcela, valor) for parcela, valor in zip(parcelas, valores) if valor > ZERO]
    quantidade = len(validas) + int(diferenca > ZERO)
    resultado = [
        obrigacao(
            f"COMPRA_PARCELA:{parcela.pk}", valor, parcela.descricao or f"Parcela {ordem}",
            ordem=ordem, quantidade=quantidade, vencimento=parcela.data_prevista, dias=parcela.dias, extras=extras,
            gatilho=f"{parcela.dias} dia(s)" if parcela.dias is not None else parcela.get_evento_gatilho_display(),
        )
        for ordem, (parcela, valor) in enumerate(validas, start=1)
    ]
    if diferenca > ZERO:
        resultado.append(obrigacao(
            unico, diferenca, "Saldo contratado sem parcela", ordem=quantidade, quantidade=quantidade, extras=extras,
        ))
    return resultado


def _contas_do_pedido(pedido):
    return list(TituloPagar.objects.select_for_update().filter(
        filtro_contas_diretas(), pedido=pedido, origem=TituloPagar.Origem.COMPRA,
    ).order_by("parcela_ordem", "pk"))


def valor_recebido(pedidos):
    """Obrigação já reconhecida: itens entregues e frete documentado, até o total contratado."""
    total = ZERO
    for pedido in pedidos:
        recebido = ZERO
        for quantidade, valor, contratada, valor_contratado in RecebimentoPedido.objects.filter(
            pedido=pedido, itens__isnull=False,
        ).values_list(
            "itens__quantidade", "itens__valor_recebido",
            "itens__item_pedido__quantidade", "itens__item_pedido__valor_total",
        ):
            if valor is not None:
                recebido += valor
            elif contratada:
                recebido += quantizar_moeda(valor_contratado * quantidade / contratada)
        if recebido:
            recebido += pedido.recebimentos.aggregate(total=Sum("valor_frete_nota"))["total"] or ZERO
        total += min(recebido, pedido.valor_total)
    return total


def _tratar_cancelamento(titulos, *, reconhecido, rotulo, usuario):
    """Cancela o compromisso futuro e mantém o que já pode ser uma dívida legítima."""
    ativos = [titulo for titulo in titulos if titulo.status != TituloPagar.Status.CANCELADO]
    pago = sum((titulo.total_pago or titulo.valor_liquido for titulo in ativos if titulo.esta_pago), ZERO)
    restante = max(reconhecido - pago, ZERO)
    assinatura = format(reconhecido, ".2f")
    for titulo in ativos:
        if titulo.esta_pago:
            if pago > reconhecido:
                _sinalizar_uma_vez(
                    titulo, "cancelamento", assinatura,
                    f"{rotulo} cancelado com pagamento acima do valor recebido ({formatar_moeda(reconhecido)}). "
                    "Trate o crédito com o fornecedor.", usuario,
                )
            continue
        enviado = envio_externo_ativo(titulo)
        if enviado:
            texto = f"{rotulo} cancelado, mas a conta já foi enviada ao Controle Global. Trate o cancelamento por lá."
        elif restante > ZERO:
            texto = f"{rotulo} cancelado com {formatar_moeda(reconhecido)} já recebidos. Confirme o valor devido ou cancele a conta."
        elif titulo.status != TituloPagar.Status.PREVISTA or titulo.conferido_em or possui_documentos(titulo):
            texto = f"{rotulo} cancelado. A conta já tinha documentação ou análise financeira: confirme se é devida ou cancele."
        else:
            _cancelar_pela_origem(titulo, motivo=f"{rotulo} cancelado antes do recebimento.", usuario=usuario)
            continue
        restante = max(restante - titulo.valor_liquido, ZERO)
        if (titulo.dados_origem or {}).get("cancelamento") == assinatura:
            continue
        _sinalizar_uma_vez(titulo, "cancelamento", assinatura, texto, usuario)
        if not enviado:
            reabrir_conferencia_se_concluida(titulo, usuario=usuario, motivo=texto)


@transaction.atomic
def sincronizar_contas_pedido(pedido, *, usuario=None, motivo=""):
    """Mantém as contas do pedido iguais ao que foi contratado. Idempotente.

    Pedidos sem ``contas_geradas_em`` são anteriores ao fluxo direto: nada é
    gerado para eles até a conciliação explícita.
    """
    pedido = PedidoCompra.objects.select_for_update().get(pk=pedido.pk)
    ativas = TituloPagar.objects.filter(pedido=pedido).exclude(status=TituloPagar.Status.CANCELADO)
    if not pedido.contas_geradas_em:
        if pedido.status == PedidoCompra.Status.CANCELADO and not pedido.processo.fluxo_grande_fornecedor:
            # Nada é criado, mas a previsão de um pedido cancelado não pode seguir para pagamento.
            _tratar_cancelamento(
                _contas_do_pedido(pedido), reconhecido=valor_recebido([pedido]), rotulo=f"Pedido {pedido.numero}", usuario=usuario,
            )
        return ativas
    if pedido.processo.fluxo_grande_fornecedor:
        fluxo = GrandeFornecedorProcesso.objects.filter(processo_id=pedido.processo_id).first()
        if fluxo:
            sincronizar_contas_grande_fornecedor(fluxo, usuario=usuario)
            return ativas
    _sincronizar_pelo_pedido(pedido, usuario=usuario, motivo=motivo)
    return ativas


def _sincronizar_pelo_pedido(pedido, *, usuario=None, motivo=""):
    contas = _contas_do_pedido(pedido)
    if pedido.status == PedidoCompra.Status.CANCELADO:
        _tratar_cancelamento(contas, reconhecido=valor_recebido([pedido]), rotulo=f"Pedido {pedido.numero}", usuario=usuario)
    else:
        solicitante = solicitante_do_pedido(pedido, usuario)
        _aplicar_conjunto(
            contas, _obrigacoes_do_pedido(pedido, solicitante), solicitante=solicitante, usuario=usuario,
            motivo_substituicao=motivo or "Parcela substituída após alteração do parcelamento em Compras.",
        )
    _encerrar_previsoes_antigas([pedido])


def _encerrar_previsoes_antigas(pedidos):
    """Previsões antigas de Compras são substituídas pelas próprias contas."""
    PrevisaoFinanceira.objects.filter(
        pedido__in=pedidos, origem=PrevisaoFinanceira.Origem.COMPRA, ativa=True,
    ).update(ativa=False)


# ------------------------------------------------------------- grandes fornecedores

def _especificacao_gf(fluxo, parcela):
    linhas = [f"Grande Fornecedor {fluxo.processo.numero}"]
    if parcela:
        linhas.append(f"Parcela: {parcela.descricao}")
    for item in fluxo.itens.exclude(status=GrandeFornecedorItem.Status.CANCELADO).order_by("ordem", "id"):
        linha = f"{item.item} · {_quantidade(item.quantidade)} {item.unidade}"
        if item.especificacao:
            linha += f" · Especificação: {item.especificacao.strip()}"
        if item.pavimento or item.local:
            linha += f" · Local: {' / '.join(x for x in [item.pavimento, item.local] if x)}"
        linhas.append(linha)
    return "\n".join(linhas)


def _meio_pagamento(texto):
    normalizado = (texto or "").strip().upper().replace("Ê", "E").replace("Ó", "O")
    return {
        "PIX": "PIX", "BOLETO": "BOLETO", "TRANSFERENCIA": "TRANSFERENCIA", "TED": "TRANSFERENCIA", "DEPOSITO": "DEPOSITO",
    }.get(normalizado, "")


def _obrigacoes_do_cronograma(fluxo, parcelas, pedidos, contratado, solicitante):
    processo = fluxo.processo
    por_fornecedor = {pedido.fornecedor_id: pedido for pedido in pedidos}
    unico = pedidos[0] if len(por_fornecedor) == 1 else None
    principal = fluxo.fornecedor_escolhido or (unico.fornecedor if unico else None)
    valores = valores_das_parcelas(contratado, parcelas)
    diferenca = contratado - sum(valores, ZERO)
    avisos = [] if solicitante and solicitante.email else [SEM_EMAIL]
    if diferenca:
        avisos.append(f"O cronograma soma {formatar_moeda(contratado - diferenca)} e a contratação totaliza {formatar_moeda(contratado)}.")
    sem_beneficiario = () if principal else ("Há mais de um fornecedor contratado. Defina o beneficiário desta parcela.",)
    condicao = fluxo.condicao_pagamento_resumo or ""
    total_parcelas = len(parcelas) + int(diferenca > ZERO)

    def obrigacao(referencia, valor, descricao, ordem, *, parcela=None, fornecedor=None, nome="", documento="",
                  vencimento=None, pedido=None, extras=(), forma="", prefixo=""):
        return Obrigacao(
            referencia=referencia,
            campos={
                "valor_original": valor, "vencimento": vencimento, "fornecedor": fornecedor, "obra": processo.obra,
                "plano_financeiro": processo.apropriacao,
                "beneficiario_nome": nome or nome_fornecedor(fornecedor) or SEM_BENEFICIARIO,
                "beneficiario_documento": documento or getattr(fornecedor, "documento", "") or "",
            },
            identidade={
                "origem": TituloPagar.Origem.GRANDE_FORNECEDOR, "origem_detalhe": f"GF {processo.numero}", "pedido": pedido,
                "descricao": f"{processo.numero} · {prefixo}{descricao}"[:300],
                "especificacao_pagamento": _especificacao_gf(fluxo, parcela),
                "parcela_ordem": ordem, "parcela_total": total_parcelas, "parcela_descricao": descricao[:255],
                "gatilho_pagamento": parcela.get_gatilho_display() if parcela else "",
                "condicao_pagamento": " · ".join(parte for parte in (condicao, forma) if parte)[:255],
            },
            avisos=[*avisos, *extras], meio_pagamento=_meio_pagamento(forma),
        )

    resultado = []
    for ordem, (parcela, valor) in enumerate(zip(parcelas, valores), start=1):
        rateios = list(parcela.rateios.all())
        distribuido = sum((rateio.valor for rateio in rateios), ZERO)
        if distribuido > valor:
            raise ValueError(
                f"A parcela GF '{parcela.descricao}' distribui {formatar_moeda(distribuido)} para um valor de {formatar_moeda(valor)}. "
                "Revise os beneficiários."
            )
        for rateio in rateios:
            resultado.append(obrigacao(
                f"GF_RATEIO:{rateio.pk}", rateio.valor, parcela.descricao, ordem, parcela=parcela,
                fornecedor=rateio.fornecedor, nome=rateio.beneficiario_nome, documento=rateio.documento,
                vencimento=rateio.data_vencimento or parcela.data_prevista, forma=rateio.forma_pagamento,
                pedido=por_fornecedor.get(rateio.fornecedor_id) or unico,
            ))
        saldo = valor - distribuido
        if saldo <= ZERO:
            continue
        if rateios:
            resultado.append(obrigacao(
                f"GF_SALDO:{parcela.pk}", saldo, parcela.descricao, ordem, parcela=parcela,
                vencimento=parcela.data_prevista, pedido=unico, prefixo="saldo a distribuir · ",
                extras=("Defina o beneficiário do saldo desta parcela.",),
            ))
        else:
            resultado.append(obrigacao(
                f"GF_PARCELA:{parcela.pk}", saldo, parcela.descricao, ordem, parcela=parcela, fornecedor=principal,
                vencimento=parcela.data_prevista, pedido=unico, extras=sem_beneficiario,
            ))
    if diferenca > ZERO:
        resultado.append(obrigacao(
            f"GF_DIFERENCA:{fluxo.pk}", diferenca, "Saldo contratado sem parcela", total_parcelas, fornecedor=principal,
            pedido=unico, extras=sem_beneficiario,
        ))
    return resultado


@transaction.atomic
def sincronizar_contas_grande_fornecedor(fluxo, *, usuario=None):
    """Uma única fonte por contratação: o cronograma quando existir; senão, os pedidos.

    Antes da contratação não há obrigação. Gatilhos e o status LIBERADO das
    parcelas são acompanhamento operacional e não alteram as contas.
    """
    pedidos = list(PedidoCompra.objects.select_for_update().filter(processo_id=fluxo.processo_id).order_by("pk"))
    fluxo = GrandeFornecedorProcesso.objects.select_related("processo__obra", "processo__apropriacao").get(pk=fluxo.pk)
    processo = fluxo.processo
    contas = TituloPagar.objects.filter(
        origem=TituloPagar.Origem.GRANDE_FORNECEDOR, origem_detalhe=f"GF {processo.numero}",
    )
    contas_gf = list(contas.select_for_update().order_by("parcela_ordem", "pk"))
    ativas = contas.exclude(status=TituloPagar.Status.CANCELADO)
    diretos = [pedido for pedido in pedidos if pedido.contas_geradas_em]
    if not diretos or any(
        not pedido.contas_geradas_em and pedido.status != PedidoCompra.Status.CANCELADO for pedido in pedidos
    ):
        # Sem contratação, ou com pedido anterior ainda não conciliado: calcular só com os
        # pedidos novos reduziria ou repetiria as contas antigas do mesmo cronograma.
        return ativas

    vigentes = [pedido for pedido in diretos if pedido.status != PedidoCompra.Status.CANCELADO]
    cancelados = [pedido for pedido in diretos if pedido.status == PedidoCompra.Status.CANCELADO]
    contas_pedidos = [conta for pedido in diretos for conta in _contas_do_pedido(pedido)]
    if not vigentes:
        _tratar_cancelamento(
            contas_gf + contas_pedidos, reconhecido=valor_recebido(cancelados),
            rotulo=f"Grande Fornecedor {processo.numero}", usuario=usuario,
        )
        return ativas

    parcelas = list(
        fluxo.parcelas.exclude(status=ParcelaGrandeFornecedor.Status.CANCELADO)
        .prefetch_related("rateios__fornecedor").order_by("ordem", "pk")
    )
    em_andamento = [
        conta for conta in contas_pedidos
        if conta.esta_pago or conta.status in {TituloPagar.Status.AGUARDANDO_APROVACAO, TituloPagar.Status.APROVADO}
    ]
    # Entregas liberadas no fluxo anterior já cobrem parte da contratação: só o saldo pode ser gerado.
    em_andamento += TituloPagar.objects.select_for_update().filter(
        pedido__in=diretos, origem=TituloPagar.Origem.COMPRA,
    ).exclude(status=TituloPagar.Status.CANCELADO).exclude(Q(referencia_externa__isnull=False) & filtro_contas_diretas())
    if parcelas and not em_andamento:
        contratado = sum((pedido.valor_total for pedido in vigentes), ZERO) + valor_recebido(cancelados)
        solicitante = solicitante_do_pedido(vigentes[0], usuario)
        _aplicar_conjunto(
            contas_gf + contas_pedidos,
            _obrigacoes_do_cronograma(fluxo, parcelas, vigentes, contratado, solicitante),
            solicitante=solicitante, usuario=usuario,
            motivo_substituicao="Conta substituída pelo cronograma contratual vigente.",
        )
        _encerrar_previsoes_antigas(diretos)
        return ativas

    contas_gf = [conta for conta in contas_gf if conta.status != TituloPagar.Status.CANCELADO]
    if parcelas:
        for conta in em_andamento:
            _sinalizar_uma_vez(
                conta, "cronograma_posterior", "|".join(str(parcela.pk) for parcela in parcelas),
                "A contratação tem cronograma, mas a conta do pedido já havia avançado. "
                "As contas do pedido foram mantidas.", usuario,
            )
    if any(_travado(conta) for conta in contas_gf):
        return ativas  # o cronograma já tem conta paga ou enviada: gerar pelos pedidos duplicaria a dívida
    for conta in contas_gf:
        if not _travado(conta):
            _cancelar_pela_origem(conta, motivo="Conta substituída pelas parcelas do pedido.", usuario=usuario)
    for pedido in diretos:
        _sincronizar_pelo_pedido(pedido, usuario=usuario)
    return ativas
