"""Interpretação conservadora das condições comerciais de pagamento.

Só transforma em parcelas o que o texto afirma sem ambiguidade. Nos demais casos
devolve uma parcela única e o motivo, para que o Financeiro trate a pendência
sem perder a obrigação contratada.
"""
import re
import unicodedata
from dataclasses import dataclass, field
from decimal import Decimal

from .valores import CENTAVO, quantizar_moeda

LIMITE_PARCELAS = 120


@dataclass(frozen=True)
class ParcelaCondicao:
    percentual: Decimal | None = None
    valor: Decimal | None = None
    dias: int | None = None
    descricao: str = ""


@dataclass(frozen=True)
class CondicaoInterpretada:
    parcelas: list[ParcelaCondicao] = field(default_factory=list)
    segura: bool = True
    motivo: str = ""

    @property
    def quantidade(self):
        return max(len(self.parcelas), 1)


def _normalizar(texto):
    sem_acento = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", sem_acento).strip().lower()


def _numero(texto):
    return Decimal(texto.replace(".", "").replace(",", ".")) if "," in texto else Decimal(texto)


def _unica(dias=None):
    return CondicaoInterpretada([ParcelaCondicao(dias=dias, descricao="Pagamento único")])


def _duvidosa(motivo):
    return CondicaoInterpretada([ParcelaCondicao(descricao="Pagamento único")], False, motivo)


def _iguais(quantidade):
    if not 1 <= quantidade <= LIMITE_PARCELAS:
        return _duvidosa("A quantidade de parcelas da condição de pagamento é inválida.")
    if quantidade == 1:
        return _unica()
    return CondicaoInterpretada([
        ParcelaCondicao(descricao=f"Parcela {ordem}/{quantidade}") for ordem in range(1, quantidade + 1)
    ])


def interpretar_condicao(condicao):
    texto = _normalizar(condicao)
    if not texto:
        return _duvidosa("A condição de pagamento não foi informada em Compras.")
    if texto in {"a vista", "avista", "pagamento unico", "parcela unica", "pagamento a vista"}:
        return _unica()

    if casou := re.fullmatch(r"(?:em )?(\d{1,3}) ?(?:dias?|ddl|dd)", texto):
        return _unica(int(casou[1]))
    if casou := re.fullmatch(r"(?:parcelado )?(?:em )?(\d{1,3}) ?(?:x|vezes|parcelas)(?: iguais| sem juros)*", texto):
        return _iguais(int(casou[1]))

    if re.fullmatch(r"\d{1,3}(?: ?/ ?\d{1,3})+ ?(?:dias?|ddl|dd)?", texto):
        dias = [int(valor) for valor in re.findall(r"\d+", texto)]
        explicito = bool(re.search(r"[a-z]", texto))
        if any(atual <= anterior for anterior, atual in zip(dias, dias[1:])) or (not explicito and sum(dias) == 100):
            return _duvidosa("Os prazos da condição de pagamento não puderam ser interpretados com segurança.")
        total = len(dias)
        return CondicaoInterpretada([
            ParcelaCondicao(dias=prazo, descricao=f"Parcela {ordem}/{total}") for ordem, prazo in enumerate(dias, start=1)
        ])

    return _entrada_e_parcelas(texto) or _percentuais(condicao) or _duvidosa(
        "A condição de pagamento não pôde ser interpretada com segurança. Confira o parcelamento contratado."
    )


def _entrada_e_parcelas(texto):
    numero = r"(\d+(?:[.,]\d+)*)"
    restante = r" ?(?:\+|e|mais) ?(?:saldo em )?(\d{1,3}) ?(?:x|vezes|parcelas)(?: iguais)?"
    percentual = re.fullmatch(rf"(?:entrada (?:de )?{numero} ?%|{numero} ?% (?:de )?entrada){restante}", texto)
    if percentual:
        entrada = _numero(percentual[1] or percentual[2])
        quantidade = int(percentual[3])
        if not (0 < entrada < 100 and 1 <= quantidade < LIMITE_PARCELAS):
            return None
        return _com_entrada(ParcelaCondicao(percentual=entrada, descricao="Entrada"), quantidade)
    monetario = re.fullmatch(rf"(?:entrada (?:de )?r\$ ?{numero}|r\$ ?{numero} (?:de )?entrada){restante}", texto)
    if monetario:
        bruto = monetario[1] or monetario[2]
        entrada = _numero(bruto) if "," in bruto else Decimal(bruto.replace(".", ""))
        quantidade = int(monetario[3])
        if not (entrada > 0 and 1 <= quantidade < LIMITE_PARCELAS):
            return None
        return _com_entrada(ParcelaCondicao(valor=quantizar_moeda(entrada), descricao="Entrada"), quantidade)
    return None


def _com_entrada(entrada, quantidade):
    return CondicaoInterpretada([entrada] + [
        ParcelaCondicao(descricao=f"Parcela {ordem}/{quantidade} após a entrada") for ordem in range(1, quantidade + 1)
    ])


def _percentuais(condicao):
    trechos = [trecho.strip(" .;-–") for trecho in re.split(r"[,;\n+]|\s+e\s+(?=\d)", condicao or "") if trecho.strip(" .;-–")]
    parcelas = []
    for trecho in trechos:
        encontrados = re.findall(r"(\d+(?:[.,]\d+)?)\s*%", trecho)
        if len(encontrados) != 1:
            return None
        parcelas.append(ParcelaCondicao(percentual=Decimal(encontrados[0].replace(",", ".")), descricao=trecho[:255]))
    if len(parcelas) < 2 or sum(parcela.percentual for parcela in parcelas) != 100:
        return None
    return CondicaoInterpretada(parcelas)


def dividir_igualmente(total, quantidade):
    """Divide preservando os centavos; o resíduo fica nas últimas parcelas."""
    centavos = int(quantizar_moeda(total) / CENTAVO)
    quantidade = max(int(quantidade or 1), 1)
    base, resto = divmod(centavos, quantidade)
    return [base * CENTAVO] * (quantidade - resto) + [(base + 1) * CENTAVO] * resto


def valores_da_condicao(total, interpretada):
    """Valor de cada parcela; a soma corresponde exatamente ao total contratado."""
    total = quantizar_moeda(total)
    parcelas = interpretada.parcelas or [ParcelaCondicao()]
    fixos = [
        parcela.valor if parcela.valor is not None
        else quantizar_moeda(total * parcela.percentual / 100) if parcela.percentual is not None
        else None
        for parcela in parcelas
    ]
    livres = sum(valor is None for valor in fixos)
    saldo = total - sum((valor for valor in fixos if valor is not None), Decimal("0"))
    if livres:
        divididos = iter(dividir_igualmente(max(saldo, Decimal("0")), livres))
        return [next(divididos) if valor is None else valor for valor in fixos]
    fixos[-1] += saldo
    return fixos
