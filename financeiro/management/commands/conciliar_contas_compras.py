import csv
from collections import Counter

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from financeiro.management.commands._csv import celula_csv
from financeiro.services.conciliacao import SITUACOES, Decisao, conciliar, contas_sem_vinculo, diagnosticar

CABECALHO = (
    "tipo", "referencia", "pedidos", "obra", "fornecedor", "situacao_pedido", "valor_contratado", "valor_contas",
    "valor_pago", "contas", "diagnostico", "decisao", "detalhes",
)


class Command(BaseCommand):
    help = (
        "Diagnostica os pedidos anteriores à geração de contas na emissão. Só lê, a menos que --aplicar seja usado. "
        "Casos ambíguos nunca são conciliados em massa."
    )

    def add_arguments(self, parser):
        parser.add_argument("--pedido", action="append", default=[], help="Número do pedido. Pode ser repetido.")
        parser.add_argument("--obra", type=int, help="ID da obra.")
        parser.add_argument("--somente-pendentes", action="store_true", help="Omite contratações já no fluxo direto ou sem ação.")
        parser.add_argument("--saida", help="Arquivo CSV do relatório. Obrigatório com --aplicar.")
        parser.add_argument("--aplicar", action="store_true", help="Concilia as contratações aptas.")
        parser.add_argument(
            "--revisado", action="store_true",
            help="Com --aplicar e --pedido, aceita os casos marcados como REVISAR que já foram conferidos por uma pessoa.",
        )
        parser.add_argument("--confirmar-banco", help="Nome do banco de destino, exigido com --aplicar.")
        parser.add_argument("--usuario", help="Usuário responsável pela conciliação, exigido com --aplicar.")

    def handle(self, *args, **opcoes):
        usuario = self._validar(opcoes)
        analises = diagnosticar(numeros=opcoes["pedido"], obra=opcoes["obra"])
        if faltantes := set(opcoes["pedido"]) - {pedido.numero for analise in analises for pedido in analise.pedidos}:
            raise CommandError(f"Pedido não encontrado: {', '.join(sorted(faltantes))}.")
        soltas = [] if opcoes["pedido"] else list(contas_sem_vinculo(obra=opcoes["obra"]))
        self._relatorio(analises, soltas, opcoes)
        self._resumo(analises, soltas)
        if not opcoes["aplicar"]:
            self.stderr.write("Nenhum dado foi alterado. Use --aplicar para conciliar as contratações aptas.")
            return
        aceitas = {Decisao.APTO, Decisao.REVISAR} if opcoes["revisado"] else {Decisao.APTO}
        conciliadas = criadas = 0
        for analise in analises:
            if analise.decisao not in aceitas:
                continue
            try:
                contas = conciliar(analise, usuario=usuario, revisado=opcoes["revisado"])
            except (ValidationError, ValueError) as exc:
                mensagem = " ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
                self.stderr.write(f"Não conciliado: {mensagem}")
                continue
            conciliadas += 1
            criadas += len(contas)
            self.stderr.write(f"{analise.referencia}: {len(contas)} conta(s) nova(s).")
        self.stderr.write(f"Conciliação concluída: {conciliadas} contratação(ões), {criadas} conta(s) gerada(s) em conferência.")

    def _validar(self, opcoes):
        if not opcoes["aplicar"]:
            if opcoes["revisado"]:
                raise CommandError("--revisado só tem efeito com --aplicar.")
            return None
        banco = str(connection.settings_dict["NAME"])
        if opcoes["confirmar_banco"] != banco:
            raise CommandError(f"Confirme o destino com --confirmar-banco {banco}.")
        if not opcoes["saida"]:
            raise CommandError("Informe --saida para guardar o relatório anterior à conciliação.")
        if opcoes["revisado"] and not opcoes["pedido"]:
            raise CommandError("--revisado exige indicar cada pedido com --pedido.")
        usuario = get_user_model().objects.filter(username=opcoes["usuario"] or "", is_active=True).first()
        if usuario is None:
            raise CommandError("Informe em --usuario um usuário ativo, que ficará registrado no histórico.")
        return usuario

    def _relatorio(self, analises, soltas, opcoes):
        if opcoes["saida"]:
            with open(opcoes["saida"], "w", encoding="utf-8-sig", newline="") as destino:
                self._escrever(destino, analises, soltas, opcoes)
            self.stderr.write(f"Relatório gravado em {opcoes['saida']}.")
        else:
            self._escrever(self.stdout, analises, soltas, opcoes)

    def _escrever(self, destino, analises, soltas, opcoes):
        relatorio = csv.writer(destino, delimiter=";", lineterminator="\n")
        relatorio.writerow(CABECALHO)
        for analise in analises:
            if opcoes["somente_pendentes"] and analise.decisao == Decisao.SEM_ACAO:
                continue
            pedido = analise.pedidos[0]
            linha = (
                "CONTRATACAO", analise.referencia, " | ".join(p.numero for p in analise.pedidos), str(pedido.obra.nome),
                " | ".join(dict.fromkeys(p.fornecedor.nome_exibicao for p in analise.pedidos)),
                " | ".join(dict.fromkeys(p.get_status_display() for p in analise.pedidos)),
                f"{analise.contratado:.2f}", f"{analise.valor_contas:.2f}", f"{analise.valor_pago:.2f}",
                " | ".join(f"{c.numero} ({c.get_status_display()}, {c.valor_original:.2f})" for c in analise.contas),
                " | ".join(SITUACOES[codigo] for codigo in analise.situacoes), analise.decisao, " ".join(analise.detalhes),
            )
            relatorio.writerow(celula_csv(celula) for celula in linha)
        for conta in soltas:
            relatorio.writerow(celula_csv(celula) for celula in (
                "CONTA", conta.numero, "", conta.obra.nome if conta.obra_id else "", conta.beneficiario_exibicao,
                "", "", f"{conta.valor_original:.2f}", f"{conta.total_pago:.2f}", conta.get_status_display(),
                SITUACOES["SEM_VINCULO"], Decisao.REVISAR, conta.origem_detalhe,
            ))

    def _resumo(self, analises, soltas):
        situacoes = Counter(codigo for analise in analises for codigo in analise.situacoes)
        if soltas:
            situacoes["SEM_VINCULO"] = len(soltas)
        self.stderr.write("Resumo do diagnóstico")
        for codigo, rotulo in SITUACOES.items():
            self.stderr.write(f"  {situacoes[codigo]:>6}  {rotulo}")
        decisoes = Counter(analise.decisao for analise in analises)
        self.stderr.write("  " + " · ".join(f"{decisao}: {decisoes[decisao]}" for decisao in (
            Decisao.APTO, Decisao.REVISAR, Decisao.BLOQUEADO, Decisao.SEM_ACAO,
        )))
