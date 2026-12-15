from django.db import models

from .titulos import TituloPagar


class EnvioControleGlobal(models.Model):
    """Espelho de uma Conta a Pagar aprovada que foi enviada ao Controle Global.

    O ERP cria o registro na aprovação do gestor. A conta entra no Controle Global
    direto em AGUARDANDO_PAGAMENTO (o Alto Padrão não usa Mega nem Approvo), e o
    pagamento volta por webhook ou pela conciliação periódica. Os status de Mega e
    Approvo ficam só por compatibilidade.
    """

    class Situacao(models.TextChoices):
        PENDENTE = "PENDENTE", "Aguardando envio"
        ENVIADO = "ENVIADO", "Enviado"
        ERRO = "ERRO", "Erro no envio"

    class StatusCG(models.TextChoices):
        AGUARDANDO_LANCAMENTO_MEGA = "AGUARDANDO_LANCAMENTO_MEGA", "Aguardando lançamento no Mega"
        AGUARDANDO_VALIDACAO_APPROVO = "AGUARDANDO_VALIDACAO_APPROVO", "Lançado no Mega · aguardando Approvo"
        AGUARDANDO_PAGAMENTO = "AGUARDANDO_PAGAMENTO", "Aguardando pagamento"
        PAGO = "PAGO", "Pago"
        CANCELADO = "CANCELADO", "Cancelado"

    titulo = models.OneToOneField(TituloPagar, on_delete=models.PROTECT, related_name="envio_controle_global")
    referencia = models.CharField(max_length=60, unique=True)
    situacao = models.CharField(max_length=10, choices=Situacao.choices, default=Situacao.PENDENTE, db_index=True)
    tentativas = models.PositiveIntegerField(default=0)
    ultimo_erro = models.TextField(blank=True)
    resultado_incerto = models.BooleanField(
        default=False, help_text="A última tentativa não teve resposta conclusiva: a conta pode existir no Controle Global.",
    )
    ultima_tentativa_em = models.DateTimeField(null=True, blank=True)
    enviado_em = models.DateTimeField(null=True, blank=True)

    solicitacao_cg = models.CharField(max_length=32, blank=True)
    titulo_cg = models.CharField(max_length=32, blank=True)
    status_cg = models.CharField(max_length=40, choices=StatusCG.choices, blank=True, db_index=True)
    numero_mega = models.CharField(max_length=100, blank=True)
    data_lancamento_mega = models.DateField(null=True, blank=True)
    validado_approvo_em = models.DateTimeField(null=True, blank=True)
    data_pagamento_cg = models.DateField(null=True, blank=True)
    valor_pago_cg = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    comprovante_pendente = models.BooleanField(default=False)
    atualizado_cg_em = models.DateTimeField(null=True, blank=True)

    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-criado_em", "-id")
        verbose_name = "Envio ao Controle Global"
        verbose_name_plural = "Envios ao Controle Global"

    def __str__(self):
        return f"{self.referencia} · {self.get_situacao_display()}"
