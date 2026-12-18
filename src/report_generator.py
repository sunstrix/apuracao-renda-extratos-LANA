"""
Geração de artefatos de saída — Apuração de Renda v3.0
=======================================================
generate_report(): PDF HÍBRIDO — Capa Escura Premium (Página 1) + Páginas Internas Claras Executivas (Páginas 2+)
generate_excel(): .xlsx com 3 abas (openpyxl)
generate_csv(): .csv (utf-8-sig, separador ';' para Excel pt-BR)

Rastreabilidade: revisão manual (*), extração IA ([IA]), regras de exclusão detalhadas.
Blindagem: _to_decimal(), format_currency() com non-breaking space, 1 transação por linha (splitByRow=0).
Compatibilidade: mantém 100% da lógica de negócio existente.
"""
import io
import csv
import logging
from collections import defaultdict
from datetime import datetime, date
from decimal import Decimal, InvalidOperation
from typing import Dict, List, Any, Optional, Tuple
from xml.sax.saxutils import escape

from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.lib.units import cm, mm
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle,
    PageTemplate, Frame, BaseDocTemplate, NextPageTemplate, KeepTogether
)
from reportlab.pdfgen import canvas
from reportlab.lib.colors import HexColor

logger = logging.getLogger(__name__)

# =============================================================================
# CORES & CONSTANTES — Paleta Dark Cover + Light Interior
# =============================================================================
# Dark Cover (Página 1)
COVER_BG = HexColor("#0B0920")           # Indigo profundo
COVER_ACCENT_VIOLET = HexColor("#7C3AED")
COVER_ACCENT_CYAN = HexColor("#38BDF8")
COVER_ACCENT_SILVER = HexColor("#CBD5E1")
COVER_CARD_BG = HexColor("#161233")      # Bloco elevado na capa
COVER_CARD_BORDER = HexColor("#4C4580")  # Borda cromada
COVER_TEXT_WHITE = HexColor("#FFFFFF")
COVER_TEXT_MUTED = HexColor("#94A3B8")

# Light Interior (Páginas 2+)
INTERIOR_BG = HexColor("#FFFFFF")
INTERIOR_HEADER_BG = HexColor("#1E1B4B")  # Indigo escuro para cabeçalho
INTERIOR_HEADER_ACCENT = HexColor("#7C3AED")
INTERIOR_TEXT_DARK = HexColor("#1E293B")
INTERIOR_TEXT_MUTED = HexColor("#64748B")
INTERIOR_ZEBRA = HexColor("#F8FAFC")
INTERIOR_GRID = HexColor("#E2E8F0")
INTERIOR_TABLE_HEADER_BG = HexColor("#1E1B4B")
INTERIOR_TABLE_HEADER_TEXT = HexColor("#FFFFFF")

# Compartilhadas
PRIMARY_VIOLET = HexColor("#7C3AED")
PRIMARY_INDIGO = HexColor("#4F46E5")
CREDIT_GREEN = HexColor("#10B981")
REVIEW_AMBER = HexColor("#F59E0B")
DEBIT_RED = HexColor("#F43F5E")
INFO_CYAN = HexColor("#38BDF8")

AUTORIA_CREDITO = "Desenvolvido por Lana Gleizi Vieira Paes"

NOTA_CONFIRMACAO_MANUAL = (
    "Lançamentos marcados com * (asterisco) tiveram o sinal confirmado manualmente pelo operador"
)
NOTA_EXTRACAO_IA = (
    "Lançamentos marcados com [IA] (PDF) / 🤖 (Excel/CSV) foram extraídos "
    "via IA (Gemini) e validados contra os somatórios impressos pelo banco"
)

# =============================================================================
# BUG 3 FIX: Blindagem Decimal
# =============================================================================
def _to_decimal(value) -> Decimal:
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        logger.warning("Falha ao converter %r para Decimal, usando 0.00", value)
        return Decimal('0.00')

def format_currency(value) -> str:
    """R$ pt-BR com non-breaking space (\u00a0) para evitar quebra -R$ / 20,00 no PDF."""
    v = _to_decimal(value)
    sign = '-' if v < 0 else ''
    abs_v = abs(v)
    formatted = f"{abs_v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{sign}R$\u00a0{formatted}"

def format_date(date_obj) -> str:
    if isinstance(date_obj, str):
        return date_obj
    return date_obj.strftime("%d/%m/%Y")

def _is_manual(tx) -> bool:
    return bool(getattr(tx, "manually_confirmed", False))

def _is_gemini(tx) -> bool:
    return getattr(tx, "extraction_source", "") == "gemini"

def _review_summary(metrics: Dict[str, Any]) -> Optional[Tuple[int, int]]:
    revisao = metrics.get("revisao_manual")
    if not revisao:
        return None
    return (len(revisao.get("incluidas", [])), len(revisao.get("excluidas", [])))

def _canary_negative_valid(tx) -> None:
    if _to_decimal(tx.amount) < 0:
        logger.error(
            "INCONSISTÊNCIA: entrada válida com valor negativo "
            "(%s | %s | %s | %s). Regressão suspeita.",
            getattr(tx, "date", "?"), tx.description, tx.amount,
            getattr(tx, "source_file", "") or "PDF"
        )

# =============================================================================
# ESTILOS DE CÉLULA — Interior Light
# =============================================================================
def _build_cell_styles() -> Dict[str, ParagraphStyle]:
    base = getSampleStyleSheet()
    cell = ParagraphStyle("Cell", parent=base["Normal"], fontName="Helvetica",
                          fontSize=7.5, leading=9.5, textColor=INTERIOR_TEXT_DARK,
                          wordWrap='CJK', splitLongWords=True)
    return {
        "cell_l": cell,
        "cell_c": ParagraphStyle("CellC", parent=cell, alignment=TA_CENTER),
        "cell_r": ParagraphStyle("CellR", parent=cell, alignment=TA_RIGHT),
        "head_l": ParagraphStyle("HeadL", parent=cell, fontName="Helvetica-Bold",
                                 fontSize=8, textColor=INTERIOR_TABLE_HEADER_TEXT, alignment=TA_LEFT),
        "head_c": ParagraphStyle("HeadC", parent=cell, fontName="Helvetica-Bold",
                                 fontSize=8, textColor=INTERIOR_TABLE_HEADER_TEXT, alignment=TA_CENTER),
        "head_r": ParagraphStyle("HeadR", parent=cell, fontName="Helvetica-Bold",
                                 fontSize=8, textColor=INTERIOR_TABLE_HEADER_TEXT, alignment=TA_RIGHT),
        "tot_c": ParagraphStyle("TotC", parent=cell, fontName="Helvetica-Bold", alignment=TA_CENTER),
        "tot_r": ParagraphStyle("TotR", parent=cell, fontName="Helvetica-Bold", alignment=TA_RIGHT),
        "note": ParagraphStyle("Note", parent=base["Normal"], fontSize=8, textColor=INTERIOR_TEXT_MUTED),
        "autoria": ParagraphStyle("Autoria", parent=base["Normal"],
            fontSize=8.5, textColor=INTERIOR_TEXT_MUTED, alignment=TA_CENTER,
            fontName="Helvetica-Oblique", spaceBefore=6),
        # Estilos para Capa
        "cover_title": ParagraphStyle("CoverTitle", parent=base["Heading1"],
            fontName="Helvetica-Bold", fontSize=22, leading=28,
            textColor=COVER_TEXT_WHITE, alignment=TA_CENTER, spaceAfter=6),
        "cover_subtitle": ParagraphStyle("CoverSubtitle", parent=base["Normal"],
            fontName="Helvetica", fontSize=11, leading=15,
            textColor=COVER_TEXT_MUTED, alignment=TA_CENTER, spaceAfter=4),
        "cover_kpi_label": ParagraphStyle("CoverKpiLabel", parent=base["Normal"],
            fontName="Helvetica", fontSize=9, leading=12,
            textColor=COVER_TEXT_MUTED, alignment=TA_CENTER),
        "cover_kpi_value": ParagraphStyle("CoverKpiValue", parent=base["Normal"],
            fontName="Helvetica-Bold", fontSize=18, leading=22,
            textColor=COVER_TEXT_WHITE, alignment=TA_CENTER),
    }

def _zebra_interior(style_cmds: List, nrows: int, first_data_row: int = 1):
    for i in range(first_data_row, nrows):
        style_cmds.append(("BACKGROUND", (0, i), (-1, i),
                           INTERIOR_ZEBRA if i % 2 == 0 else INTERIOR_BG))
    style_cmds += [
        ("GRID", (0, 0), (-1, -1), 0.5, INTERIOR_GRID),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
    ]
    return style_cmds

def _zebra_cover(style_cmds: List, nrows: int, first_data_row: int = 1):
    for i in range(first_data_row, nrows):
        style_cmds.append(("BACKGROUND", (0, i), (-1, i),
                           COVER_CARD_BG if i % 2 == 0 else HexColor("#120F2E")))
    style_cmds += [
        ("GRID", (0, 0), (-1, -1), 0.5, COVER_CARD_BORDER),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
    ]
    return style_cmds

# =============================================================================
# DOCUMENTO CUSTOMIZADO — Dois PageTemplates (Cover + Interior)
# =============================================================================
class HybridReportDoc(BaseDocTemplate):
    """
    PDF Híbrido: Página 1 = Capa Escura (template 'cover'), Páginas 2+ = Interior Claro (template 'interior').
    Cabeçalho/rodapé apenas no interior.
    """
    def __init__(self, filename, holder_name, **kwargs):
        super().__init__(filename, **kwargs)
        self.holder_name = holder_name or "Não informado"
        self.total_pages = 0

        # Frame da Capa (ocupa toda a página, margens generosas)
        cover_frame = Frame(
            2.5 * cm, 2.5 * cm,
            A4[0] - 5 * cm, A4[1] - 5 * cm,
            id='cover_frame'
        )
        cover_template = PageTemplate(
            id='cover',
            frames=[cover_frame],
            onPage=self._draw_cover_background
        )

        # Frame do Interior (com espaço para header/footer)
        interior_frame = Frame(
            2 * cm, 2.5 * cm,
            A4[0] - 4 * cm, A4[1] - 5 * cm,
            id='interior_frame'
        )
        interior_template = PageTemplate(
            id='interior',
            frames=[interior_frame],
            onPage=self._draw_interior_header_footer
        )

        self.addPageTemplates([cover_template, interior_template])

    # ---------- Capa: fundo indigo + barras metálicas ----------
    def _draw_cover_background(self, c: canvas.Canvas, doc):
        c.saveState()
        # Fundo sólido indigo
        c.setFillColor(COVER_BG)
        c.rect(0, 0, A4[0], A4[1], fill=1, stroke=0)

        # Barras metálicas decorativas (topo)
        # Barra violeta
        c.setFillColor(COVER_ACCENT_VIOLET)
        c.rect(0, A4[1] - 4*mm, A4[0] * 0.35, 4*mm, fill=1, stroke=0)
        # Barra ciano
        c.setFillColor(COVER_ACCENT_CYAN)
        c.rect(A4[0] * 0.35, A4[1] - 4*mm, A4[0] * 0.30, 4*mm, fill=1, stroke=0)
        # Barra prata
        c.setFillColor(COVER_ACCENT_SILVER)
        c.rect(A4[0] * 0.65, A4[1] - 4*mm, A4[0] * 0.35, 4*mm, fill=1, stroke=0)

        # Filete fino superior (simula gradiente)
        c.setStrokeColor(COVER_ACCENT_VIOLET)
        c.setLineWidth(0.5)
        c.line(2.5*cm, A4[1] - 4.5*mm, A4[0] - 2.5*cm, A4[1] - 4.5*mm)

        # Rodapé discreto na capa
        c.setFont("Helvetica-Oblique", 7.5)
        c.setFillColor(COVER_TEXT_MUTED)
        c.drawCentredString(A4[0] / 2, 1.5 * cm, AUTORIA_CREDITO)

        c.restoreState()

    # ---------- Interior: header + footer executivos ----------
    def _draw_interior_header_footer(self, c: canvas.Canvas, doc):
        c.saveState()
        page_num = c.getPageNumber()

        # Header
        c.setFillColor(INTERIOR_HEADER_BG)
        c.rect(0, A4[1] - 1.8*cm, A4[0], 1.8*cm, fill=1, stroke=0)
        # Filete violeta no header
        c.setFillColor(INTERIOR_HEADER_ACCENT)
        c.rect(0, A4[1] - 1.8*cm, A4[0], 1.5*mm, fill=1, stroke=0)

        c.setFont("Helvetica-Bold", 9)
        c.setFillColor(INTERIOR_TABLE_HEADER_TEXT)
        header_text = f"Relatório Consolidado de Apuração de Renda — {self.holder_name}"
        c.drawCentredString(A4[0] / 2, A4[1] - 1.2*cm, header_text)

        c.setFont("Helvetica", 7.5)
        c.setFillColor(INTERIOR_TEXT_MUTED)
        c.drawCentredString(A4[0] / 2, A4[1] - 1.55*cm,
            f"Gerado em {datetime.now().strftime('%d/%m/%Y %H:%M')}  |  Página {page_num}")

        # Footer
        c.setStrokeColor(INTERIOR_GRID)
        c.setLineWidth(0.5)
        c.line(2*cm, 2*cm, A4[0] - 2*cm, 2*cm)

        c.setFont("Helvetica", 7.5)
        c.setFillColor(INTERIOR_TEXT_MUTED)
        c.drawCentredString(A4[0] / 2, 1.3*cm, f"Página {page_num}")

        c.restoreState()

    def afterPage(self):
        self.total_pages = self.page

# =============================================================================
# GERAÇÃO DO RELATÓRIO PDF HÍBRIDO
# =============================================================================
def generate_report(metrics: Dict[str, Any], holder_name: str,
                    institutions: List[str]) -> io.BytesIO:
    """
    Gera PDF Híbrido:
    - Página 1 (template 'cover'): Capa escura premium
    - Páginas 2+ (template 'interior'): Interior claro executivo
    """
    buffer = io.BytesIO()
    doc = HybridReportDoc(
        buffer,
        holder_name=holder_name,
        pagesize=A4,
        rightMargin=2 * cm,
        leftMargin=2 * cm,
        topMargin=2.5 * cm,
        bottomMargin=2.5 * cm,
        title="Relatório Consolidado de Apuração de Renda",
    )

    S = _build_cell_styles()
    story = []

    # ============================================================
    # PÁGINA 1 — CAPA ESCURA PREMIUM
    # ============================================================
    # Espaço superior para centralizar verticalmente
    story.append(Spacer(1, 3.5 * cm))

    # Título Monumental
    story.append(Paragraph("Relatório Executivo de<br/>Apuração de Renda", S["cover_title"]))
    story.append(Spacer(1, 0.5 * cm))

    # Subtítulo
    story.append(Paragraph("Consolidação inteligente, auditoria rastreável<br/>e relatório executivo para fins bancários e jurídicos.", S["cover_subtitle"]))
    story.append(Spacer(1, 1.5 * cm))

    # Bloco Elevado: Dados do Titular + Período
    inst_str = ", ".join(institutions) if institutions else "Não identificadas"
    resumo = metrics.get("resumo_mensal", [])
    primeiro = resumo[0]["month_label"] if resumo else "—"
    ultimo = resumo[-1]["month_label"] if resumo else "—"
    periodo = f"{primeiro} – {ultimo}" if primeiro != "—" else "—"

    # Alerta de meses ausentes
    gap_alert = ""
    if resumo:
        months = []
        for m in resumo:
            try:
                mm, yy = map(int, m["month_label"].split("/"))
                months.append((yy, mm))
            except Exception:
                pass
        if len(months) >= 2:
            months.sort()
            sy, sm = months[0]
            ey, em = months[-1]
            expected = []
            y, m = sy, sm
            while (y, m) <= (ey, em):
                expected.append((y, m))
                m += 1
                if m > 12:
                    m = 1; y += 1
            missing = [f"{m:02d}/{y}" for (y, m) in expected if (y, m) not in months]
            if missing:
                gap_alert = f"<br/><font color='#F59E0B'><b>⚠ Meses ausentes:</b> {', '.join(missing)}</font>"

    cover_data = [[
        Paragraph(f"<b>Titular:</b> {escape(holder_name or 'Não informado')}", S["cover_subtitle"]),
        Paragraph(f"<b>Instituições:</b> {escape(inst_str)}", S["cover_subtitle"]),
    ], [
        Paragraph(f"<b>Período Coberto:</b> {periodo}{gap_alert}", S["cover_subtitle"]),
        Paragraph(f"<b>Data/Hora:</b> {datetime.now().strftime('%d/%m/%Y %H:%M')}", S["cover_subtitle"]),
    ]]
    cover_table = Table(cover_data, colWidths=[9.5 * cm, 9.5 * cm])
    cover_table.setStyle(TableStyle(_zebra_cover([
        ("BOX", (0, 0), (-1, -1), 1, COVER_CARD_BORDER),
        ("INNERGRID", (0, 0), (-1, -1), 0.5, COVER_CARD_BORDER),
        ("TOPPADDING", (0, 0), (-1, -1), 10),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
        ("LEFTPADDING", (0, 0), (-1, -1), 12),
        ("RIGHTPADDING", (0, 0), (-1, -1), 12),
    ], len(cover_data))))
    story.append(cover_table)
    story.append(Spacer(1, 1.5 * cm))

    # 3 KPIs na Capa
    kpi_cover_data = [
        [Paragraph("Total Geral Acumulado", S["cover_kpi_label"]),
         Paragraph("Média Mensal Geral", S["cover_kpi_label"]),
         Paragraph("Média Meses Completos", S["cover_kpi_label"])],
        [Paragraph(f"<b>{format_currency(metrics.get('total_geral', Decimal('0.00')))}</b>", S["cover_kpi_value"]),
         Paragraph(f"<b>{format_currency(metrics.get('media_mensal_geral', Decimal('0.00')))}</b>", S["cover_kpi_value"]),
         Paragraph(f"<b>{format_currency(metrics.get('media_meses_completos', Decimal('0.00')))}</b>", S["cover_kpi_value"])],
        [Paragraph(f"{len(metrics.get('entradas_validas', []))} entradas válidas", S["cover_kpi_label"]),
         Paragraph(f"{len(resumo)} mês(es) no extrato", S["cover_kpi_label"]),
         Paragraph(f"{sum(1 for m in resumo if m.get('dias_cobertos', 0) > 20)} mês(es) > 20 dias", S["cover_kpi_label"])],
    ]
    kpi_cover_table = Table(kpi_cover_data, colWidths=[6.33 * cm] * 3)
    kpi_cover_table.setStyle(TableStyle(_zebra_cover([
        ("BOX", (0, 0), (-1, -1), 1, COVER_CARD_BORDER),
        ("INNERGRID", (0, 0), (-1, -1), 0.5, COVER_CARD_BORDER),
        ("BACKGROUND", (0, 0), (-1, 0), COVER_CARD_BG),
        ("BACKGROUND", (0, 1), (-1, 1), HexColor("#1A1540")),
        ("BACKGROUND", (0, 2), (-1, 2), COVER_CARD_BG),
    ], len(kpi_cover_data))))
    story.append(kpi_cover_table)

    # Rastreabilidade na capa
    review = _review_summary(metrics)
    if review is not None:
        story.append(Spacer(1, 1 * cm))
        story.append(Paragraph(
            f"Rastreabilidade da Revisão Manual: {review[0]} confirmados • {review[1]} exclusões",
            ParagraphStyle("CoverNote", parent=S["cover_subtitle"], fontSize=9, textColor=COVER_ACCENT_CYAN)
        ))

    # Muda para template interior a partir da próxima página
    story.append(NextPageTemplate('interior'))
    story.append(Spacer(1, 0.5 * cm))  # pequeno espaçador antes da quebra

    # ============================================================
    # PÁGINAS 2+ — INTERIOR CLARO EXECUTIVO
    # ============================================================

    # --- Resumo Consolidado por Mês ---
    story.append(Paragraph("Resumo Consolidado por Mês", ParagraphStyle("SecTitle", parent=S["head_l"], fontSize=13, spaceBefore=6, spaceAfter=10)))
    resumo_data = [[Paragraph("Mês/Ano", S["head_c"]),
                    Paragraph("Dias Cobertos", S["head_c"]),
                    Paragraph("Qtd. Entradas Válidas", S["head_c"]),
                    Paragraph("Total Apurado (R$)", S["head_r"]),
                    Paragraph("Status", S["head_c"])]]
    total_geral_check = Decimal('0.00')
    total_qtd_check = 0
    for item in metrics.get("resumo_mensal", []):
        dias = item.get("dias_cobertos", 0)
        status = "Completo" if dias > 20 else ("Parcial" if dias > 0 else "Ausente")
        status_color = CREDIT_GREEN if dias > 20 else (REVIEW_AMBER if dias > 0 else DEBIT_RED)
        resumo_data.append([
            Paragraph(item["month_label"], S["cell_c"]),
            Paragraph(str(dias), S["cell_c"]),
            Paragraph(str(item["qtd_entradas_validas"]), S["cell_c"]),
            Paragraph(format_currency(item["total_valido"]), S["cell_r"]),
            Paragraph(f'<font color="{status_color.hexval()}"><b>{status}</b></font>', S["cell_c"]),
        ])
        total_geral_check += _to_decimal(item["total_valido"])
        total_qtd_check += item["qtd_entradas_validas"]
    resumo_data.append([
        Paragraph("<b>TOTAL GERAL CONSOLIDADO</b>", S["tot_c"]),
        Paragraph("", S["tot_c"]),
        Paragraph(f"<b>{total_qtd_check}</b>", S["tot_c"]),
        Paragraph(f"<b>{format_currency(metrics.get('total_geral', Decimal('0.00')))}</b>", S["tot_r"]),
        Paragraph("", S["tot_c"]),
    ])
    resumo_table = Table(resumo_data, colWidths=[3 * cm, 2.5 * cm, 3.5 * cm, 4.5 * cm, 2.5 * cm], repeatRows=1, splitByRow=1)
    resumo_table.setStyle(TableStyle(_zebra_interior([
        ("BACKGROUND", (0, 0), (-1, 0), INTERIOR_TABLE_HEADER_BG),
        ("BACKGROUND", (0, len(resumo_data) - 1), (-1, len(resumo_data) - 1), HexColor("#EFF6FF")),
        ("TEXTCOLOR", (0, 0), (-1, 0), INTERIOR_TABLE_HEADER_TEXT),
    ], len(resumo_data))))
    story.append(resumo_table)
    story.append(Spacer(1, 1 * cm))

    # --- Detalhamento de Entradas Válidas AGRUPADO POR MÊS ---
    story.append(Paragraph("Detalhamento de Entradas Válidas", ParagraphStyle("SecTitle2", parent=S["head_l"], fontSize=13, spaceBefore=6, spaceAfter=10)))
    valid_txs = metrics.get("entradas_validas", [])
    manual_count = 0
    ia_count = 0
    pending_date_txs = []

    if valid_txs:
        monthly_groups = defaultdict(list)
        for tx in valid_txs:
            if getattr(tx, 'date_pending_review', False):
                pending_date_txs.append(tx)
            else:
                month_key = (tx.date.year, tx.date.month)
                monthly_groups[month_key].append(tx)

        sorted_months = sorted(monthly_groups.keys(), key=lambda x: (x[0], x[1]))
        MESES_PT = {1: "Janeiro", 2: "Fevereiro", 3: "Março", 4: "Abril", 5: "Maio", 6: "Junho",
                    7: "Julho", 8: "Agosto", 9: "Setembro", 10: "Outubro", 11: "Novembro", 12: "Dezembro"}

        for year, month in sorted_months:
            txs_do_mes = monthly_groups[(year, month)]
            mes_nome = MESES_PT.get(month, str(month))

            story.append(Paragraph(
                f"Entradas Válidas — {mes_nome}/{year}",
                ParagraphStyle("MonthSec", parent=S["head_l"], fontSize=11, textColor=INTERIOR_TEXT_MUTED, spaceBefore=8, spaceAfter=4)
            ))

            detail_data = [[Paragraph("Data", S["head_c"]),
                            Paragraph("Descrição da Entrada", S["head_l"]),
                            Paragraph("Valor", S["head_r"])]]
            subtotal = Decimal('0.00')
            for tx in txs_do_mes:
                _canary_negative_valid(tx)
                desc = escape(tx.description or "-")
                if _is_manual(tx):
                    desc += " *"
                    manual_count += 1
                if _is_gemini(tx):
                    desc += " [IA]"
                    ia_count += 1
                detail_data.append([
                    Paragraph(format_date(tx.date), S["cell_c"]),
                    Paragraph(desc, S["cell_l"]),
                    Paragraph(format_currency(tx.amount), S["cell_r"]),
                ])
                subtotal += _to_decimal(tx.amount)

            detail_data.append([
                Paragraph("", S["cell_c"]),
                Paragraph(f"<b>Subtotal {mes_nome}/{year}</b>", S["cell_l"]),
                Paragraph(f"<b>{format_currency(subtotal)}</b>", S["cell_r"]),
            ])
            detail_table = Table(detail_data, colWidths=[2.5 * cm, 10.5 * cm, 3 * cm], repeatRows=1, splitByRow=1)
            detail_table.setStyle(TableStyle(_zebra_interior([
                ("BACKGROUND", (0, 0), (-1, 0), INTERIOR_TABLE_HEADER_BG),
                ("BACKGROUND", (0, len(detail_data) - 1), (-1, len(detail_data) - 1), HexColor("#EFF6FF")),
                ("TEXTCOLOR", (0, 0), (-1, 0), INTERIOR_TABLE_HEADER_TEXT),
            ], len(detail_data))))
            story.append(detail_table)
            story.append(Spacer(1, 0.4 * cm))

        # Seção: Data Pendente de Revisão
        if pending_date_txs:
            story.append(Spacer(1, 0.5 * cm))
            story.append(Paragraph(
                "Entradas com Data Pendente de Revisão (OCR ilegível)",
                ParagraphStyle("PendingSec", parent=S["head_l"], fontSize=11, textColor=REVIEW_AMBER, spaceBefore=8, spaceAfter=4)
            ))
            pending_data = [[Paragraph("Descrição", S["head_l"]), Paragraph("Valor", S["head_r"])]]
            pending_subtotal = Decimal('0.00')
            for tx in pending_date_txs:
                _canary_negative_valid(tx)
                desc = escape(tx.description or "-")
                if _is_manual(tx):
                    desc += " *"
                    manual_count += 1
                if _is_gemini(tx):
                    desc += " [IA]"
                    ia_count += 1
                pending_data.append([Paragraph(desc, S["cell_l"]), Paragraph(format_currency(tx.amount), S["cell_r"])])
                pending_subtotal += _to_decimal(tx.amount)
            pending_data.append([Paragraph("<b>Subtotal (Data Pendente)</b>", S["cell_l"]), Paragraph(f"<b>{format_currency(pending_subtotal)}</b>", S["cell_r"])])
            pending_table = Table(pending_data, colWidths=[11.5 * cm, 3 * cm], repeatRows=1, splitByRow=1)
            pending_table.setStyle(TableStyle(_zebra_interior([
                ("BACKGROUND", (0, 0), (-1, 0), INTERIOR_TABLE_HEADER_BG),
                ("BACKGROUND", (0, len(pending_data) - 1), (-1, len(pending_data) - 1), HexColor("#FEF3C7")),
                ("TEXTCOLOR", (0, 0), (-1, 0), INTERIOR_TABLE_HEADER_TEXT),
            ], len(pending_data))))
            story.append(pending_table)
            story.append(Spacer(1, 0.2 * cm))
            story.append(Paragraph(
                "⚠ As transações acima têm data ilegível no OCR (exibida como 01/01/1900). Revise manualmente e informe a data correta antes de usar estes valores.",
                S["note"]
            ))

        if manual_count > 0:
            story.append(Spacer(1, 0.2 * cm))
            story.append(Paragraph(NOTA_CONFIRMACAO_MANUAL, S["note"]))
        if ia_count > 0:
            story.append(Spacer(1, 0.2 * cm))
            story.append(Paragraph(NOTA_EXTRACAO_IA, S["note"]))
    else:
        story.append(Paragraph("Nenhuma entrada válida encontrada.", S["note"]))

    story.append(Spacer(1, 1 * cm))

    # --- Tabela de Auditoria (Excluídos) ---
    story.append(Paragraph("Tabela de Auditoria (Valores Excluídos / Entradas Ignoradas)", ParagraphStyle("SecTitle3", parent=S["head_l"], fontSize=13, spaceBefore=6, spaceAfter=10)))
    excluded_txs = metrics.get("entradas_excluidas", [])
    if excluded_txs:
        audit_data = [[Paragraph("Data", S["head_c"]),
                       Paragraph("Descrição Original", S["head_l"]),
                       Paragraph("Regra de Exclusão Aplicada", S["head_l"]),
                       Paragraph("Valor", S["head_r"])]]
        for item in excluded_txs:
            audit_data.append([
                Paragraph(format_date(item["date"]), S["cell_c"]),
                Paragraph(escape(item["description"] or "-"), S["cell_l"]),
                Paragraph(escape(item["reason"] or "-"), S["cell_l"]),
                Paragraph(format_currency(item["amount"]), S["cell_r"]),
            ])
        audit_table = Table(audit_data, colWidths=[2.5 * cm, 5.5 * cm, 5.5 * cm, 3 * cm], repeatRows=1, splitByRow=1)
        audit_table.setStyle(TableStyle(_zebra_interior([
            ("BACKGROUND", (0, 0), (-1, 0), INTERIOR_TABLE_HEADER_BG),
            ("TEXTCOLOR", (0, 0), (-1, 0), INTERIOR_TABLE_HEADER_TEXT),
        ], len(audit_data))))
        story.append(audit_table)
    else:
        story.append(Paragraph("Nenhum valor excluído.", S["note"]))

    # Rastreabilidade
    if review is not None:
        story.append(Spacer(1, 0.4 * cm))
        story.append(Paragraph(f"Rastreabilidade da Revisão Manual: {review[0]} confirmados • {review[1]} exclusões", S["note"]))

    story.append(Spacer(1, 1.5 * cm))

    # --- Nota Metodológica ---
    footer_text = (
        "<b>Nota Metodológica:</b> Este relatório consolida entradas financeiras identificadas nos "
        "extratos fornecidos, excluindo: (1) transferências de mesma titularidade (quando o nome "
        "do titular aparece na contraparte); (2) rendimentos/resgates de aplicações financeiras "
        "(rendimentos, juros, correção monetária); (3) créditos de jogos/apostas; e (4) quaisquer "
        "lançamentos de débito/compra. "
        "A 'Média Meses Completos' considera apenas períodos com mais de 20 dias de extrato cobertos. "
        "Lançamentos marcados com <b>*</b> (asterisco) tiveram o sinal confirmado manualmente pelo operador. "
        "Lançamentos marcados com <b>[IA]</b> foram extraídos via IA (Gemini) e validados contra "
        "os somatórios impressos pelo banco."
    )
    story.append(Paragraph(footer_text, ParagraphStyle("MethodNote", parent=S["note"], fontSize=8, leading=10, spaceBefore=6)))

    # Autoria
    story.append(Spacer(1, 0.3 * cm))
    story.append(Paragraph(AUTORIA_CREDITO, S["autoria"]))

    # Build
    doc.build(story)
    buffer.seek(0)
    return buffer

# =============================================================================
# EXCEL & CSV (inalterados, mantêm compatibilidade)
# =============================================================================
def _excel_header_style(ws, ncols: int):
    from openpyxl.styles import Font, PatternFill
    fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
    for col in range(1, ncols + 1):
        cell = ws.cell(row=1, column=col)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = fill

def generate_excel(metrics: Dict[str, Any], holder_name: str = "",
                   institutions: List[str] = None) -> bytes:
    from openpyxl import Workbook
    wb = Workbook()

    ia_total = sum(1 for t in metrics.get("entradas_validas", []) if _is_gemini(t))

    ws1 = wb.active
    ws1.title = "Resumo_Mensal"
    ws1.append(["Mês/Ano", "Dias Cobertos", "Qtd Entradas Válidas", "Total Válido Mensal"])
    _excel_header_style(ws1, 4)
    for item in metrics.get("resumo_mensal", []):
        ws1.append([item["month_label"], item.get("dias_cobertos", 0),
                    item["qtd_entradas_validas"],
                    float(_to_decimal(item["total_valido"]).quantize(Decimal('0.01')))])
    ws1.append(["TOTAL", "",
                sum(i["qtd_entradas_validas"] for i in metrics.get("resumo_mensal", [])),
                float(_to_decimal(metrics.get("total_geral", Decimal('0.00'))).quantize(Decimal('0.01')))])
    ws1.append([])
    ws1.append(["Titular", holder_name or "Não informado"])
    ws1.append(["Instituições", ", ".join(institutions or []) or "Não identificadas"])
    ws1.append(["Total Geral Acumulado",
                float(_to_decimal(metrics.get("total_geral", Decimal('0.00'))).quantize(Decimal('0.01')))])
    ws1.append(["Média Mensal Geral",
                float(_to_decimal(metrics.get("media_mensal_geral", Decimal('0.00'))).quantize(Decimal('0.01')))])
    ws1.append(["Média Meses Completos",
                float(_to_decimal(metrics.get("media_meses_completos", Decimal('0.00'))).quantize(Decimal('0.01')))])

    review = _review_summary(metrics)
    if review is not None:
        ws1.append(["Rastreabilidade da Revisão Manual", f"{review[0]} confirmados • {review[1]} exclusões", "", ""])
    if ia_total > 0:
        ws1.append(["Extração via IA (Gemini)", "", ia_total, ""])

    ws1.append([])
    ws1.append([AUTORIA_CREDITO, "", "", ""])

    ws1.column_dimensions["A"].width = 18
    ws1.column_dimensions["B"].width = 15
    ws1.column_dimensions["C"].width = 22
    ws1.column_dimensions["D"].width = 22

    ws2 = wb.create_sheet("Entradas_Validas")
    ws2.append(["Data", "Descrição da Entrada", "Valor", "Banco", "Obs."])
    _excel_header_style(ws2, 5)
    manual_any = False
    ia_any = False
    for tx in metrics.get("entradas_validas", []):
        _canary_negative_valid(tx)
        manual = _is_manual(tx)
        gemini = _is_gemini(tx)
        manual_any = manual_any or manual
        ia_any = ia_any or gemini
        obs = ("*" if manual else "") + ("🤖" if gemini else "")
        ws2.append([format_date(tx.date), tx.description,
                    float(_to_decimal(tx.amount).quantize(Decimal('0.01'))),
                    getattr(tx, "bank", ""), obs])
    if manual_any:
        ws2.append([])
        ws2.append([NOTA_CONFIRMACAO_MANUAL])
    if ia_any:
        ws2.append([])
        ws2.append([NOTA_EXTRACAO_IA])
    ws2.column_dimensions["A"].width = 12
    ws2.column_dimensions["B"].width = 80
    ws2.column_dimensions["C"].width = 14
    ws2.column_dimensions["D"].width = 14
    ws2.column_dimensions["E"].width = 8

    ws3 = wb.create_sheet("Auditoria_Excluidos")
    ws3.append(["Data", "Descrição Original", "Regra de Exclusão Aplicada", "Valor"])
    _excel_header_style(ws3, 4)
    for item in metrics.get("entradas_excluidas", []):
        ws3.append([format_date(item["date"]), item["description"], item["reason"],
                    float(_to_decimal(item["amount"]).quantize(Decimal('0.01')))])
    ws3.column_dimensions["A"].width = 12
    ws3.column_dimensions["B"].width = 80
    ws3.column_dimensions["C"].width = 50
    ws3.column_dimensions["D"].width = 14

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()

def generate_csv(metrics: Dict[str, Any]) -> bytes:
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    w.writerow(["RESUMO MENSAL"])
    w.writerow(["Mês/Ano", "Dias Cobertos", "Qtd Entradas Válidas", "Total Válido Mensal"])
    for item in metrics.get("resumo_mensal", []):
        w.writerow([item["month_label"], item.get("dias_cobertos", 0),
                    item["qtd_entradas_validas"],
                    f"{_to_decimal(item['total_valido']):.2f}".replace(".", ",")])
    w.writerow(["TOTAL", "",
                sum(i["qtd_entradas_validas"] for i in metrics.get("resumo_mensal", [])),
                f"{_to_decimal(metrics.get('total_geral', Decimal('0.00'))):.2f}".replace(".", ",")])

    review = _review_summary(metrics)
    if review is not None:
        w.writerow(["RASTREABILIDADE DA REVISÃO MANUAL", f"{review[0]} confirmados • {review[1]} exclusões", "", ""])

    ia_total = sum(1 for t in metrics.get("entradas_validas", []) if _is_gemini(t))
    if ia_total > 0:
        w.writerow(["EXTRAÇÃO VIA IA (GEMINI)", "Lançamentos", ia_total, ""])

    w.writerow([])
    w.writerow(["ENTRADAS VÁLIDAS"])
    w.writerow(["Data", "Descrição da Entrada", "Valor", "Banco", "Obs."])
    manual_any = False
    ia_any = False
    for tx in metrics.get("entradas_validas", []):
        _canary_negative_valid(tx)
        manual = _is_manual(tx)
        gemini = _is_gemini(tx)
        manual_any = manual_any or manual
        ia_any = ia_any or gemini
        obs = ("*" if manual else "") + ("🤖" if gemini else "")
        w.writerow([format_date(tx.date), tx.description,
                    f"{_to_decimal(tx.amount):.2f}".replace(".", ","),
                    getattr(tx, "bank", ""), obs])
    if manual_any:
        w.writerow([])
        w.writerow([NOTA_CONFIRMACAO_MANUAL])
    if ia_any:
        w.writerow([])
        w.writerow([NOTA_EXTRACAO_IA])
    w.writerow([])
    w.writerow(["AUDITORIA - EXCLUÍDOS"])
    w.writerow(["Data", "Descrição Original", "Regra de Exclusão Aplicada", "Valor"])
    for item in metrics.get("entradas_excluidas", []):
        w.writerow([format_date(item["date"]), item["description"], item["reason"],
                    f"{_to_decimal(item['amount']):.2f}".replace(".", ",")])

    w.writerow([])
    w.writerow([AUTORIA_CREDITO])

    return out.getvalue().encode("utf-8-sig")