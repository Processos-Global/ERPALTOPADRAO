import os
import sys
import inspect
import textwrap
from collections import defaultdict
from decimal import Decimal
from urllib.parse import urlsplit

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django
django.setup()

from django.db import connection, transaction
from django.contrib.auth import get_user_model
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory
from django.urls import resolve

from financeiro.models import (
    TituloPagar,
    RelatorioPagamento,
    Pagamento,
)

from financeiro.views import relatorios
from financeiro.services.permissoes import possui_acao_financeiro

APLICAR = "--aplicar" in sys.argv

if (
    connection.vendor != "mysql"
    or connection.settings_dict["NAME"]
    != "processosglobal$erpaltopadrao"
):
    raise SystemExit("Banco incorreto.")

usuario = get_user_model().objects.get(
    username="lucas.producao@globalengenharia.eng.br",
    is_active=True,
    is_superuser=True,
)

if not possui_acao_financeiro(usuario, "PAGAR"):
    raise SystemExit("Usuario sem permissao de emissao.")

def selecionar():
    resultado = []

    for a in relatorios._aprovacoes_disponiveis(
        None, None, obra_ids=[]
    ):
        t = a.titulo

        if t.status != TituloPagar.Status.APROVADO:
            continue

        if t.itens_relatorio_pagamento.exists():
            continue

        if t.esta_pago:
            continue

        if Pagamento.objects.filter(titulo=t).exists():
            continue

        if a.ciclo != t.ciclo_aprovacao:
            continue

        resultado.append(a)

    return resultado

aprovacoes = selecionar()

if not aprovacoes:
    raise SystemExit("Nenhum pagamento disponivel.")

resumo = defaultdict(lambda: [0, Decimal("0")])
total = Decimal("0")

for a in aprovacoes:
    t = a.titulo
    valor = relatorios._dados_item(a)["valor"]
    obra = str(t.obra or "SEM OBRA")

    resumo[obra][0] += 1
    resumo[obra][1] += valor
    total += valor

    print(
        t.numero,
        "|", obra,
        "| R$", valor,
        "|", t.meio_pagamento or "SEM MEIO",
    )

print("\n===== RESUMO POR OBRA =====")

for obra, (quantidade, valor) in sorted(resumo.items()):
    print(f"{obra}: {quantidade} pagamentos | R$ {valor}")

print("\nQUANTIDADE:", len(aprovacoes))
print("TOTAL: R$", total)

meios_validos = dict(
    TituloPagar._meta.get_field("meio_pagamento").choices
)

pendencias = []

for a in aprovacoes:
    t = a.titulo

    if not t.meio_pagamento or t.meio_pagamento not in meios_validos:
        pendencias.append(
            f"{t.numero}: meio de pagamento nao definido"
        )

    if t.meio_pagamento == "PIX" and not (
        t.beneficiario_pix
        or (t.fornecedor_id and t.fornecedor.pix)
    ):
        pendencias.append(
            f"{t.numero}: chave PIX nao cadastrada"
        )

if pendencias:
    print("\n===== PENDENCIAS =====")
    for p in pendencias:
        print(p)
    raise SystemExit("Emissao bloqueada. Nenhum malote gerado.")

if not APLICAR:
    print("\nMODO DIAGNOSTICO.")
    print("Nenhum registro alterado.")
    raise SystemExit(0)

ids = {a.pk for a in aprovacoes}
titulos_ids = {a.titulo_id for a in aprovacoes}

print("\nSera emitido UM UNICO MALOTE GERAL.")

if input("Digite GERAR MALOTE GERAL para confirmar: ") != "GERAR MALOTE GERAL":
    raise SystemExit("Operacao cancelada.")

# Reutiliza a funcao oficial, retirando somente
# a restricao de obras diferentes, em memoria.

funcao = inspect.unwrap(
    relatorios.relatorio_pagamento_emitir
)

codigo = textwrap.dedent(inspect.getsource(funcao))

trava = (
    '    if len({aprovacao.titulo.obra_id for aprovacao in aprovacoes}) != 1:\n'
    '        messages.error(request, "Selecione pagamentos da mesma obra. Emita as obrigacoes sem obra em um malote proprio.")\n'
)

linhas = codigo.splitlines(keepends=True)

inicio = next(
    (
        i for i, linha in enumerate(linhas)
        if linha.strip() ==
        "if len({aprovacao.titulo.obra_id for aprovacao in aprovacoes}) != 1:"
    ),
    None,
)

if inicio is None:
    raise SystemExit("Trava original nao localizada.")

if (
    not linhas[inicio + 1].strip().startswith("messages.error(")
    or not linhas[inicio + 2].strip().startswith("return redirect(")
):
    raise SystemExit("Estrutura da funcao mudou. Abortado.")

del linhas[inicio:inicio + 3]

codigo = "".join(linhas)

ambiente = dict(vars(relatorios))
exec(compile(codigo, "<malote_geral>", "exec"), ambiente)

emitir = ambiente["relatorio_pagamento_emitir"]

with transaction.atomic():

    list(
        TituloPagar.objects.select_for_update()
        .filter(pk__in=titulos_ids)
        .order_by("pk")
    )

    atuais = selecionar()

    if {a.pk for a in atuais} != ids:
        raise RuntimeError(
            "A selecao mudou. Execute novamente."
        )

    total_atual = sum(
        (relatorios._dados_item(a)["valor"] for a in atuais),
        Decimal("0"),
    )

    if total_atual != total:
        raise RuntimeError("Valores alterados. Abortado.")

    dados = {
        "aprovacoes": [str(a.pk) for a in atuais],
    }

    for a in atuais:
        dados[f"meio_{a.pk}"] = a.titulo.meio_pagamento

    request = RequestFactory().post(
        "/financeiro/relatorios/emitir/",
        data=dados,
    )

    request.user = usuario
    request.session = {}
    request._messages = FallbackStorage(request)

    resposta = emitir(request)

    for mensagem in request._messages:
        print(str(mensagem))

    destino = resolve(
        urlsplit(resposta.url).path
    )

    if destino.url_name != "relatorio_pagamento_excel":
        raise RuntimeError(
            "Emissao rejeitada pelas validacoes oficiais."
        )

    malote = RelatorioPagamento.objects.get(
        pk=destino.kwargs["pk"]
    )

    if set(malote.itens.values_list(
        "titulo_id", flat=True
    )) != titulos_ids:
        raise RuntimeError("Itens inconsistentes.")

    if malote.quantidade_itens != len(ids):
        raise RuntimeError("Quantidade inconsistente.")

    if malote.valor_total != total:
        raise RuntimeError("Total inconsistente.")

print("\n===== MALOTE GERADO COM SUCESSO =====")
print("MALOTE:", malote.numero)
print("ID:", malote.pk)
print("PAGAMENTOS:", malote.quantidade_itens)
print("VALOR TOTAL: R$", malote.valor_total)
print("Nenhum pagamento efetivado.")
