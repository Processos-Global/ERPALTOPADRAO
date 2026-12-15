from decimal import Decimal

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone

from core.storage import private_media_storage
from financeiro.services.regras import calcular_saldo_titulo, calcular_situacao_temporal
from .cadastros import PlanoFinanceiro
from .previsoes import PrevisaoFinanceira


class SolicitacaoAvulsa(models.Model):
    """Identifica uma tentativa de criação e o conjunto de parcelas produzido."""

    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    chave = models.UUIDField()
    impressao_digital = models.CharField(max_length=64)
    criado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("usuario", "chave"), name="fin_avulsa_usuario_chave_uniq"),
        ]


class TituloPagar(models.Model):
    """Conta a pagar.

    No Financeiro v2, cada registro representa uma obrigação financeira única:
    um beneficiário, um valor e um vencimento/gatilho. Parcelas de compras e de
    Grandes Fornecedores viram contas independentes.
    """

    class Origem(models.TextChoices):
        MANUAL = "MANUAL", "Lançamento manual"
        COMPRA = "COMPRA", "Compras"
        MAO_OBRA = "MAO_OBRA", "Mão de obra"
        GRANDE_FORNECEDOR = "GRANDE_FORNECEDOR", "Grande fornecedor"
        # Valores legados mantidos para leitura de dados antigos.
        CONTRATO = "CONTRATO", "Contrato (legado)"
        MEDICAO = "MEDICAO", "Medição (legado)"
        DESPESA = "DESPESA", "Despesa (legado)"
        IMPOSTO = "IMPOSTO", "Imposto (legado)"
        ADIANTAMENTO = "ADIANTAMENTO", "Adiantamento (legado)"
        REEMBOLSO = "REEMBOLSO", "Reembolso (legado)"
        FOLHA = "FOLHA", "Folha (legado)"
        OUTRO = "OUTRO", "Outro (legado)"

    class Status(models.TextChoices):
        PREVISTA = "PREVISTA", "Prevista"
        AGUARDANDO_APROVACAO = "AGUARDANDO_APROVACAO", "Aguardando aprovação"
        APROVADO = "APROVADO", "Aprovado"
        PAGO = "PAGO", "Pago"
        REJEITADO = "REJEITADO", "Rejeitado"
        CORRECAO_SOLICITADA = "CORRECAO_SOLICITADA", "Correção solicitada"
        CANCELADO = "CANCELADO", "Cancelado"

    # Origens cujo título nasce na emissão do pedido e passa por conferência.
    ORIGENS_COM_CONFERENCIA = (Origem.COMPRA, Origem.GRANDE_FORNECEDOR)
    STATUS_DEVOLVIDOS = (Status.REJEITADO, Status.CORRECAO_SOLICITADA)

    class Conferencia(models.TextChoices):
        NAO_CONFERIDO = "NAO_CONFERIDO", "Não conferido"
        CONFERIDO = "CONFERIDO", "Conferido"
        DIVERGENCIA = "DIVERGENCIA", "Divergência"

    class Classificacao(models.TextChoices):
        OUTRO = 'OUTRO', 'Outro pagamento'
        MATERIAL = 'MATERIAL', 'Materiais'
        SERVICO = 'SERVICO', 'Serviços'
        REEMBOLSO = 'REEMBOLSO', 'Reembolso'

    classificacao = models.CharField(max_length=16, choices=Classificacao.choices, default=Classificacao.OUTRO, db_index=True)
    numero = models.CharField(max_length=24, unique=True, db_index=True)
    origem = models.CharField(max_length=30, choices=Origem.choices, default=Origem.MANUAL, db_index=True)
    status = models.CharField(max_length=30, choices=Status.choices, default=Status.PREVISTA, db_index=True)
    conferencia = models.CharField(max_length=20, choices=Conferencia.choices, default=Conferencia.NAO_CONFERIDO, db_index=True)

    fornecedor = models.ForeignKey(
        "cadastros.Fornecedor",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="titulos_financeiros",
    )
    beneficiario_nome = models.CharField(max_length=255, blank=True, db_index=True)
    beneficiario_documento = models.CharField(max_length=40, blank=True)
    beneficiario_banco = models.CharField(max_length=120, blank=True)
    beneficiario_agencia = models.CharField(max_length=30, blank=True)
    beneficiario_conta_corrente = models.CharField(max_length=40, blank=True)
    beneficiario_operacao = models.CharField(max_length=30, blank=True)
    beneficiario_pix = models.CharField(max_length=255, blank=True)
    beneficiario_titular = models.CharField(max_length=255, blank=True)

    obra = models.ForeignKey(
        "obras.Obra",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="titulos_financeiros",
    )
    plano_financeiro = models.ForeignKey(
        PlanoFinanceiro,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="titulos",
    )
    materiais = models.ManyToManyField(
        "cadastros.Material",
        blank=True,
        related_name="titulos_financeiros_manuais",
        help_text="Materiais selecionados em solicitações avulsas do tipo material.",
    )

    pedido = models.ForeignKey(
        "compras.PedidoCompra",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="titulos_financeiros",
    )
    recebimento = models.ForeignKey(
        "compras.RecebimentoPedido",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="titulos_financeiros",
    )
    previsao_origem = models.ForeignKey(
        PrevisaoFinanceira,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="titulos_gerados",
    )

    referencia_externa = models.CharField(
        max_length=120,
        null=True,
        blank=True,
        unique=True,
        help_text="Chave idempotente da origem integrada, ex.: COMPRA_PARCELA:123.",
    )
    origem_detalhe = models.CharField(max_length=255, blank=True)
    solicitacao_avulsa = models.ForeignKey(
        SolicitacaoAvulsa, null=True, blank=True, on_delete=models.PROTECT, related_name="titulos",
    )
    parcela_ordem = models.PositiveIntegerField(null=True, blank=True)
    parcela_total = models.PositiveIntegerField(null=True, blank=True)
    parcela_descricao = models.CharField(max_length=255, blank=True)
    gatilho_pagamento = models.CharField(max_length=120, blank=True)
    condicao_pagamento = models.CharField(max_length=255, blank=True)
    meio_pagamento = models.CharField(max_length=20, blank=True, choices=[
        ("BOLETO", "Boleto"), ("PIX", "PIX"),
        ("TRANSFERENCIA", "Transferência"), ("DEPOSITO", "Depósito"),
        ("OUTRO", "Outro"),
    ], help_text="Meio previsto; pode ser confirmado na emissão do malote.")

    descricao = models.CharField(max_length=300)
    especificacao_pagamento = models.TextField(
        blank=True,
        help_text="Detalhamento do que está sendo pago: itens, especificações, parcela e origem.",
    )
    documento_numero = models.CharField(max_length=100, blank=True, db_index=True)
    arquivo_documento = models.FileField(
        max_length=500,
        storage=private_media_storage,
        upload_to="financeiro/documentos/%Y/%m/",
        blank=True,
    )
    data_emissao = models.DateField(null=True, blank=True)
    competencia = models.DateField(null=True, blank=True)
    vencimento = models.DateField(null=True, blank=True, db_index=True)
    valor_original = models.DecimalField(
        max_digits=18,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    desconto = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    juros = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    multa = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    outros_acrescimos = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    observacao = models.TextField(blank=True)
    ciclo_aprovacao = models.PositiveIntegerField(default=0)
    valor_contratado = models.DecimalField(
        max_digits=18, decimal_places=2, null=True, blank=True, editable=False,
        help_text="Valor comercial da parcela em Compras. Ajustes financeiros ficam em valor_original.",
    )
    dados_origem = models.JSONField(
        default=dict, blank=True, editable=False,
        help_text="Última versão comercial sincronizada e pendências abertas pela origem.",
    )
    conferido_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, editable=False, on_delete=models.SET_NULL,
        related_name="titulos_financeiros_conferidos",
    )
    conferido_em = models.DateTimeField(null=True, blank=True, editable=False)
    justificativa_conferencia = models.CharField(max_length=500, blank=True, editable=False)
    criado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        on_delete=models.SET_NULL,
        related_name="titulos_financeiros_criados",
    )
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)
    cancelado_em = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("vencimento", "numero")
        constraints = [
            models.UniqueConstraint(
                fields=("solicitacao_avulsa", "parcela_ordem"), name="fin_avulsa_ordem_uniq",
            ),
            models.UniqueConstraint(
                fields=("recebimento", "parcela_ordem"), name="fin_recebimento_ordem_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=["status", "vencimento"], name="fin_tit_st_venc_idx"),
            models.Index(fields=["obra", "status"], name="fin_tit_obra_st_idx"),
            models.Index(fields=["fornecedor", "vencimento"], name="fin_tit_forn_venc_idx"),
            models.Index(fields=["origem", "status"], name="fin_tit_orig_st_idx"),
        ]

    def __str__(self):
        return f"{self.numero} · {self.descricao}"

    @classmethod
    def filtro_em_conferencia(cls, prefixo=""):
        """PREVISTA só significa conferência nas contas geradas por Compras."""
        return models.Q(**{f"{prefixo}status__in": cls.STATUS_DEVOLVIDOS}) | models.Q(**{
            f"{prefixo}status": cls.Status.PREVISTA, f"{prefixo}origem__in": cls.ORIGENS_COM_CONFERENCIA,
        })

    @property
    def exige_conferencia(self):
        return self.origem in self.ORIGENS_COM_CONFERENCIA

    @property
    def em_conferencia(self):
        return self.status in self.STATUS_DEVOLVIDOS or (
            self.status == self.Status.PREVISTA and self.exige_conferencia
        )

    @property
    def conferencia_concluida(self):
        return self.conferido_em is not None

    def get_status_display(self):
        """Rótulo do fluxo visível; o valor interno é preservado para o histórico."""
        if self.status == self.Status.REJEITADO:
            return "Em conferência · reprovada"
        if self.status == self.Status.CORRECAO_SOLICITADA:
            return "Em conferência · correção solicitada"
        if self.em_conferencia:
            return "Em conferência"
        return self.Status(self.status).label if self.status in self.Status.values else self.status

    @property
    def ajuste_financeiro(self):
        """Diferença entre o valor financeiro da parcela e o contratado em Compras."""
        if self.valor_contratado is None:
            return Decimal("0")
        return self.valor_liquido - self.valor_contratado

    @property
    def pendencias_origem(self):
        return list((self.dados_origem or {}).get("pendencias") or [])

    @property
    def acrescimos(self):
        return (
            (self.juros or Decimal("0"))
            + (self.multa or Decimal("0"))
            + (self.outros_acrescimos or Decimal("0"))
        )

    @property
    def valor_liquido(self):
        return max(
            (self.valor_original or Decimal("0"))
            + self.acrescimos
            - (self.desconto or Decimal("0")),
            Decimal("0"),
        )

    @property
    def total_pago(self):
        pagamento = getattr(self, "pagamento", None)
        if pagamento and pagamento.status == "EFETIVADO":
            return pagamento.valor
        return Decimal("0")

    @property
    def saldo_aberto(self):
        return calcular_saldo_titulo(
            self.valor_original,
            self.acrescimos,
            self.desconto,
            self.total_pago,
        )

    @property
    def esta_pago(self):
        return self.status == self.Status.PAGO or self.total_pago > 0

    @property
    def situacao_temporal(self):
        return calcular_situacao_temporal(self.vencimento, self.status, timezone.localdate())

    @property
    def esta_vencido(self):
        return self.situacao_temporal == "VENCIDA" and self.saldo_aberto > 0

    @property
    def dias_em_atraso(self):
        if not self.esta_vencido:
            return 0
        return (timezone.localdate() - self.vencimento).days

    @property
    def beneficiario_exibicao(self):
        if self.beneficiario_nome:
            return self.beneficiario_nome
        if self.fornecedor_id:
            return getattr(self.fornecedor, "nome_exibicao", None) or str(self.fornecedor)
        return "Beneficiário não definido"

    @property
    def rotulo_parcela(self):
        if self.parcela_ordem and self.parcela_total:
            return f"{self.parcela_ordem}/{self.parcela_total}"
        if self.parcela_ordem:
            return str(self.parcela_ordem)
        return "—"

    @property
    def integrada(self):
        return bool(self.referencia_externa)


class HistoricoTituloFinanceiro(models.Model):
    titulo = models.ForeignKey(TituloPagar, on_delete=models.CASCADE, related_name="historico")
    evento = models.CharField(max_length=80)
    descricao = models.CharField(max_length=500)
    dados = models.JSONField(default=dict, blank=True)
    usuario = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        on_delete=models.SET_NULL,
        related_name="historicos_titulos_financeiros",
    )
    criado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-criado_em", "-id")


class AprovacaoTituloFinanceiro(models.Model):
    class Decisao(models.TextChoices):
        APROVADO = "APROVADO", "Aprovado"
        REJEITADO = "REJEITADO", "Rejeitado"
        CORRECAO_SOLICITADA = "CORRECAO_SOLICITADA", "Correção solicitada"

    titulo = models.ForeignKey(TituloPagar, on_delete=models.PROTECT, related_name="aprovacoes")
    ciclo = models.PositiveIntegerField(default=1)
    usuario = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        on_delete=models.SET_NULL,
        related_name="aprovacoes_financeiras",
    )
    decisao = models.CharField(max_length=20, choices=Decisao.choices)
    observacao = models.TextField(blank=True)
    criado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("criado_em", "id")
        constraints = [
            models.UniqueConstraint(fields=["titulo", "ciclo"], name="fin_aprov_tit_ciclo_uniq"),
        ]


class AnexoTituloPagar(models.Model):
    """Documento adicional vinculado a uma Conta a Pagar.

    Parcelas do mesmo pedido podem apontar para o mesmo arquivo privado; cada
    conta mantém o próprio registro de vínculo.
    """

    class Tipo(models.TextChoices):
        NOTA_FISCAL = "NOTA_FISCAL", "Nota fiscal"
        BOLETO = "BOLETO", "Boleto"
        XML = "XML", "XML"
        OUTRO = "OUTRO", "Documento complementar"

    titulo = models.ForeignKey(
        TituloPagar,
        on_delete=models.CASCADE,
        related_name="anexos",
    )
    arquivo = models.FileField(
        max_length=500,
        storage=private_media_storage,
        upload_to="financeiro/documentos_adicionais/%Y/%m/",
    )
    nome_original = models.CharField(max_length=255, blank=True)
    tipo = models.CharField(max_length=20, choices=Tipo.choices, default=Tipo.OUTRO)
    enviado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="anexos_titulos_financeiros_enviados",
    )
    criado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("criado_em", "id")

    def __str__(self):
        return self.nome_original or self.arquivo.name
