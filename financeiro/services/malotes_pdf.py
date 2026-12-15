"""Programação de pagamentos do malote em PDF, agrupada por obra."""
from decimal import Decimal
from io import BytesIO
from itertools import groupby
from xml.sax.saxutils import escape

from django.utils import timezone
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from compras.services.pdf_empresa import cabecalho_empresa

MARROM, LINHA, FUNDO = colors.HexColor("#453330"), colors.HexColor("#DED7C8"), colors.HexColor("#F8F4ED")
ALERTA = colors.HexColor("#973E36")
LARGURA_MM = 273


def moeda(valor):
    return f"R$ {valor:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _dados_pagamento(item):
    if item.forma_pagamento == "PIX":
        return f"PIX: {item.beneficiario_pix or 'não informado'}"
    partes = [
        f"{rotulo} {valor}".strip() for rotulo, valor in (
            ("", item.beneficiario_banco), ("Ag.", item.beneficiario_agencia),
            ("C/C", item.beneficiario_conta_corrente), ("Op.", item.beneficiario_operacao),
        ) if valor
    ]
    return " · ".join(partes) or "—"


def gerar_pdf_malote(relatorio, itens, *, obra=None):
    normal = ParagraphStyle("Normal", fontName="Helvetica", fontSize=7.5, leading=9.5, textColor=MARROM)
    direita = ParagraphStyle("Direita", parent=normal, alignment=2)
    cabecalho = ParagraphStyle("Cabecalho", parent=normal, fontName="Helvetica-Bold", textColor=colors.white)
    cabecalho_direita = ParagraphStyle("CabecalhoDireita", parent=cabecalho, alignment=2)
    titulo = ParagraphStyle("Titulo", parent=normal, fontName="Helvetica-Bold", fontSize=14, leading=18)
    grupo = ParagraphStyle("Grupo", parent=normal, fontName="Helvetica-Bold", fontSize=9.5, leading=12)
    riscado = ParagraphStyle("Invalidado", parent=normal, textColor=ALERTA)

    vigentes = [item for item in itens if not item.invalidado_em]
    total = sum((item.valor for item in vigentes), Decimal("0"))
    vencimentos = sorted(item.vencimento for item in vigentes if item.vencimento)
    emissor = relatorio.emitido_por
    partes = [
        f"Emitido em {timezone.localtime(relatorio.emitido_em):%d/%m/%Y %H:%M}",
        f"por {escape(emissor.get_full_name() or emissor.get_username())}" if emissor else "",
        f"{len(vigentes)} pagamento(s)",
        f"Vencimentos de {vencimentos[0]:%d/%m/%Y} a {vencimentos[-1]:%d/%m/%Y}" if vencimentos else "",
        f"Somente a obra {escape(obra)}" if obra else "",
    ]
    elementos = [
        *cabecalho_empresa(LARGURA_MM),
        Paragraph(f"Malote de pagamento {escape(relatorio.numero)}", titulo),
        Paragraph(" · ".join(parte for parte in partes if parte), normal), Spacer(1, 4 * mm),
    ]
    larguras = [largura * mm for largura in (25, 62, 30, 22, 24, 78, 32)]
    for nome, lista in groupby(sorted(itens, key=lambda i: (i.obra_nome, i.vencimento is None, i.vencimento, i.pk)), key=lambda i: i.obra_nome):
        linhas = [[
            *(Paragraph(texto, cabecalho) for texto in ("Conta", "Fornecedor", "Documento / parcela", "Vencimento", "Forma", "Dados para pagamento")),
            Paragraph("Valor", cabecalho_direita),
        ]]
        subtotal = Decimal("0")
        for item in lista:
            estilo = riscado if item.invalidado_em else normal
            conta = escape(item.conta_numero) + (f"<br/>{escape(item.pedido_numero)}" if item.pedido_numero else "")
            if item.invalidado_em:
                conta += "<br/><b>INVALIDADO: NÃO PAGAR</b>"
            else:
                subtotal += item.valor
            linhas.append([
                Paragraph(conta, estilo),
                Paragraph(escape(item.beneficiario_nome) + (f"<br/>{escape(item.beneficiario_documento)}" if item.beneficiario_documento else ""), estilo),
                Paragraph(f"{escape(item.documento_numero or 'Sem número')}<br/>{escape(item.parcela or 'Única')}", estilo),
                Paragraph(f"{item.vencimento:%d/%m/%Y}" if item.vencimento else "—", estilo),
                Paragraph(escape(item.forma_pagamento), estilo), Paragraph(escape(_dados_pagamento(item)), estilo),
                Paragraph(moeda(item.valor), direita),
            ])
        linhas.append(["", "", "", "", "", Paragraph("<b>Subtotal da obra</b>", direita), Paragraph(f"<b>{moeda(subtotal)}</b>", direita)])
        tabela = Table(linhas, colWidths=larguras, repeatRows=1)
        tabela.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), MARROM), ("LINEBELOW", (0, 1), (-1, -2), 0.4, LINHA),
            ("BACKGROUND", (0, -1), (-1, -1), FUNDO), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        elementos += [Paragraph(escape(nome or "Sem obra vinculada"), grupo), Spacer(1, 1.5 * mm), tabela, Spacer(1, 5 * mm)]
    elementos.append(Paragraph(f"Total do malote: {moeda(total)}", ParagraphStyle("Total", parent=titulo, alignment=2)))

    def rodape(canvas, documento):
        canvas.saveState()
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(MARROM)
        canvas.drawString(12 * mm, 8 * mm, f"{relatorio.numero} · A emissão do malote não confirma o pagamento.")
        canvas.drawRightString(landscape(A4)[0] - 12 * mm, 8 * mm, f"Página {documento.page}")
        canvas.restoreState()

    buffer = BytesIO()
    SimpleDocTemplate(
        buffer, pagesize=landscape(A4), leftMargin=12 * mm, rightMargin=12 * mm, topMargin=12 * mm, bottomMargin=14 * mm,
        title=f"Malote {relatorio.numero}",
    ).build(elementos, onFirstPage=rodape, onLaterPages=rodape)
    return buffer.getvalue()
