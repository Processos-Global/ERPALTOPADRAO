from django.db import migrations, models
from django.db.models import Q


def classificar_falhas_anteriores(apps, schema_editor):
    """Falhas de rede, respostas ilegíveis e erros internos não provam que a conta deixou de ser criada lá."""
    apps.get_model("financeiro", "EnvioControleGlobal").objects.using(schema_editor.connection.alias).filter(
        Q(ultimo_erro__startswith="Controle Global indisponível") | Q(ultimo_erro__startswith="HTTP 5")
        | Q(ultimo_erro__startswith="Resposta inválida") | Q(ultimo_erro__startswith="Expecting value")
        | Q(ultimo_erro__startswith="A conta não está mais aprovada"),
        situacao="ERRO",
    ).update(resultado_incerto=True)


class Migration(migrations.Migration):

    dependencies = [
        ("financeiro", "0020_conferencia_contas_de_compras"),
    ]

    operations = [
        migrations.AddField(
            model_name="enviocontroleglobal",
            name="resultado_incerto",
            field=models.BooleanField(
                default=False,
                help_text="A última tentativa não teve resposta conclusiva: a conta pode existir no Controle Global.",
            ),
        ),
        migrations.RunPython(classificar_falhas_anteriores, migrations.RunPython.noop),
    ]
