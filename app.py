"""
Interface principal Streamlit da Apuração de Renda via Extratos PDF.
Design System 3D/Tactile Dark Executivo — Streamlit 1.63/1.68 compatível.

Fluxo: upload -> extração paralela -> parsing por banco -> revisão humana obrigatória
-> métricas + gráficos BI (Altair) -> exportação PDF/Excel/CSV.

PRESERVA 100% da lógica de negócio, extração, regras, cache e testes existentes.
"""
import logging
import os
import re
import textwrap
import time
from decimal import Decimal, InvalidOperation
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError

import streamlit as st
import pandas as pd
import altair as alt

from src.pdf_extractor import extract_text_from_pdf
from src.bank_detector import detect_bank, bank_display_name
from src.transaction_parser import parse_statement, parse_statement_with_holder, deduplicate_transactions
from src.income_calculator import calculate_income_metrics
from src.report_generator import generate_report, generate_excel, generate_csv
from src.gemini_extractor import (
    GeminiExtractionError,
    extract_transactions_via_gemini,
    gemini_available,
)
from src.cache_manager import load_from_cache, save_to_cache, get_cache_stats, PIPELINE_VERSION

# ---------------------------------------------------------------------------
# Logging & Config
# ---------------------------------------------------------------------------
import warnings
# Suprime AltairDeprecationWarning do módulo alt.themes (deprecated no Altair 6.4+)
# Usamos a nova API @alt.theme.register corretamente
warnings.filterwarnings("ignore", category=alt.utils.deprecation.AltairDeprecationWarning)

logging.basicConfig(level=logging.INFO, encoding="utf-8")
logger = logging.getLogger(__name__)

st.set_page_config(
    page_title="Apuração de Renda - Extratos PDF",
    page_icon="💼",
    layout="wide",
    initial_sidebar_state="expanded",
)

# ---------------------------------------------------------------------------
# CSS Externo
# ---------------------------------------------------------------------------
def load_css(file_name: str) -> None:
    css_path = os.path.join(".streamlit", file_name)
    if os.path.exists(css_path):
        with open(css_path, "r", encoding="utf-8") as f:
            st.markdown(f"<style>{f.read()}</style>", unsafe_allow_html=True)
    else:
        logger.warning("Arquivo CSS não encontrado: %s", css_path)

load_css("style.css")

# ---------------------------------------------------------------------------
# Altair Dark Theme (configuração global) — Nova API Altair 6.2+ (alt.theme.register)
# ---------------------------------------------------------------------------
@alt.theme.register("apuracao_dark", enable=True)
def _configure_altair_theme():
    """Configura tema escuro nativo para gráficos Altair (Altair 6.2+ ThemeConfig)."""
    return alt.theme.ThemeConfig({
        "background": "transparent",
        "view": {"stroke": "transparent"},
        "title": {
            "font": "Sora",
            "fontWeight": 700,
            "fontSize": 14,
            "color": "#F8FAFC",
            "anchor": "start",
            "offset": 4,
        },
        "axis": {
            "domain": False,
            "gridColor": "rgba(148,163,184,0.14)",
            "gridDash": [2, 4],
            "labelFont": "Plus Jakarta Sans",
            "labelFontSize": 11,
            "labelColor": "#94A3B8",
            "titleFont": "Plus Jakarta Sans",
            "titleFontSize": 11,
            "titleFontWeight": 500,
            "titleColor": "#A5B4FC",
            "titlePadding": 10,
        },
        "legend": {
            "labelFont": "Plus Jakarta Sans",
            "labelFontSize": 11,
            "labelColor": "#94A3B8",
            "titleFont": "Plus Jakarta Sans",
            "titleFontSize": 11,
            "titleFontWeight": 600,
            "titleColor": "#A5B4FC",
            "padding": 8,
            "cornerRadius": 6,
            "background": "rgba(9,7,26,0.8)",
        },
        "tooltip": {
            "font": "Plus Jakarta Sans",
            "fontSize": 12,
            "background": "rgba(18,14,40,0.95)",
            "borderColor": "rgba(168,85,247,0.35)",
            "cornerRadius": 8,
            "padding": 8,
        },
        "range": {
            "category": ["#7C3AED", "#38BDF8", "#10B981", "#F59E0B", "#F43F5E", "#A78BFA", "#22D3EE", "#FBBF24"],
        },
    })

# ---------------------------------------------------------------------------
# Helpers de Formatação & HTML Seguro
# ---------------------------------------------------------------------------
HOLDER_EXCLUSION_KEYWORDS = re.compile(
    r"(CPF|CNPJ|AGÊNCIA|AGENCIA|CONTA|BANCO|MOVIMENTA|SALDO|EXTRATO|NU\s|VALORES)",
    re.IGNORECASE
)

def brl(value) -> str:
    """Formata valor monetário em R$ pt-BR com non-breaking space (consistente com PDF)."""
    try:
        if isinstance(value, Decimal):
            v = value
        else:
            v = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        v = Decimal('0.00')
    sign = '-' if v < 0 else ''
    abs_v = abs(v)
    formatted = f"{abs_v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{sign}R$\u00a0{formatted}"

def render_html(html: str) -> None:
    """
    Helper anti-vazamento: dedent + strip linhas + remove vazias internas.
    Garante que o parser Markdown do Streamlit 1.63/1.68 NUNCA interprete
    HTML indentado como bloco de código <pre><code> nem vaze tags literais.
    """
    cleaned = textwrap.dedent(html)
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    st.markdown("".join(lines), unsafe_allow_html=True)

def try_detect_holder_name(text_pages) -> str:
    lines = []
    for page in (text_pages or [])[:2]:
        lines.extend((page or "").splitlines())
    for idx, line in enumerate(lines):
        if "CPF" not in line:
            continue
        j = idx - 1
        while j >= 0 and not lines[j].strip():
            j -= 1
        if j < 0:
            continue
        cand = lines[j].strip().replace("\n", " ").replace("\r", " ").strip()
        if (
            2 <= len(cand.split()) <= 6
            and not any(ch.isdigit() for ch in cand)
            and not HOLDER_EXCLUSION_KEYWORDS.search(cand)
            and all(w[0].isalpha() for w in cand.split() if w)
        ):
            return cand
    return ""

def build_review_dataframe(raw) -> pd.DataFrame:
    rows = []
    for idx, t in enumerate(raw):
        if t.needs_review:
            sinal, incluir, status = "Indeterminado", False, "Revisão manual obrigatória"
        elif t.is_credit:
            sinal, incluir, status = "Crédito", True, "Automático"
        else:
            sinal, incluir, status = "Débito", False, "Automático (fora da renda)"
        rows.append({
            "ID": idx,
            "Data": t.date.strftime("%d/%m/%Y"),
            "Descrição": t.description,
            "Valor": t.amount,  # brl aplicado no column_config
            "Sinal": sinal,
            "Status": status,
            "Incluir na apuração": incluir,
            "Motivo da exclusão (manual)": "",
        })
    return pd.DataFrame(rows)

# ---------------------------------------------------------------------------
# Componentes Visuais Reutilizáveis (HTML 3D)
# ---------------------------------------------------------------------------
def render_hero_banner(extraction_mode: str, gemini_ok: bool, files_count: int, status_label: str) -> None:
    """Hero Banner Monumental 3D — flex layout, medalhão, badges técnicos."""
    mode_map = {
        "local": ("badge-tech badge-info", "⚡ Local Instantâneo", True),
        "hybrid": ("badge-tech badge-info", "🧠 Híbrido", gemini_ok),
        "force_gemini": ("badge-tech badge-info", "🤖 API Gemini", gemini_ok),
    }
    badge_class, badge_text, has_dot = mode_map.get(extraction_mode, ("badge-tech badge-info", "Local", False))
    dot_html = '<span class="badge-dot" aria-hidden="true"></span>' if has_dot else ''

    status_classes = {
        "awaiting": "badge-tech badge-review",
        "processing": "badge-tech badge-info",
        "review": "badge-tech badge-review",
        "ready": "badge-tech badge-credit",
    }
    status_class = status_classes.get(status_label.lower().replace(" ", "_"), "badge-tech badge-info")
    status_text = {
        "awaiting": "Aguardando envio",
        "processing": "Processando...",
        "review": "Em revisão",
        "ready": "Relatório pronto",
    }.get(status_label.lower().replace(" ", "_"), status_label)

    html = f'''
    <div class="hero-banner" role="banner" aria-label="Cabeçalho principal">
      <div class="hero-flex">
        <div class="hero-left">
          <div class="hero-medal" aria-hidden="true">
            <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">
              <path d="M9 12h6m-6 4h6m2 5H7a2 2 0 01-2-2V5a2 2 0 012-2h5.586a1 1 0 01.707.293l5.414 5.414a1 1 0 01.293.707V19a2 2 0 01-2 2z" stroke-linecap="round" stroke-linejoin="round" stroke-width="1.5"/>
            </svg>
          </div>
          <h1 class="hero-title">Apuração de Renda via Extratos PDF</h1>
          <p class="hero-subtitle">Consolidação inteligente, auditoria rastreável e relatório executivo em segundos.</p>
          <p class="hero-author">Desenvolvido por Lana Gleizi Vieira Paes</p>
        </div>
        <div class="hero-badges" role="group" aria-label="Badges técnicos do sistema">
          <span class="{badge_class}">{dot_html}{badge_text}</span>
          <span class="badge-tech badge-info">📁 Arquivos: {files_count}</span>
          <span class="badge-tech badge-info">⚙️ Motor/Cache: v{PIPELINE_VERSION}</span>
          <span class="{status_class}">{status_text}</span>
        </div>
      </div>
    </div>
    '''
    render_html(html)

def render_sidebar_panel(extraction_mode: str, gemini_ok: bool) -> tuple[str, bool]:
    """Sidebar como Painel Executivo em placas 3D. Retorna (mode, consent)."""
    with st.sidebar:
        # Mini marca
        render_html('''
        <div style="padding:0.5rem 0 1rem; border-bottom:1px solid rgba(168,85,247,0.12); margin-bottom:1rem;">
          <div style="font-family:var(--font-display); font-weight:700; font-size:1rem; color:var(--text-primary); display:flex; align-items:center; gap:0.5rem;">
            <span style="width:28px;height:28px;border-radius:8px;background:linear-gradient(145deg,#1A1440,#0D091E);border:1px solid rgba(168,85,247,0.35);display:flex;align-items:center;justify-content:center;box-shadow:inset 0 1px 0 rgba(255,255,255,0.1),0 4px 10px rgba(124,58,237,0.2);">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#38BDF8" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 12h6m-6 4h6m2 5H7a2 2 0 01-2-2V5a2 2 0 012-2h5.586a1 1 0 01.707.293l5.414 5.414a1 1 0 01.293.707V19a2 2 0 01-2 2z"/></svg>
            </span>
            <span>Apuração de Renda</span>
          </div>
          <div style="font-family:var(--font-ui); font-size:0.7rem; color:var(--text-muted); text-transform:uppercase; letter-spacing:0.05em; margin-top:0.25rem;">Painel Executivo</div>
        </div>
        ''')

        # Placa: Modo de Extração
        render_html('<div class="plate-3d" style="padding:1rem; margin-bottom:1rem;">')
        st.markdown("**Modo de Extração**")
        mode_options = {
            "local": ("⚡ Local Instantâneo", "Pipeline determinístico 100% offline. Mais rápido, privacidade total."),
            "hybrid": ("🧠 Híbrido", "Local por padrão; Gemini apenas se PDF for imagem escaneada E houver API Key."),
            "force_gemini": ("🤖 Forçar API Gemini", "Tenta Gemini em todos os PDFs. Requer API Key válida e consentimento LGPD."),
        }
        if not gemini_ok:
            mode_options = {
                "local": ("⚡ Local Instantâneo", "Pipeline determinístico 100% offline. Mais rápido, privacidade total."),
                "hybrid": ("🧠 Híbrido (Indisponível)", "Requer GEMINI_API_KEY configurada."),
                "force_gemini": ("🤖 Forçar API Gemini (Indisponível)", "Requer GEMINI_API_KEY válida e consentimento LGPD."),
            }

        extraction_mode = st.radio(
            "Selecione o modo",
            options=list(mode_options.keys()),
            format_func=lambda k: mode_options[k][0],
            index=list(mode_options.keys()).index(st.session_state.get("extraction_mode", "force_gemini")),
            help="\n\n".join([f"{v[0]}: {v[1]}" for v in mode_options.values()]),
            key="extraction_mode_radio",
            label_visibility="collapsed",
        )
        st.session_state.extraction_mode = extraction_mode
        st.caption(mode_options[extraction_mode][1])

        # LGPD Consent
        consent_gemini = False
        if extraction_mode in ("hybrid", "force_gemini"):
            if not gemini_ok:
                render_html('<div class="status-card error" style="margin-top:0.75rem;"><strong>⚠️ GEMINI_API_KEY não configurada.</strong> Configure no .env para usar modos com IA.</div>')
            else:
                consent_gemini = st.checkbox(
                    "Autorizo envio dos PDFs à API Gemini (dados financeiros sensíveis — LGPD).",
                    value=False,
                    help="Obrigatório para qualquer uso da API Gemini. Sem consentimento, usa fluxo local.",
                )
                if not consent_gemini:
                    st.caption("⚠️ Sem consentimento LGPD, o fluxo local será usado.")

        render_html('</div>')  # close plate

        # Placa: Cache & Performance
        render_html('<div class="plate-3d" style="padding:1rem; margin-bottom:1rem;">')
        st.markdown("**Cache & Performance**")
        stats = get_cache_stats()
        st.caption(f"Entradas: {stats['entries']} | Tamanho: {stats['total_size_mb']} MB | Schema: v{PIPELINE_VERSION}")
        if st.button("🗑️ Limpar Cache", help="Remove todos os caches persistentes (SHA-256)", use_container_width=True):
            from src.cache_manager import clear_cache
            cleared = clear_cache()
            st.success(f"Cache limpo: {cleared} entradas removidas.")
            st.rerun()
        render_html('</div>')

        # Placa: Regras de Auditoria Ativas
        render_html('<div class="plate-3d" style="padding:1rem;">')
        st.markdown("**Regras de Auditoria Ativas**")
        chips = [
            ("Débitos/Saídas", "debit"),
            ("Jogos/Apostas", "review"),
            ("Mesma Titularidade", "info"),
            ("Rendimentos/Juros", "review"),
            ("Deduplicação", "credit"),
        ]
        chip_html = ''.join([f'<span class="badge-tech badge-{cls}">{lbl}</span>' for lbl, cls in chips])
        render_html(f'<div style="display:flex; flex-wrap:wrap; gap:0.5rem;">{chip_html}</div>')
        render_html('</div>')

    use_gemini = consent_gemini and extraction_mode in ("hybrid", "force_gemini") and gemini_ok
    return extraction_mode, use_gemini

def render_stepper(current_step: int) -> None:
    """Trilha de Etapas 3D Chanfrada."""
    steps = [
        ("1", "Envio dos Extratos"),
        ("2", "Revisão & Auditoria"),
        ("3", "Painel BI & Exportação"),
    ]
    items = []
    for i, (num, label) in enumerate(steps, 1):
        cls = "active" if i == current_step else ("done" if i < current_step else "")
        icon = "✓" if i < current_step else num
        items.append(f'''
        <div class="stepper-step {cls}">
          <div class="stepper-icon">{icon}</div>
          <div class="stepper-label">{label}</div>
        </div>
        ''')
    html = f'<div class="stepper-track" role="navigation" aria-label="Etapas do processo">{"".join(items)}</div>'
    render_html(html)

def render_kpi_plates(total: int, n_credit: int, n_debit: int, n_pending: int, holder_name: str) -> None:
    """Grade de 5 KPI Plates 3D responsiva."""
    pct_credit = f"{(n_credit/total*100):.0f}% do total" if total else "0%"
    pct_debit = f"{(n_debit/total*100):.0f}% do total" if total else "0%"
    holder_display = holder_name if holder_name and holder_name != "Titular Não Identificado" else "Não identificado"
    holder_cls = "credit" if holder_name and holder_name != "Titular Não Identificado" else "review"

    plates = [
        ("Total de Lançamentos", str(total), "main", ""),
        ("Créditos Automáticos", str(n_credit), "credit", pct_credit),
        ("Débitos / Excluídos", str(n_debit), "debit", pct_debit),
        ("Pendentes de Revisão", str(n_pending), "review", "Atenção necessária" if n_pending > 0 else "Tudo revisado"),
        ("Titular Detectado", holder_display, holder_cls, "Auto-detectado no extrato" if holder_cls == "credit" else "Informe manualmente"),
    ]

    html = '<div class="kpi-grid" role="list" aria-label="Indicadores principais">'
    for label, value, variant, sub in plates:
        html += f'''
        <div class="kpi-plate {variant}" role="listitem">
          <div class="kpi-label">{label}</div>
          <div class="kpi-value tabular-nums font-display">{value}</div>
          <div class="kpi-sublabel">{sub}</div>
        </div>
        '''
    html += '</div>'
    render_html(html)

def render_coverage_grid(monthly_summary: list) -> None:
    """Mini-barras de Cobertura de Dias por Mês."""
    if not monthly_summary:
        return
    import calendar
    from datetime import date
    cards = []
    for item in monthly_summary:
        month_label = item.get("month_label", "")
        dias = item.get("dias_cobertos", 0)
        try:
            m, y = map(int, month_label.split("/"))
            total_dias = calendar.monthrange(y, m)[1]
        except Exception:
            total_dias = 30
        pct = (dias / total_dias * 100) if total_dias else 0
        if dias > 20:
            status_cls, status_txt, fill_cls = "complete", "Completo", "complete"
        elif dias > 0:
            status_cls, status_txt, fill_cls = "partial", "Parcial", "partial"
        else:
            status_cls, status_txt, fill_cls = "missing", "Ausente", "missing"
        cards.append(f'''
        <div class="coverage-card">
          <div class="coverage-month">{month_label}</div>
          <div class="coverage-bar"><div class="coverage-fill {fill_cls}" style="width:{pct:.0f}%"></div></div>
          <div class="coverage-status {status_cls}">{status_txt} — {dias}/{total_dias} dias</div>
        </div>
        ''')
    html = f'<div class="coverage-grid" role="list" aria-label="Cobertura de dias por mês">{"".join(cards)}</div>'
    render_html(html)

def render_gap_alert(monthly_summary: list) -> None:
    """Alerta visual de meses ausentes no período contíguo."""
    if not monthly_summary:
        return
    months = []
    for item in monthly_summary:
        try:
            m, y = map(int, item["month_label"].split("/"))
            months.append((y, m))
        except Exception:
            continue
    if len(months) < 2:
        return
    months.sort()
    start_y, start_m = months[0]
    end_y, end_m = months[-1]
    expected = []
    y, m = start_y, start_m
    while (y, m) <= (end_y, end_m):
        expected.append((y, m))
        m += 1
        if m > 12:
            m = 1
            y += 1
    missing = [f"{m:02d}/{y}" for (y, m) in expected if (y, m) not in months]
    if missing:
        html = f'''
        <div class="gap-alert" role="alert" aria-live="polite">
          <div class="gap-alert-icon" aria-hidden="true">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>
          </div>
          <div class="gap-alert-text">
            Período <strong>{start_m:02d}/{start_y}–{end_m:02d}/{end_y}</strong> possui lacunas: <strong>{", ".join(missing)}</strong> não constam nos extratos enviados.
          </div>
        </div>
        '''
        render_html(html)

# ---------------------------------------------------------------------------
# Gráficos Altair (BI Dark Theme)
# ---------------------------------------------------------------------------
def chart_monthly_entries(metrics: dict) -> alt.Chart:
    """Barras: Entradas Válidas por Mês (Completo vs Parcial)."""
    df = pd.DataFrame(metrics.get("resumo_mensal", []))
    if df.empty:
        return alt.Chart(pd.DataFrame({"x": [], "y": []})).mark_bar()
    df = df.copy()
    df.columns = ["month_label", "dias_cobertos", "qtd_entradas", "total_valido"]
    df["status"] = df["dias_cobertos"].apply(lambda d: "Completo (>20 dias)" if d > 20 else "Parcial (≤20 dias)")
    df["month_order"] = range(len(df))
    df["total_fmt"] = df["total_valido"].apply(lambda v: brl(v))
    df["qtd_fmt"] = df["qtd_entradas"].apply(lambda v: f"{v} entradas")

    base = alt.Chart(df).encode(
        x=alt.X("month_label:N", title="Mês", sort=None,
                axis=alt.Axis(labelAngle=0, labelFontSize=11, labelColor="#94A3B8")),
        y=alt.Y("total_valido:Q", title="Total Apurado (R$)",
                axis=alt.Axis(format="~s", labelFontSize=11, labelColor="#94A3B8", gridDash=[2,4])),
        tooltip=[
            alt.Tooltip("month_label:N", title="Mês"),
            alt.Tooltip("status:N", title="Status"),
            alt.Tooltip("qtd_fmt:N", title="Qtd Entradas"),
            alt.Tooltip("total_fmt:N", title="Total"),
        ],
    )

    bars = base.mark_bar(
        cornerRadiusTopLeft=6, cornerRadiusTopRight=6,
        strokeWidth=0
    ).encode(
        color=alt.Color("status:N", scale=alt.Scale(
            domain=["Completo (>20 dias)", "Parcial (≤20 dias)"],
            range=["#7C3AED", "#F59E0B"]
        ), legend=alt.Legend(title="Mês", orient="top-right")),
        opacity=alt.condition(alt.datum.status == "Completo (>20 dias)", alt.value(1.0), alt.value(0.85)),
    )

    # Linha da Média de Meses Completos
    media_completos = metrics.get("media_meses_completos", 0)
    if media_completos:
        line_df = pd.DataFrame({"y": [float(media_completos)], "label": ["Média Meses Completos"]})
        line = alt.Chart(line_df).mark_rule(
            strokeDash=[4, 4], strokeWidth=2, color="#38BDF8", opacity=0.7
        ).encode(y="y:Q")
        label = alt.Chart(line_df).mark_text(
            align="left", baseline="bottom", dx=6, dy=-4,
            font="Plus Jakarta Sans", fontSize=10, fontWeight=600, color="#38BDF8"
        ).encode(y="y:Q", text="label:N")
        chart = (bars + line + label).properties(height=320)
    else:
        chart = bars.properties(height=320)

    return chart.configure_view(stroke=None)

def chart_exclusion_composition(metrics: dict) -> alt.Chart:
    """Donut: Composição de Exclusões por Categoria Real."""
    excluded = metrics.get("entradas_excluidas", [])
    if not excluded:
        return alt.Chart(pd.DataFrame({"cat": ["Sem exclusões"], "val": [1]})).mark_arc(innerRadius=60)

    # Categoriza por motivo real
    cats = {"Débitos/Saídas": 0, "Jogos/Apostas": 0, "Mesma Titularidade": 0, "Rendimentos/Juros": 0, "Exclusão Manual": 0, "Outros": 0}
    for item in excluded:
        reason = (item.get("reason", "") or "").lower()
        amt = float(item.get("amount", 0) or 0)
        if "débito" in reason or "debito" in reason or "compra" in reason or "saída" in reason or "saida" in reason or "pagamento" in reason:
            cats["Débitos/Saídas"] += amt
        elif "aposta" in reason or "jogo" in reason or "bet" in reason or "cassino" in reason:
            cats["Jogos/Apostas"] += amt
        elif "mesma titularidade" in reason or "titularidade" in reason:
            cats["Mesma Titularidade"] += amt
        elif "rendimento" in reason or "juros" in reason or "correção" in reason or "aplica" in reason or "resgate" in reason:
            cats["Rendimentos/Juros"] += amt
        elif "manual" in reason or "operador" in reason:
            cats["Exclusão Manual"] += amt
        else:
            cats["Outros"] += amt

    # Remove zeros
    df = pd.DataFrame([{"categoria": k, "valor": v} for k, v in cats.items() if v > 0])
    if df.empty:
        return alt.Chart(pd.DataFrame({"cat": ["Sem exclusões"], "val": [1]})).mark_arc(innerRadius=60)

    df["valor_fmt"] = df["valor"].apply(lambda v: brl(v))
    total_excl = df["valor"].sum()

    base = alt.Chart(df).encode(
        theta=alt.Theta("valor:Q", stack=True),
        color=alt.Color("categoria:N", scale=alt.Scale(
            domain=["Débitos/Saídas", "Jogos/Apostas", "Mesma Titularidade", "Rendimentos/Juros", "Exclusão Manual", "Outros"],
            range=["#F43F5E", "#F59E0B", "#38BDF8", "#7C3AED", "#10B981", "#94A3B8"]
        ), legend=alt.Legend(title="Categoria", orient="right")),
        tooltip=[
            alt.Tooltip("categoria:N", title="Categoria"),
            alt.Tooltip("valor_fmt:N", title="Valor"),
        ],
    )

    donut = base.mark_arc(innerRadius=60, stroke="#070614", strokeWidth=2)
    center_text = alt.Chart(pd.DataFrame({"total": [brl(total_excl)], "label": ["Total Excluído"]})).mark_text(
        font="Sora", fontSize=16, fontWeight=700, color="#F8FAFC", dy=4
    ).encode(text="total:N")
    center_label = alt.Chart(pd.DataFrame({"label": ["Total Excluído"]})).mark_text(
        font="Plus Jakarta Sans", fontSize=10, color="#94A3B8", dy=-16
    ).encode(text="label:N")

    return (donut + center_text + center_label).properties(height=320).configure_view(stroke=None)

# ---------------------------------------------------------------------------
# Processamento de PDF (inalterado)
# ---------------------------------------------------------------------------
def _process_single_pdf(uploaded_file, mode: str = "local", gemini_ok: bool = False):
    info_gemini = {"used": False, "mismatches": []}
    start_time = time.perf_counter()

    uploaded_file.seek(0)
    pdf_bytes = uploaded_file.read()

    cache_mode = mode
    check_cache = True
    if mode == "force_gemini":
        cache_mode = "force_gemini"
        check_cache = False
        logger.info(f"Modo FORÇAR GEMINI: Bypass de cache para {uploaded_file.name}")

    if check_cache:
        cached = load_from_cache(pdf_bytes, mode=cache_mode)
        if cached is not None:
            txs, bank, holder, source_name = cached
            elapsed = time.perf_counter() - start_time
            logger.info(f"Cache hit para {uploaded_file.name}: {len(txs)} transações em {elapsed:.3f}s (modo: {cache_mode})")
            return (uploaded_file.name, True, txs, bank, holder, None, info_gemini, elapsed, "cache")

    use_gemini_now = False
    if mode == "force_gemini" and gemini_ok:
        use_gemini_now = True
    elif mode == "hybrid" and gemini_ok:
        try:
            from src.pdf_extractor import pdf_has_text
            uploaded_file.seek(0)
            if not pdf_has_text(pdf_bytes):
                logger.info(f"PDF {uploaded_file.name} sem camada de texto - tentando Gemini (modo híbrido)")
                use_gemini_now = True
        except Exception:
            pass

    if use_gemini_now:
        try:
            uploaded_file.seek(0)
            pdf_bytes = uploaded_file.read()
            try:
                pages_preview = extract_text_from_pdf(uploaded_file)
                full_text_preview = "\n".join(pages_preview[:5] if pages_preview else [])
                bank = detect_bank(full_text_preview)
            except Exception:
                bank = "generic"
            txs, data, mismatches = extract_transactions_via_gemini(pdf_bytes, uploaded_file.name, bank)
            if txs:
                holder = (data.get("titular") or "").strip() or None
                info_gemini["used"] = True
                info_gemini["mismatches"] = mismatches
                elapsed = time.perf_counter() - start_time
                save_mode = "force_gemini" if mode == "force_gemini" else "gemini"
                save_to_cache(pdf_bytes, txs, bank, holder, uploaded_file.name, mode=save_mode)
                return (uploaded_file.name, True, txs, bank, holder, None, info_gemini, elapsed, save_mode)
            logger.warning("Gemini retornou 0 transações para %s; usando fallback local.", uploaded_file.name)
        except GeminiExtractionError as ge:
            logger.warning("Gemini indisponível/erro em %s (%s); usando fallback local.", uploaded_file.name, ge)

    try:
        uploaded_file.seek(0)
        pages = extract_text_from_pdf(uploaded_file)
        if not pages or not any(p.strip() for p in pages):
            elapsed = time.perf_counter() - start_time
            return (uploaded_file.name, False, [], None, None,
                    "Arquivo não pôde ser lido (protegido por senha, corrompido ou sem camada de texto)",
                    info_gemini, elapsed, "local_failed")
        full_text = "\n".join(pages)
        bank = detect_bank(full_text)

        txs, detected_holder = parse_statement_with_holder(full_text, bank=bank, source_file=uploaded_file.name)

        if not detected_holder:
            detected_holder = try_detect_holder_name(pages)

        elapsed = time.perf_counter() - start_time
        save_to_cache(pdf_bytes, txs, bank, detected_holder, uploaded_file.name, mode="local")
        return (uploaded_file.name, True, txs, bank, detected_holder, None, info_gemini, elapsed, "local")
    except Exception as e:
        elapsed = time.perf_counter() - start_time
        logger.error("Erro ao processar %s: %s", uploaded_file.name, e)
        return (uploaded_file.name, False, [], None, None, str(e), info_gemini, elapsed, "local_error")

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    gemini_ok = gemini_available()

    if "extraction_mode" not in st.session_state:
        st.session_state.extraction_mode = "force_gemini"
    extraction_mode = st.session_state.extraction_mode

    # Inicializa holder_input no session_state para evitar UnboundLocalError
    if "holder_input" not in st.session_state:
        st.session_state.holder_input = ""

    # Sidebar — Painel Executivo
    extraction_mode, use_gemini = render_sidebar_panel(extraction_mode, gemini_ok)

    # Estado
    for key, default in (("raw_transactions", None), ("metrics", None),
                         ("detected_holder", ""), ("institutions", None),
                         ("reviewed", False),
                         ("manual_inclusions", set()), ("manual_exclusions", {}),
                         ("duplicates_removed", 0)):
        if key not in st.session_state:
            st.session_state[key] = default

    # ========================================================================
    # HERO BANNER MONUMENTAL
    # ========================================================================
    files_count = len(st.session_state.get("raw_transactions", [])) if st.session_state.get("raw_transactions") else 0
    status_map = {
        None: "awaiting",
        False: "review" if st.session_state.get("raw_transactions") else "awaiting",
        True: "ready",
    }
    status_key = "ready" if st.session_state.get("reviewed") else ("review" if st.session_state.get("raw_transactions") else "awaiting")
    render_hero_banner(extraction_mode, gemini_ok, files_count, status_key)

    # ========================================================================
    # STEPPER — Trilha de Etapas
    # ========================================================================
    current_step = 3 if st.session_state.get("reviewed") else (2 if st.session_state.get("raw_transactions") else 1)
    render_stepper(current_step)

    # ========================================================================
    # ETAPA 1 — UPLOAD & TITULAR
    # ========================================================================
    if not st.session_state.get("raw_transactions"):
        render_html('<div class="plate-3d" style="padding:1.5rem;">')
        st.markdown("### 1. Envio dos Extratos")

        uploaded_files = st.file_uploader(
            "Selecione os arquivos PDF dos extratos",
            type=["pdf"],
            accept_multiple_files=True,
            help="Aceita múltiplos PDFs de qualquer banco brasileiro. Extratos com períodos sobrepostos serão automaticamente deduplicados.",
            label_visibility="collapsed",
        )

        holder_input = st.text_input(
            "Nome do Titular (opcional — será tentada a auto-detecção)",
            value=st.session_state.detected_holder or "",
            help="Informe o nome completo do titular das contas. Se deixado em branco, o sistema tentará detectá-lo automaticamente no extrato.",
            key="holder_input",
        )

        render_html('</div>')  # close plate

        # Botão Processar
        if st.button("Processar Extratos", type="primary", disabled=not uploaded_files, use_container_width=True):
            raw_all = []
            institutions = set()
            detected_holder = holder_input
            gemini_mismatches = []
            gemini_used_any = False
            failed_files = []
            total_time = 0.0
            cache_hits = 0
            local_count = 0
            gemini_count = 0

            with st.status("Processando extratos...", expanded=True) as status:
                progress = st.progress(0.0, text="Iniciando processamento paralelo...")
                total = len(uploaded_files)
                max_workers = min(6, total)
                completed_count = 0

                with ThreadPoolExecutor(max_workers=max_workers) as executor:
                    future_to_file = {
                        executor.submit(_process_single_pdf, uf, extraction_mode, gemini_ok): uf
                        for uf in uploaded_files
                    }
                    for future in as_completed(future_to_file):
                        uf = future_to_file[future]
                        try:
                            result = future.result(timeout=600)
                            if len(result) == 9:
                                (file_name, success, txs, bank, holder, error, info_gemini, elapsed, source) = result
                            else:
                                (file_name, success, txs, bank, holder, error, info_gemini) = result
                                elapsed = 0.0
                                source = "unknown"

                            completed_count += 1
                            total_time += elapsed

                            if source == "cache":
                                cache_hits += 1
                            elif source == "gemini" or info_gemini.get("used"):
                                gemini_count += 1
                                gemini_used_any = True
                                gemini_mismatches.extend(info_gemini.get("mismatches", []))
                            else:
                                local_count += 1

                            if success:
                                raw_all.extend(txs)
                                institutions.add(bank_display_name(bank))
                                if not detected_holder and holder:
                                    detected_holder = holder

                                if source == "cache":
                                    selo = "⚡"
                                elif source == "gemini" or info_gemini.get("used"):
                                    selo = "🤖"
                                else:
                                    selo = "✅"
                                status.write(f"{selo} {file_name}: {len(txs)} transações ({bank_display_name(bank)}) [{source}, {elapsed:.2f}s]")
                            else:
                                failed_files.append((file_name, error))
                                status.write(f"⚠️ {file_name}: {error}")

                            progress.progress(completed_count / total, text=f"Processado {completed_count}/{total} arquivos")
                        except TimeoutError as te:
                            completed_count += 1
                            logger.error("Timeout ao processar %s: %s", uf.name, te)
                            failed_files.append((uf.name, "Timeout: o processamento excedeu 10 minutos."))
                            status.write(f"⚠️ {uf.name}: Timeout (excedeu 10 minutos)")
                            progress.progress(completed_count / total, text=f"Processado {completed_count}/{total} arquivos")
                        except Exception as e:
                            completed_count += 1
                            logger.error("Erro inesperado ao processar %s: %s", uf.name, e)
                            failed_files.append((uf.name, str(e)))
                            status.write(f"⚠️ {uf.name}: {e}")
                            progress.progress(completed_count / total, text=f"Processado {completed_count}/{total} arquivos")

                progress.progress(1.0, text="Processamento concluído!")

                mode_label = {
                    "local": "⚡ Local Instantâneo",
                    "hybrid": "🧠 Híbrido",
                    "force_gemini": "🤖 Forçar API Gemini",
                }.get(extraction_mode, extraction_mode)
                status.update(
                    label=f"Processamento concluído! {total} arquivo(s) em {total_time:.2f}s "
                          f"(Cache: {cache_hits}, Local: {local_count}, Gemini: {gemini_count}) — Modo: {mode_label}",
                    state="complete"
                )

            # Deduplicação ANTES da revisão manual
            raw_all, duplicates_removed = deduplicate_transactions(raw_all)
            if duplicates_removed > 0:
                logger.info("Deduplicação: %d transação(ões) duplicada(s) removida(s) antes da revisão.", duplicates_removed)

            if raw_all:
                st.toast(f"✅ {len(raw_all)} transações extraídas de {total - len(failed_files)} arquivo(s) em {total_time:.2f}s", icon="✅")
            if failed_files:
                st.toast(f"⚠️ {len(failed_files)} arquivo(s) com erro", icon="⚠️")

            if gemini_used_any and gemini_mismatches:
                st.warning(f"⚠️ Gemini: {len(gemini_mismatches)} seção(ões) com somatório divergente do total impresso pelo banco. Confira a tabela de auditoria antes de confirmar.")

            if failed_files:
                with st.expander(f"⚠️ {len(failed_files)} arquivo(s) com erro — clique para detalhes"):
                    for fname, err in failed_files:
                        st.error(f"**{fname}**: {err}")
                        st.button(f"Tentar novamente: {fname}", key=f"retry_{fname}", on_click=lambda f=fname: st.rerun())

            st.session_state.raw_transactions = raw_all
            st.session_state.institutions = institutions
            st.session_state.detected_holder = detected_holder or holder_input
            st.session_state.metrics = None
            st.session_state.reviewed = False
            st.session_state.duplicates_removed = duplicates_removed
            if "review_df" in st.session_state:
                del st.session_state["review_df"]
            st.rerun()

        render_footer()
        return

    # ========================================================================
    # DADOS CARREGADOS — Exibir Etapa 2 (Validação Bruta) + Etapa 3 (Revisão)
    # ========================================================================
    raw = st.session_state.raw_transactions
    # Lê holder_input do session_state (definido no text_input com key="holder_input")
    holder_input = st.session_state.get("holder_input", "").strip()
    holder_name = holder_input or st.session_state.detected_holder or "Titular Não Identificado"
    institutions = list(st.session_state.institutions or [])

    # ---- Etapa 2: Transações Brutas ----
    with st.expander(f"🔍 Validar transações brutas extraídas ({len(raw)} lançamentos)", expanded=False):
        df_raw = pd.DataFrame([{
            "Data": t.date.strftime("%d/%m/%Y"),
            "Descrição": t.description,
            "Valor": brl(t.amount),
            "Banco": bank_display_name(t.bank) if t.bank else "-",
            "Arquivo": t.source_file or "-",
        } for t in raw])
        st.dataframe(df_raw, width="stretch", height=320, hide_index=True)

    # ---- Etapa 3: Revisão Manual ----
    st.divider()
    render_html('<div class="plate-3d" style="padding:1.5rem 1.5rem 0.5rem;">')
    st.markdown("### 2. Revisão Manual & Auditoria")
    st.caption("Linhas **Indeterminado** exigem decisão manual. Débitos ficam fora por padrão. Desmarque créditos que não sejam renda recorrente e informe o motivo.")

    # KPI Plates
    review_df = st.session_state.get("review_df")
    if not isinstance(review_df, pd.DataFrame) or review_df.empty:
        df_preview = build_review_dataframe(raw)
    else:
        df_preview = review_df
    if "review_df" not in st.session_state:
        st.session_state.review_df = df_preview

    n_credit = int((df_preview["Sinal"] == "Crédito").sum())
    n_debit = int((df_preview["Sinal"] == "Débito").sum())
    n_pending = int((df_preview["Sinal"] == "Indeterminado").sum())

    render_kpi_plates(len(df_preview), n_credit, n_debit, n_pending, holder_name)

    # Filtros compactos
    render_html('<div class="plate-3d" style="padding:1rem; margin:1rem 0;">')
    col_f1, col_f2, col_f3 = st.columns([2, 1, 1])
    with col_f1:
        search = st.text_input("🔍 Buscar descrição/favorecido", placeholder="Digite para filtrar...", label_visibility="collapsed")
    with col_f2:
        month_filter = st.selectbox("📅 Mês", ["Todos"] + sorted(df_preview["Data"].apply(lambda x: x[3:]).unique().tolist()), label_visibility="collapsed")
    with col_f3:
        status_filter = st.selectbox("🏷️ Status", ["Todos", "Créditos", "Débitos", "Pendentes de Revisão", "Excluídos"], label_visibility="collapsed")
    render_html('</div>')

    # Aplica filtros
    filtered_df = df_preview.copy()
    if search:
        filtered_df = filtered_df[filtered_df["Descrição"].str.contains(search, case=False, na=False)]
    if month_filter != "Todos":
        filtered_df = filtered_df[filtered_df["Data"].str.endswith(month_filter)]
    if status_filter == "Créditos":
        filtered_df = filtered_df[filtered_df["Sinal"] == "Crédito"]
    elif status_filter == "Débitos":
        filtered_df = filtered_df[filtered_df["Sinal"] == "Débito"]
    elif status_filter == "Pendentes de Revisão":
        filtered_df = filtered_df[filtered_df["Sinal"] == "Indeterminado"]
    elif status_filter == "Excluídos":
        filtered_df = filtered_df[filtered_df["Incluir na apuração"] == False]

    # Tabela de Revisão (st.data_editor)
    edited = st.data_editor(
        filtered_df,
        num_rows="fixed",
        width="stretch",
        height=460,
        hide_index=True,
        column_config={
            "ID": st.column_config.NumberColumn("ID", disabled=True, width="small", help="Índice único na lista bruta."),
            "Data": st.column_config.TextColumn("Data", disabled=True, width="small", help="Data do lançamento."),
            "Descrição": st.column_config.TextColumn("Descrição", disabled=True, width="large", help="Descrição completa + contraparte."),
            "Valor": st.column_config.NumberColumn(
                "Valor", disabled=True, width="medium",
                format="R$ %.2f", help="Valor em R$ (positivo=crédito, negativo=débito).",
            ),
            "Sinal": st.column_config.SelectboxColumn(
                "Sinal Detectado", disabled=True, width="medium",
                options=["Crédito", "Débito", "Indeterminado"],
                help="Direção: Crédito (entrada), Débito (saída), Indeterminado (revisão).",
            ),
            "Status": st.column_config.TextColumn("Status", disabled=True, width="medium", help="Classificação automática ou revisão manual."),
            "Incluir na apuração": st.column_config.CheckboxColumn("Incluir?", help="Marque para incluir na apuração. Débitos fora por padrão."),
            "Motivo da exclusão (manual)": st.column_config.TextColumn("Motivo", width="large", help="Motivo se excluindo um crédito automático."),
        },
        key="review_editor",
    )

    # Atualiza session_state com edição filtrada
    st.session_state.review_df.update(edited)

    # Aviso pendentes
    pendentes = int(((edited["Sinal"] == "Indeterminado") & (~edited["Incluir na apuração"])).sum())
    if pendentes:
        render_html(f'''
        <div class="status-card warning" style="margin-top:1rem;">
          <strong>⚠️ {pendentes} linha(s) indeterminada(s) sem decisão.</strong> Pelo padrão de segurança, serão EXCLUÍDAS da apuração e listadas na auditoria. Marque "Incluir?" nas que forem renda efetiva.
        </div>
        ''')

    # Barra de ação
    render_html('<div class="plate-3d" style="padding:1rem; margin-top:1rem; display:flex; align-items:center; justify-content:space-between; gap:1rem; flex-wrap:wrap;">')
    col_a1, col_a2 = st.columns([3, 1])
    with col_a1:
        st.markdown(f"**Resumo da revisão:** {n_credit} créditos automáticos • {n_debit} débitos excluídos • {n_pending} pendentes • **{pendentes} sem decisão**")
    with col_a2:
        if st.button("✅ Confirmar Revisão e Gerar Relatório", type="primary", use_container_width=True):
            manual_inclusions = set()
            manual_exclusions = {}
            full_df = st.session_state.review_df
            for _, row in full_df.iterrows():
                idx = int(row["ID"])
                t = raw[idx]
                incluir = bool(row["Incluir na apuração"])
                motivo = str(row["Motivo da exclusão (manual)"] or "").strip()
                if t.needs_review:
                    if incluir:
                        manual_inclusions.add(idx)
                    else:
                        manual_exclusions[idx] = motivo or "Não confirmada como renda pelo operador na revisão"
                else:
                    if (t.is_credit or float(t.amount) > 0) and not incluir:
                        manual_exclusions[idx] = motivo or "Excluída manualmente pelo operador"

            st.session_state.manual_inclusions = manual_inclusions
            st.session_state.manual_exclusions = manual_exclusions
            st.session_state.metrics = calculate_income_metrics(
                raw,
                holder_name=holder_name,
                manual_exclusions=manual_exclusions,
                manual_inclusions=manual_inclusions,
            )
            st.session_state.reviewed = True
            st.success("Revisão confirmada. Relatório e exportações liberados abaixo.")
            st.rerun()
    render_html('</div>')  # close action plate
    render_html('</div>')  # close main review plate

    # ========================================================================
    # ETAPA 4 — PAINEL BI & EXPORTAÇÕES
    # ========================================================================
    metrics = st.session_state.metrics
    if st.session_state.reviewed and metrics is not None:
        st.divider()

        # Header com rastreabilidade
        n_gemini = sum(1 for t in raw if getattr(t, "extraction_source", "") == "gemini")
        revisao = metrics.get("revisao_manual", {})
        info_parts = []
        if n_gemini:
            info_parts.append(f"🤖 {n_gemini} lançamento(s) via IA (Gemini)")
        if revisao:
            info_parts.append(f"Revisão: {len(revisao.get('incluidas', []))} confirmado(s) • {len(revisao.get('excluidas', []))} exclusão(ões)")
        if info_parts:
            render_html(f'<div class="plate-3d" style="padding:0.75rem 1rem; margin-bottom:1rem;"><span class="badge-tech badge-info">{" • ".join(info_parts)}</span></div>')

        # KPIs Principais 3D (4 placas)
        kpi_col1, kpi_col2, kpi_col3, kpi_col4 = st.columns(4)
        with kpi_col1:
            render_html(f'''
            <div class="kpi-plate main">
              <div class="kpi-label">Total Geral Apurado</div>
              <div class="kpi-value tabular-nums font-display">{brl(metrics["total_geral"])}</div>
              <div class="kpi-sublabel">{len(metrics.get("entradas_validas", []))} entradas válidas</div>
            </div>
            ''')
        with kpi_col2:
            num_meses = len(metrics.get("resumo_mensal", []))
            render_html(f'''
            <div class="kpi-plate credit">
              <div class="kpi-label">Média Mensal Geral</div>
              <div class="kpi-value tabular-nums font-display">{brl(metrics["media_mensal_geral"])}</div>
              <div class="kpi-sublabel">{num_meses} mês(es) no extrato</div>
            </div>
            ''')
        with kpi_col3:
            meses_completos = sum(1 for m in metrics.get("resumo_mensal", []) if m.get("dias_cobertos", 0) > 20)
            render_html(f'''
            <div class="kpi-plate info">
              <div class="kpi-label">Média Meses Completos</div>
              <div class="kpi-value tabular-nums font-display">{brl(metrics["media_meses_completos"])}</div>
              <div class="kpi-sublabel">{meses_completos} mês(es) com >20 dias cobertos</div>
            </div>
            ''')
        with kpi_col4:
            if metrics.get("resumo_mensal"):
                primeiro = metrics["resumo_mensal"][0]["month_label"]
                ultimo = metrics["resumo_mensal"][-1]["month_label"]
                periodo = f"{primeiro}–{ultimo}"
                has_gap = any(m.get("dias_cobertos", 0) == 0 for m in metrics["resumo_mensal"])
                badge_cls = "review" if has_gap else "credit"
                render_html(f'''
                <div class="kpi-plate {badge_cls}">
                  <div class="kpi-label">Cobertura do Período</div>
                  <div class="kpi-value tabular-nums font-display" style="font-size:1.25rem;">{periodo}</div>
                  <div class="kpi-sublabel">{"Lacuna detectada" if has_gap else "Período contíguo"}</div>
                </div>
                ''')
            else:
                render_html(f'''
                <div class="kpi-plate review">
                  <div class="kpi-label">Cobertura do Período</div>
                  <div class="kpi-value tabular-nums font-display" style="font-size:1.25rem;">—</div>
                  <div class="kpi-sublabel">Sem dados mensais</div>
                </div>
                ''')

        # Alerta de Lacunas
        render_gap_alert(metrics.get("resumo_mensal", []))

        # Gráficos BI (Altair) — 2 colunas
        st.markdown("### 📊 Análise Visual")
        chart_col1, chart_col2 = st.columns([3, 2])

        with chart_col1:
            render_html('<div class="altair-chart">')
            st.altair_chart(chart_monthly_entries(metrics), use_container_width=True)
            render_html('</div>')

        with chart_col2:
            render_html('<div class="altair-chart">')
            st.altair_chart(chart_exclusion_composition(metrics), use_container_width=True)
            render_html('</div>')

        # Cobertura de Dias por Mês
        if metrics.get("resumo_mensal"):
            st.markdown("### 📅 Cobertura de Dias por Mês")
            render_coverage_grid(metrics["resumo_mensal"])

        # Abas Estilo Segmented Control
        tab_resumo, tab_validas, tab_auditoria, tab_export = st.tabs([
            "📋 Resumo por Mês",
            "✅ Entradas Válidas",
            "🔍 Auditoria (Excluídos)",
            "📤 Exportações",
        ])

        with tab_resumo:
            if metrics["resumo_mensal"]:
                df_resumo = pd.DataFrame(metrics["resumo_mensal"])
                df_resumo.columns = ["Mês/Ano", "Dias Cobertos", "Qtd Entradas Válidas", "Total Válido Mensal"]
                df_resumo["Total Válido Mensal"] = df_resumo["Total Válido Mensal"].apply(brl)
                df_resumo["Status"] = df_resumo["Dias Cobertos"].apply(
                    lambda d: "✅ Completo" if d > 20 else ("⚠️ Parcial" if d > 0 else "❌ Ausente")
                )
                st.dataframe(df_resumo, width="stretch", hide_index=True,
                             column_config={
                                 "Mês/Ano": st.column_config.TextColumn(width="small"),
                                 "Dias Cobertos": st.column_config.NumberColumn(width="small"),
                                 "Qtd Entradas Válidas": st.column_config.NumberColumn(width="medium"),
                                 "Total Válido Mensal": st.column_config.TextColumn(width="medium"),
                                 "Status": st.column_config.TextColumn(width="medium"),
                             })
            else:
                st.info("Nenhum dado mensal consolidado disponível.")

        with tab_validas:
            if metrics["entradas_validas"]:
                df_validas = pd.DataFrame([{
                    "Data": t.date.strftime("%d/%m/%Y"),
                    "Descrição": t.description,
                    "Valor": brl(t.amount),
                } for t in metrics["entradas_validas"]])
                st.dataframe(df_validas, width="stretch", hide_index=True,
                             column_config={
                                 "Data": st.column_config.TextColumn(width="small"),
                                 "Descrição": st.column_config.TextColumn(width="large"),
                                 "Valor": st.column_config.TextColumn(width="medium"),
                             })
            else:
                st.info("Nenhuma entrada válida encontrada.")

        with tab_auditoria:
            if metrics["entradas_excluidas"]:
                df_exc = pd.DataFrame(metrics["entradas_excluidas"])
                df_exc["date"] = pd.to_datetime(df_exc["date"]).dt.strftime("%d/%m/%Y")
                df_exc.columns = ["Data", "Descrição Original", "Regra de Exclusão", "Valor"]
                df_exc["Valor"] = df_exc["Valor"].apply(brl)
                st.dataframe(df_exc, width="stretch", hide_index=True,
                             column_config={
                                 "Data": st.column_config.TextColumn(width="small"),
                                 "Descrição Original": st.column_config.TextColumn(width="large"),
                                 "Regra de Exclusão": st.column_config.TextColumn(width="large"),
                                 "Valor": st.column_config.TextColumn(width="medium"),
                             })
            else:
                st.info("Nenhum valor excluído.")

        with tab_export:
            st.markdown("### Exportar Relatório Executivo")
            st.caption("Gere os relatórios em PDF, Excel ou CSV para download.")
            exp_col1, exp_col2, exp_col3 = st.columns(3)

            with exp_col1:
                render_html('<div class="kpi-plate credit" style="text-align:center; padding:1.5rem;">')
                st.markdown("**Relatório Executivo PDF**")
                st.caption("Capa escura premium + páginas internas claras. KPIs, tabelas, auditoria, metodologia e autoria.")
                try:
                    with st.spinner("Gerando PDF..."):
                        pdf_buffer = generate_report(metrics, holder_name, institutions)
                        pdf_bytes = pdf_buffer.getvalue()
                    st.download_button(
                        "📄 Baixar PDF",
                        data=pdf_bytes,
                        file_name="relatorio_apuracao_renda.pdf",
                        mime="application/pdf",
                        type="primary",
                        use_container_width=True,
                    )
                except Exception as e:
                    logger.error("Erro ao gerar PDF: %s", e, exc_info=True)
                    st.error(f"Erro ao gerar PDF: {str(e)}")
                render_html('</div>')

            with exp_col2:
                render_html('<div class="kpi-plate info" style="text-align:center; padding:1.5rem;">')
                st.markdown("**Planilha Excel (.xlsx)**")
                st.caption("3 abas: Resumo_Mensal, Entradas_Validas, Auditoria_Excluídos. Valores formatados, rastreabilidade e autoria.")
                try:
                    with st.spinner("Gerando Excel..."):
                        xlsx_bytes = generate_excel(metrics, holder_name, institutions)
                    st.download_button(
                        "📊 Baixar Excel",
                        data=xlsx_bytes,
                        file_name="apuracao_renda.xlsx",
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        use_container_width=True,
                    )
                except Exception as e:
                    logger.error("Erro ao gerar Excel: %s", e, exc_info=True)
                    st.error(f"Erro ao gerar Excel: {str(e)}")
                render_html('</div>')

            with exp_col3:
                render_html('<div class="kpi-plate review" style="text-align:center; padding:1.5rem;">')
                st.markdown("**CSV Estruturado (.csv)**")
                st.caption("UTF-8-SIG, separador ';' para Excel pt-BR. Resumo, entradas, auditoria, rastreabilidade e autoria.")
                try:
                    with st.spinner("Gerando CSV..."):
                        csv_bytes = generate_csv(metrics)
                    st.download_button(
                        "📋 Baixar CSV",
                        data=csv_bytes,
                        file_name="apuracao_renda.csv",
                        mime="text/csv",
                        use_container_width=True,
                    )
                except Exception as e:
                    logger.error("Erro ao gerar CSV: %s", e, exc_info=True)
                    st.error(f"Erro ao gerar CSV: {str(e)}")
                render_html('</div>')

    # Rodapé Executivo
    render_html('''
    <div class="exec-footer" role="contentinfo">
      <div class="exec-footer-content">
        <p class="exec-footer-author">Desenvolvido por Lana Gleizi Vieira Paes</p>
        <div class="exec-footer-links">
          <a href="https://github.com/sunstrix/apuracao-renda-extratos-LANA" target="_blank" rel="noopener noreferrer" aria-label="Repositório no GitHub">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><path d="M12 0c-6.626 0-12 5.373-12 12 0 5.302 3.438 9.8 8.207 11.387.599.111.793-.261.793-.577v-2.234c-3.338.726-4.033-1.416-4.033-1.416-.546-1.387-1.333-1.756-1.333-1.756-1.089-.745.083-.729.083-.729 1.205.084 1.839 1.237 1.839 1.237 1.07 1.834 2.807 1.304 3.492.997.107-.775.418-1.305.762-1.604-2.665-.305-5.467-1.334-5.467-5.931 0-1.311.469-2.381 1.236-3.221-.124-.303-.535-1.524.117-3.176 0 0 1.008-.322 3.301 1.23.957-.266 1.983-.399 3.003-.404 1.02.005 2.047.138 3.006.404 2.291-1.552 3.297-1.23 3.297-1.23.653 1.653.242 2.874.118 3.176.77.84 1.235 1.911 1.235 3.221 0 4.609-2.807 5.624-5.479 5.921.43.372.823 1.102.823 2.222v3.293c0 .319.192.694.801.576 4.765-1.589 8.199-6.086 8.199-11.386 0-6.627-5.373-12-12-12z"/></svg>
            GitHub
          </a>
          <a href="https://github.com/sunstrix/apuracao-renda-extratos-LANA/blob/main/README.md" target="_blank" rel="noopener noreferrer" aria-label="Documentação">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 00-2 2v16a2 2 0 002 2h12a2 2 0 002-2V8z"></path><polyline points="14 2 14 8 20 8"></polyline><line x1="16" y1="13" x2="8" y2="13"></line><line x1="16" y1="17" x2="8" y2="17"></line><polyline points="10 9 9 9 8 9"></polyline></svg>
            Documentação
          </a>
        </div>
      </div>
    </div>
    ''')

def render_footer():
    """Mantido para compatibilidade (chamado no fluxo sem dados)."""
    render_html('''
    <div class="exec-footer" role="contentinfo">
      <div class="exec-footer-content">
        <p class="exec-footer-author">Desenvolvido por Lana Gleizi Vieira Paes</p>
        <div class="exec-footer-links">
          <a href="https://github.com/sunstrix/apuracao-renda-extratos-LANA" target="_blank" rel="noopener noreferrer">GitHub</a>
          <a href="https://github.com/sunstrix/apuracao-renda-extratos-LANA/blob/main/README.md" target="_blank" rel="noopener noreferrer">Documentação</a>
        </div>
      </div>
    </div>
    ''')

if __name__ == "__main__":
    main()