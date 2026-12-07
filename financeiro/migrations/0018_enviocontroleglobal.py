import django.db.models.deletion
from django.db import migrations, models


# Apenas cria uma tabela nova; nenhum dado existente é alterado.
# Reversão: remove a tabela (perde só o espelho dos envios ao Controle Global).
class Migration(migrations.Migration):

    dependencies = [
        ("financeiro", "0017_solicitacoes_recebimentos"),
    ]

    operations = [
        migrations.CreateModel(
            name="EnvioControleGlobal",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("referencia", models.CharField(max_length=60, unique=True)),
                ("situacao", models.CharField(choices=[("PENDENTE", "Aguardando envio"), ("ENVIADO", "Enviado"), ("ERRO", "Erro no envio")], db_index=True, default="PENDENTE", max_length=10)),
                ("tentativas", models.PositiveIntegerField(default=0)),
                ("ultimo_erro", models.TextField(blank=True)),
                ("ultima_tentativa_em", models.DateTimeField(blank=True, null=True)),
                ("enviado_em", models.DateTimeField(blank=True, null=True)),
                ("solicitacao_cg", models.CharField(blank=True, max_length=32)),
                ("titulo_cg", models.CharField(blank=True, max_length=32)),
                ("status_cg", models.CharField(blank=True, choices=[("AGUARDANDO_LANCAMENTO_MEGA", "Aguardando lançamento no Mega"), ("AGUARDANDO_VALIDACAO_APPROVO", "Lançado no Mega · aguardando Approvo"), ("AGUARDANDO_PAGAMENTO", "Aguardando pagamento"), ("PAGO", "Pago"), ("CANCELADO", "Cancelado")], db_index=True, max_length=40)),
                ("numero_mega", models.CharField(blank=True, max_length=100)),
                ("data_lancamento_mega", models.DateField(blank=True, null=True)),
                ("validado_approvo_em", models.DateTimeField(blank=True, null=True)),
                ("data_pagamento_cg", models.DateField(blank=True, null=True)),
                ("valor_pago_cg", models.DecimalField(blank=True, decimal_places=2, max_digits=18, null=True)),
                ("comprovante_pendente", models.BooleanField(default=False)),
                ("atualizado_cg_em", models.DateTimeField(blank=True, null=True)),
                ("criado_em", models.DateTimeField(auto_now_add=True)),
                ("atualizado_em", models.DateTimeField(auto_now=True)),
                ("titulo", models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, related_name="envio_controle_global", to="financeiro.titulopagar")),
            ],
            options={
                "verbose_name": "Envio ao Controle Global",
                "verbose_name_plural": "Envios ao Controle Global",
                "ordering": ("-criado_em", "-id"),
            },
        ),
    ]
