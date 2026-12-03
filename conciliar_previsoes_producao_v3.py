import sys
import json
from pathlib import Path
from decimal import Decimal
import conciliar_previsoes_producao_v2 as base

from django.db import connection
from django.db.models import Q
from compras.models import RecebimentoPedido
from financeiro.models import (
    TituloPagar,
    LiberacaoFinanceiraPedido,
)

ALVOS = {
    517: (226, "1273.80", "2026-12-14"),
    513: (222, "1289.60", "2026-12-15"),
    463: (214, "4854.04", "2026-12-17"),
    462: (213, "932.00", "2026-12-21"),
    524: (233, "4249.95", "2026-12-27"),
    516: (225, "703.00", "2026-12-28"),
    526: (235, "7905.66", "2026-12-30"),
}

ARQUIVO = Path("conciliacao_v3_diagnostico.json")

if (
    connection.vendor != "mysql"
    or connection.settings_dict["NAME"]
    != "processosglobal$erpaltopadrao"
):
    raise SystemExit("Banco incorreto. Operacao abortada.")

base.CASOS.clear()
base.ANEXOS.clear()
base.VENCIMENTOS.clear()

def levantar_casos():
    dados = {}

    for tid, (pid, valor, vencimento) in ALVOS.items():
        try:
            t = TituloPagar.objects.get(
                pk=tid,
                numero=f"FIN-2026-{tid:05d}",
                pedido_id=pid,
                status="PREVISTA",
            )

            if t.valor_original != Decimal(valor):
                raise ValueError("Valor do titulo alterado.")

            if str(t.vencimento) != vencimento:
                raise ValueError("Vencimento alterado.")

            r = RecebimentoPedido.objects.get(
                pedido_id=pid
            )

            libs = list(
                LiberacaoFinanceiraPedido.objects.filter(
                    Q(pedido_id=pid)
                    | Q(recebimento_id=r.pk)
                    | Q(titulo_id=tid)
                    | Q(referencia=f"RECEBIMENTO:{r.pk}")
                ).order_by("pk")
            )

            if len(libs) > 1:
                raise ValueError(
                    "Mais de uma liberacao financeira."
                )

            nf = str(r.numero_nota_fiscal or "").strip()

            if not nf:
                raise ValueError("Nota fiscal nao informada.")

            lid = libs[0].pk if libs else None

            anexos = list(
                t.anexos.order_by("pk")
                .values_list("pk", flat=True)
            )

            dados[str(tid)] = {
                "caso": [pid, r.pk, lid, valor, nf],
                "anexos": anexos,
                "vencimento": vencimento,
            }

            print(
                f"LOCALIZADO {t.numero} | "
                f"Recebimento: {r.pk} | "
                f"NF: {nf} | Liberacao: {lid} | "
                f"Anexos: {anexos}"
            )

            fiscal, comercial, detalhes = (
                base._conferir_recebimento(r, t.pedido)
            )

            if fiscal:
                print("  PENDENCIAS FISCAIS:", fiscal)

            if comercial:
                print("  DIVERGENCIAS COMERCIAIS:", comercial)

        except Exception as erro:
            print(f"BLOQUEADO {tid}: {erro}")
            dados.pop(str(tid), None)

    return dados


if "--aplicar" not in sys.argv:
    print("===== DIAGNOSTICO DOS SETE TITULOS =====")

    dados = levantar_casos()

    ARQUIVO.write_text(
        json.dumps(dados, indent=2),
        encoding="utf-8",
    )

else:
    if "--ids" not in sys.argv:
        raise SystemExit(
            "Informe explicitamente os IDs elegiveis."
        )

    if not ARQUIVO.exists():
        raise SystemExit("Execute o diagnostico primeiro.")

    dados = json.loads(
        ARQUIVO.read_text(encoding="utf-8")
    )


for chave, registro in dados.items():
    tid = int(chave)

    if tid not in ALVOS:
        raise SystemExit("Titulo fora da selecao autorizada.")

    pid, valor, vencimento = ALVOS[tid]
    caso = registro["caso"]

    if (
        caso[0] != pid
        or caso[3] != valor
        or registro["vencimento"] != vencimento
    ):
        raise SystemExit("Diagnostico inconsistente.")

    base.CASOS[tid] = tuple(caso)
    base.ANEXOS[tid] = tuple(registro["anexos"])
    base.VENCIMENTOS[tid] = vencimento

if not base.CASOS:
    raise SystemExit("Nenhum caso localizado.")

print("\n===== VALIDACAO PARA APROVACAO =====")
base.main()
