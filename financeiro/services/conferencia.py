"""Etapa de conferência das contas geradas por Compras.

Compras define o que foi contratado, o Financeiro confere o que deve ser pago e
a aprovação autoriza o pagamento. Nenhuma função daqui envia contas para
aprovação por efeito colateral: o envio é sempre uma ação explícita.
"""
from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from compras.models import ParcelaPrevistaPedido, PedidoCompra
from compras.services.valores import formatar_moeda, quantizar_moeda
from financeiro.models import AnexoTituloPagar, EnvioControleGlobal, TituloPagar
from financeiro.services.auditoria import registrar_evento
from financeiro.services.malotes import invalidar_itens_do_titulo
from financeiro.services.permissoes import possui_acao_financeiro

ZERO = Decimal("0")
SEM_BENEFICIARIO = "Beneficiário não definido"

CAMPOS_CONFERENCIA = (
    "valor_original", "desconto", "juros", "multa", "outros_acrescimos", "vencimento", "data_emissao",
    "competencia", "plano_financeiro", "documento_numero", "meio_pagamento", "observacao",
    "beneficiario_nome", "beneficiario_documento", "beneficiario_banco", "beneficiario_agencia",
    "beneficiario_conta_corrente", "beneficiario_operacao", "beneficiario_pix", "beneficiario_titular",
)
CAMPOS_DE_VALOR = {"valor_original", "desconto", "juros", "multa", "outros_acrescimos"}
# Número, observação e competência não mudam quem recebe, quanto ou quando.
CAMPOS_NEUTROS = {"observacao", "competencia"}


def _exigir_edicao(usuario):
    if not possui_acao_financeiro(usuario, "EDITAR_TITULOS"):
        raise PermissionDenied("Permissão financeira de edição necessária.")


def _bloquear(titulo):
    from financeiro.services.titulos import bloquear_titulo

    return bloquear_titulo(titulo)[0]


def envio_externo_ativo(titulo):
    """Conta que está ou pode estar no Controle Global, que não oferece alteração nem cancelamento remoto.

    Envio em andamento ou sem resposta conclusiva também trava: reescrever a conta
    agora deixaria os dois sistemas com valores ou beneficiários diferentes.
    """
    situacoes = EnvioControleGlobal.Situacao
    return EnvioControleGlobal.objects.filter(titulo_id=titulo.pk).filter(
        Q(situacao=situacoes.PENDENTE) | Q(situacao=situacoes.ERRO, resultado_incerto=True)
        | (Q(situacao=situacoes.ENVIADO) & ~Q(status_cg=EnvioControleGlobal.StatusCG.CANCELADO))
    ).exists()


def exigir_sem_envio_externo(titulo):
    if envio_externo_ativo(titulo):
        raise ValueError(
            f"A conta {titulo.numero} já foi enviada ao Controle Global, ou o envio ainda não teve resposta, e não pode ser "
            "alterada remotamente. Atualize a situação do envio e, se ela constar lá, cancele a solicitação no Controle Global."
        )


def voltar_para_conferencia(titulo, *, usuario, motivo, dados=None):
    """Invalida conferência e aprovação de um título bloqueado, sem reenviá-lo.

    A decisão anterior e o malote emitido permanecem no histórico.
    """
    anterior = titulo.status
    titulo.status = TituloPagar.Status.PREVISTA
    titulo.conferencia = TituloPagar.Conferencia.NAO_CONFERIDO
    titulo.conferido_por = None
    titulo.conferido_em = None
    titulo.save(update_fields=["status", "conferencia", "conferido_por", "conferido_em", "atualizado_em"])
    malotes = []
    if anterior == TituloPagar.Status.APROVADO:
        malotes = invalidar_itens_do_titulo(titulo, motivo)
    registrar_evento(
        titulo,
        "APROVACAO_INVALIDADA" if anterior == TituloPagar.Status.APROVADO else "CONFERENCIA_REABERTA",
        motivo[:500], usuario,
        {"status_anterior": anterior, "ciclo": titulo.ciclo_aprovacao, "malotes_invalidados": malotes, **(dados or {})},
    )
    return titulo


def reabrir_conferencia_se_concluida(titulo, *, usuario, motivo, dados=None):
    """Aplica a invalidação só quando já existia algo a invalidar."""
    if titulo.status in {TituloPagar.Status.AGUARDANDO_APROVACAO, TituloPagar.Status.APROVADO} or titulo.conferido_em:
        voltar_para_conferencia(titulo, usuario=usuario, motivo=motivo, dados=dados)
        return True
    return False


# ------------------------------------------------------------- documentação

def titulos_relacionados(titulo):
    """Parcelas ativas da mesma contratação, incluindo a própria conta."""
    if titulo.pedido_id:
        filtro = Q(pedido_id=titulo.pedido_id)
    elif titulo.origem == TituloPagar.Origem.GRANDE_FORNECEDOR and titulo.origem_detalhe:
        filtro = Q(origem=titulo.origem, origem_detalhe=titulo.origem_detalhe)
    elif titulo.solicitacao_avulsa_id:
        filtro = Q(solicitacao_avulsa_id=titulo.solicitacao_avulsa_id)
    else:
        filtro = Q(pk=titulo.pk)
    return TituloPagar.objects.filter(filtro).exclude(
        status=TituloPagar.Status.CANCELADO,
    ).order_by("parcela_ordem", "pk")


def pedidos_da_conta(titulo):
    """Pedidos contratados que deram origem à conta, inclusive nas parcelas de Grandes Fornecedores."""
    if titulo.pedido_id:
        return PedidoCompra.objects.filter(pk=titulo.pedido_id)
    if titulo.origem == TituloPagar.Origem.GRANDE_FORNECEDOR and titulo.origem_detalhe.startswith("GF "):
        return PedidoCompra.objects.filter(processo__numero=titulo.origem_detalhe[3:]).order_by("pk")
    return PedidoCompra.objects.none()


def possui_documentos(titulo):
    return bool(titulo.arquivo_documento) or titulo.anexos.exists()


def vincular_documentos(origem_anexos, destino, *, usuario):
    """Cria vínculos para arquivos já armazenados, sem copiar o conteúdo."""
    existentes = set(destino.anexos.values_list("arquivo", flat=True))
    novos = []
    for anexo in origem_anexos:
        if anexo.arquivo.name in existentes:
            continue
        existentes.add(anexo.arquivo.name)
        novos.append(AnexoTituloPagar(
            titulo=destino, arquivo=anexo.arquivo.name, nome_original=anexo.nome_original,
            tipo=anexo.tipo, enviado_por=usuario or anexo.enviado_por,
        ))
    AnexoTituloPagar.objects.bulk_create(novos)
    return len(novos)


@transaction.atomic
def anexar_documentos(titulo, *, arquivos, tipo, usuario, compartilhar=False):
    """Anexa sem mudar a etapa. Só uma conta já submetida volta à conferência."""
    _exigir_edicao(usuario)
    if tipo not in AnexoTituloPagar.Tipo.values:
        raise ValidationError("Selecione um tipo de documento válido.")
    if not arquivos:
        raise ValidationError("Selecione ao menos um documento.")
    titulo = _bloquear(titulo)
    _exigir_em_conferencia(titulo)
    criados = []
    for arquivo in arquivos:
        anexo = AnexoTituloPagar(titulo=titulo, nome_original=arquivo.name[:255], tipo=tipo, enviado_por=usuario)
        anexo.arquivo.save(arquivo.name, arquivo, save=False)
        anexo.save()
        criados.append(anexo)
    registrar_evento(titulo, "DOCUMENTO_ANEXADO", "Documento anexado na conferência." if len(criados) == 1 else f"{len(criados)} documentos anexados na conferência.", usuario, {
        "tipo": tipo, "anexos": [anexo.pk for anexo in criados],
    })
    compartilhados = compartilhar_documentos(titulo, usuario=usuario, anexos=criados) if compartilhar else 0
    return criados, compartilhados


@transaction.atomic
def vincular_nota_recebimento(titulo, recebimento, *, usuario, compartilhar=False):
    """Aproveita a nota fiscal já registrada em Compras, sem novo upload."""
    _exigir_edicao(usuario)
    titulo = _bloquear(titulo)
    _exigir_em_conferencia(titulo)
    if not recebimento.arquivo_nota_fiscal or recebimento.pedido_id not in pedidos_da_conta(titulo).values_list("pk", flat=True):
        raise ValidationError("A nota fiscal selecionada não pertence a esta contratação.")
    arquivo = recebimento.arquivo_nota_fiscal.name
    anexo = titulo.anexos.filter(arquivo=arquivo).first()
    if anexo is None:
        anexo = AnexoTituloPagar.objects.create(
            titulo=titulo, arquivo=arquivo, nome_original=recebimento.nome_arquivo_nota_fiscal[:255],
            tipo=AnexoTituloPagar.Tipo.NOTA_FISCAL, enviado_por=usuario,
        )
        registrar_evento(titulo, "DOCUMENTO_ANEXADO", "Nota fiscal registrada em Compras vinculada à conta.", usuario, {
            "recebimento_id": recebimento.pk, "anexos": [anexo.pk],
        })
    return compartilhar_documentos(titulo, usuario=usuario, anexos=[anexo]) if compartilhar else 0


@transaction.atomic
def compartilhar_documentos(titulo, *, usuario, anexos=None):
    """Reaproveita a documentação nas parcelas relacionadas que estão em conferência."""
    _exigir_edicao(usuario)
    anexos = list(titulo.anexos.all()) if anexos is None else anexos
    total = 0
    destinos = titulos_relacionados(titulo).exclude(pk=titulo.pk).select_for_update()
    for destino in destinos:
        if not destino.em_conferencia or destino.fornecedor_id != titulo.fornecedor_id:
            continue
        if vinculados := vincular_documentos(anexos, destino, usuario=usuario):
            total += 1
            registrar_evento(
                destino, "DOCUMENTO_COMPARTILHADO",
                f"{vinculados} documento(s) reaproveitado(s) da conta {titulo.numero}.", usuario,
                {"titulo_origem_id": titulo.pk},
            )
    return total


# ------------------------------------------------------------- conferência

def _exigir_em_conferencia(titulo):
    if titulo.esta_pago:
        raise ValidationError("Conta paga é um registro histórico e não pode ser alterada.")
    if not titulo.em_conferencia:
        raise ValidationError(
            f"A conta está com a situação “{titulo.get_status_display()}” e não pode ser alterada pela conferência."
        )


def divergencias_do_titulo(titulo):
    """Diferenças entre o contratado em Compras e os dados financeiros vigentes."""
    base = (titulo.dados_origem or {}).get("base") or {}
    divergencias = [pendencia["texto"] for pendencia in titulo.pendencias_origem]
    if titulo.valor_contratado is not None and titulo.valor_liquido != titulo.valor_contratado:
        divergencias.append(
            f"Valor financeiro de {formatar_moeda(titulo.valor_liquido)} difere do contratado de {formatar_moeda(titulo.valor_contratado)}."
        )
    if base.get("vencimento") and titulo.vencimento and titulo.vencimento.isoformat() != base["vencimento"]:
        ano, mes, dia = base["vencimento"].split("-")
        divergencias.append(f"Vencimento {titulo.vencimento:%d/%m/%Y} difere do previsto em Compras ({dia}/{mes}/{ano}).")
    if "plano_financeiro" in base and base["plano_financeiro"] and titulo.plano_financeiro_id != base["plano_financeiro"]:
        divergencias.append("Apropriação financeira diferente da definida em Compras.")
    if titulo.fornecedor_id and titulo.beneficiario_documento:
        documento = "".join(filter(str.isdigit, titulo.beneficiario_documento))
        cadastro = "".join(filter(str.isdigit, titulo.fornecedor.documento or ""))
        if cadastro and documento and documento != cadastro:
            divergencias.append("O documento do beneficiário difere do cadastro do fornecedor.")
    return divergencias


def _dados_bancarios_suficientes(titulo):
    if titulo.meio_pagamento == "PIX":
        return bool(titulo.beneficiario_pix)
    if titulo.meio_pagamento in {"TRANSFERENCIA", "DEPOSITO"}:
        return bool(titulo.beneficiario_banco and titulo.beneficiario_agencia and titulo.beneficiario_conta_corrente)
    return True


def pendencias_obrigatorias(titulo):
    """Dados sem os quais a conta não pode ser paga. Documento fiscal não está aqui."""
    pendencias = []
    if not titulo.vencimento:
        pendencias.append("Informe o vencimento.")
    if titulo.valor_liquido <= ZERO:
        pendencias.append("O valor a pagar deve ser maior que zero.")
    if not titulo.plano_financeiro_id:
        pendencias.append("Defina a apropriação financeira.")
    if titulo.beneficiario_exibicao == SEM_BENEFICIARIO:
        pendencias.append("Defina o beneficiário.")
    if not (titulo.especificacao_pagamento or "").strip():
        pendencias.append("Informe o que está sendo pago.")
    if not titulo.meio_pagamento:
        pendencias.append("Informe a forma de pagamento.")
    elif not _dados_bancarios_suficientes(titulo):
        pendencias.append("Complete os dados bancários exigidos pela forma de pagamento.")
    return pendencias


def _texto(valor):
    if valor is None:
        return ""
    if hasattr(valor, "pk"):
        return str(valor.pk)
    return format(valor, ".2f") if isinstance(valor, Decimal) else str(valor)


@transaction.atomic
def salvar_conferencia(titulo, *, usuario, dados, motivo=""):
    """Grava os dados conferidos e permanece na mesma etapa."""
    _exigir_edicao(usuario)
    titulo = _bloquear(titulo)
    _exigir_em_conferencia(titulo)
    motivo = (motivo or "").strip()
    valor_anterior = titulo.valor_liquido
    alterados = {}
    for campo in CAMPOS_CONFERENCIA:
        if campo not in dados or getattr(titulo, campo) == dados[campo]:
            continue
        alterados[campo] = {"anterior": _texto(getattr(titulo, campo)), "novo": _texto(dados[campo])}
        setattr(titulo, campo, dados[campo])
    if not alterados:
        return titulo

    altera_valor = bool(CAMPOS_DE_VALOR & alterados.keys())
    if altera_valor and not motivo:
        raise ValidationError({"motivo_ajuste": "Informe o motivo da alteração do valor."})
    if altera_valor and titulo.valor_liquido <= ZERO:
        raise ValidationError({"desconto": "O valor a pagar deve ser maior que zero."})
    titulo.save()
    if reabrir := bool(alterados.keys() - CAMPOS_NEUTROS) and titulo.conferido_em is not None:
        voltar_para_conferencia(titulo, usuario=usuario, motivo="Dados alterados depois da conclusão da conferência.")
    if altera_valor:
        registrar_evento(titulo, "AJUSTE_VALOR", motivo[:500], usuario, {
            "valor_contratado_original": _texto(titulo.valor_contratado),
            "valor_financeiro_anterior": _texto(valor_anterior),
            "valor_novo": _texto(titulo.valor_liquido),
            "motivo": motivo,
        })
    # Dados bancários são identificados pelo nome do campo, sem expor o conteúdo.
    visiveis = {c: v for c, v in alterados.items() if not c.startswith("beneficiario_")}
    registrar_evento(titulo, "CONFERENCIA_SALVA", "Dados da conferência salvos.", usuario, {
        "campos_alterados": sorted(alterados), "alteracoes": visiveis, "conferencia_reaberta": reabrir,
    })
    return titulo


@transaction.atomic
def finalizar_conferencia(titulo, *, usuario, justificativa=""):
    """Conclui a conferência. Divergência ou falta de documento exige justificativa."""
    _exigir_edicao(usuario)
    titulo = _bloquear(titulo)
    _exigir_em_conferencia(titulo)
    if titulo.conferido_em:
        return titulo
    if pendencias := pendencias_obrigatorias(titulo):
        raise ValidationError(pendencias)
    justificativa = (justificativa or "").strip()[:500]
    divergencias = divergencias_do_titulo(titulo)
    sem_documento = not possui_documentos(titulo)
    if (divergencias or sem_documento) and not justificativa:
        raise ValidationError(
            "Justifique as divergências encontradas para concluir a conferência." if divergencias
            else "Nenhum documento foi anexado. Informe por que a conta segue sem documento fiscal."
        )
    titulo.conferencia = TituloPagar.Conferencia.DIVERGENCIA if divergencias else TituloPagar.Conferencia.CONFERIDO
    titulo.conferido_por = usuario
    titulo.conferido_em = timezone.now()
    titulo.justificativa_conferencia = justificativa
    titulo.dados_origem = {**(titulo.dados_origem or {}), "pendencias": []}
    titulo.save(update_fields=[
        "conferencia", "conferido_por", "conferido_em", "justificativa_conferencia", "dados_origem", "atualizado_em",
    ])
    registrar_evento(titulo, "CONFERENCIA_FINALIZADA", justificativa or "Conferência concluída sem divergências.", usuario, {
        "divergencias": divergencias, "sem_documento": sem_documento,
        "valor_contratado": _texto(titulo.valor_contratado), "valor_financeiro": _texto(titulo.valor_liquido),
    })
    return titulo


@transaction.atomic
def resolver_pendencias_origem(titulo, *, usuario, observacao):
    """Encerra o alerta de uma conta paga cujo pedido mudou depois do pagamento."""
    _exigir_edicao(usuario)
    observacao = (observacao or "").strip()
    if not observacao:
        raise ValidationError("Descreva o tratamento financeiro adotado.")
    titulo = _bloquear(titulo)
    pendencias = titulo.pendencias_origem
    if not pendencias:
        return titulo
    titulo.dados_origem = {**titulo.dados_origem, "pendencias": []}
    titulo.save(update_fields=["dados_origem", "atualizado_em"])
    registrar_evento(titulo, "PENDENCIA_ORIGEM_TRATADA", observacao[:500], usuario, {"pendencias": pendencias})
    return titulo


@transaction.atomic
def devolver_para_conferencia(titulo, *, usuario, motivo):
    """Retira da aprovação, por decisão explícita, uma conta que precisa ser corrigida."""
    _exigir_edicao(usuario)
    motivo = (motivo or "").strip()
    if not motivo:
        raise ValidationError("Informe por que a conta precisa voltar para a conferência.")
    titulo = _bloquear(titulo)
    if not titulo.exige_conferencia or titulo.esta_pago or titulo.status not in {
        TituloPagar.Status.AGUARDANDO_APROVACAO, TituloPagar.Status.APROVADO,
    }:
        raise ValidationError("Somente contas de Compras em aprovação ou aprovadas podem voltar para a conferência.")
    try:
        exigir_sem_envio_externo(titulo)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    return voltar_para_conferencia(titulo, usuario=usuario, motivo=motivo)


# ------------------------------------------------------------- parcelamento

@transaction.atomic
def aplicar_data_base(titulo, *, usuario, data_base):
    """Preenche vencimentos em aberto a partir dos prazos contratados e de uma data informada."""
    _exigir_edicao(usuario)
    if not titulo.pedido_id:
        raise ValidationError("Somente contas de pedidos possuem prazos contratados.")
    atualizados = 0
    _bloquear(titulo)
    for conta in titulos_relacionados(titulo).select_for_update():
        dias = ((conta.dados_origem or {}).get("base") or {}).get("dias")
        if dias is None or not conta.em_conferencia or conta.vencimento or conta.conferido_em:
            continue
        salvar_conferencia(conta, usuario=usuario, dados={"vencimento": data_base + timedelta(days=dias)})
        atualizados += 1
    if not atualizados:
        raise ValidationError("Não há parcelas em aberto com prazo contratado e vencimento pendente.")
    return atualizados


@transaction.atomic
def definir_parcelamento(pedido, *, linhas, usuario):
    """Registra o parcelamento contratado quando a condição textual não é interpretável.

    Altera apenas o plano de parcelas; o valor comercial do pedido não muda.
    """
    from financeiro.services.integracoes import adiar_sinais_financeiros_pedido, sincronizar_contas_pedido

    _exigir_edicao(usuario)
    pedido = PedidoCompra.objects.select_for_update().get(pk=pedido.pk)
    if not pedido.contas_geradas_em or pedido.status == PedidoCompra.Status.CANCELADO:
        raise ValidationError("O parcelamento só pode ser definido em pedidos ativos do fluxo direto.")
    titulos = list(TituloPagar.objects.select_for_update().filter(pedido=pedido).exclude(status=TituloPagar.Status.CANCELADO))
    if not titulos or any(titulo.esta_pago or not titulo.em_conferencia for titulo in titulos):
        raise ValidationError("Todas as contas do pedido precisam estar em conferência para redefinir as parcelas.")
    if any(not (titulo.referencia_externa or "").startswith(("COMPRA_PEDIDO:", "COMPRA_PARCELA:")) for titulo in titulos):
        raise ValidationError("O pedido possui contas de outra origem. Concilie-o antes de redefinir as parcelas.")
    if not 1 <= len(linhas) <= 60:
        raise ValidationError("Informe de 1 a 60 parcelas.")
    if any(valor is None or valor <= ZERO for valor, _ in linhas):
        raise ValidationError("Todas as parcelas precisam de um valor maior que zero.")
    soma = sum((quantizar_moeda(valor) for valor, _ in linhas), ZERO)
    if soma != pedido.valor_total:
        raise ValidationError(f"As parcelas somam {formatar_moeda(soma)}, mas o pedido foi contratado por {formatar_moeda(pedido.valor_total)}.")
    with adiar_sinais_financeiros_pedido():
        atuais = list(pedido.parcelas_previstas.order_by("ordem", "pk"))
        for ordem, (valor, data) in enumerate(linhas, start=1):
            parcela = atuais[ordem - 1] if ordem <= len(atuais) else ParcelaPrevistaPedido(pedido=pedido)
            parcela.ordem, parcela.valor, parcela.percentual, parcela.dias = ordem, quantizar_moeda(valor), None, None
            parcela.data_prevista = data
            parcela.evento_gatilho = ParcelaPrevistaPedido.Gatilho.DATA
            parcela.descricao = f"Parcela contratada {ordem}/{len(linhas)}"
            parcela.save()
        for excedente in atuais[len(linhas):]:
            excedente.delete()
        return sincronizar_contas_pedido(pedido, usuario=usuario, motivo="Parcelamento contratado definido na conferência.")
