"""
Interface principal Streamlit da Apuração de Renda via Extratos PDF.
Fluxo (com revisão humana obrigatória antes da exportação):
upload -> extração (st.status + st.progress, PARALELA via ThreadPoolExecutor)
-> parsing por banco;
expander com TODAS as transações brutas (antes das regras);
tabela editável (st.data_editor) de revisão manual:
Sinal Detectado (Crédito / Débito / Indeterminado);
checkbox "Incluir na apuração" (pré-marcado só p/ créditos automáticos);
coluna "Motivo da exclusão (manual)";
botão "Confirmar revisão e gerar relatório" -> calculate_income_metrics()
recebendo manual_exclusions / manual_inclusions;
downloads PDF / Excel / CSV habilitados somente após a confirmação.
RODADA GEMINI (integração híbrida):
Toggle "Extração via Gemini (nuvem)" no sidebar — habilitado apenas com
GEMINI_API_KEY configurada (.env / secrets do Cloud);
Checkbox de CONSENTIMENTO explícito (LGPD): sem ele, nada sai da máquina;
Roteamento por arquivo: Gemini primeiro (se autorizado); erro da API ou
zero transações => fallback AUTOMÁTICO para o pipeline local;
Divergências do gabarito (somatórios do banco vs extração IA) viram
banner de aviso após o processamento;
Rastreabilidade: transações com extraction_source="gemini" recebem selo
🤖 na prévia de resultados.
RODADA ATUAL (CORREÇÕES CRÍTICAS):
BUG 1 FIX: render_kpi_card substituído por st.metric nativo (estilizado via
CSS externo) — elimina definitivamente o problema de HTML cru renderizado.
BUG 3 FIX: try/except explícito na geração do PDF + brl() reescrito para
suportar Decimal nativamente (sem perda de precisão).
Bug crítico da deduplicação: movida de calculate_income_metrics() para
app.py, ANTES da revisão manual. Assim os índices da tabela de revisão
correspondem aos índices reais da lista deduplicada, evitando que
decisões do operador recaiam sobre transações erradas.
Regressão regex: HOLDER_EXCLUSION_KEYWORDS revertido de 'NUs' para 'NU\\s'
(espaço após NU), restaurando filtro correto contra "NU PAGAMENTOS S.A.".
Warnings de depreciação: use_container_width substituído por width="stretch"
(compatível com Streamlit >= 1.62).
Autoria: crédito "Desenvolvido por Lana Gleizi Vieira Paes" adicionado
na hero section (topo da página), mantido também no rodapé.
CORREÇÃO: Emojis removidos de f-strings para evitar SyntaxError.
"""
import logging
import os
import re
import time
import streamlit as st
import pandas as pd
from decimal import Decimal, InvalidOperation
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError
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
from src.cache_manager import load_from_cache, save_to_cache, get_cache_stats

# CORREÇÃO: Adicionado encoding="utf-8" para evitar corrupção de caracteres (ex: "extra玢o") no console do Windows
logging.basicConfig(level=logging.INFO, encoding="utf-8")
logger = logging.getLogger(__name__)

st.set_page_config(
    page_title="Apuração de Renda - Extratos PDF",
    page_icon="💼",
    layout="wide",
    initial_sidebar_state="expanded",
)

# ---------------------------------------------------------------------------
# Carregamento de CSS externo (.streamlit/style.css)
# ---------------------------------------------------------------------------
def load_css(file_name: str) -> None:
    """Carrega arquivo CSS do diretório .streamlit/ e injeta via st.markdown."""
    css_path = os.path.join(".streamlit", file_name)
    if os.path.exists(css_path):
        with open(css_path, "r", encoding="utf-8") as f:
            st.markdown(f"<style>{f.read()}</style>", unsafe_allow_html=True)
    else:
        logger.warning("Arquivo CSS não encontrado: %s", css_path)

load_css("style.css")

# ---------------------------------------------------------------------------
# PERF-7: Regex compiladas FORA da função para evitar recompilação a cada chamada
# CORREÇÃO: 'NUs' revertido para 'NU\\s' (espaço após NU)
# ---------------------------------------------------------------------------
HOLDER_EXCLUSION_KEYWORDS = re.compile(
    r"(CPF|CNPJ|AGÊNCIA|AGENCIA|CONTA|BANCO|MOVIMENTA|SALDO|EXTRATO|NU\s|VALORES)",
    re.IGNORECASE
)

def brl(value) -> str:
    """
    Formata valor monetário em R$ com separadores pt-BR (R$ 1.234,56 / -R$ 10,00).
    BUG 3 FIX: Suporta Decimal nativamente (sem conversão para float).
    Usa non-breaking space (\u00a0) para consistência com format_currency e evitar quebra de linha no PDF.
    """
    try:
        if isinstance(value, Decimal):
            v = value
        else:
            v = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        v = Decimal('0.00')
    # Formata com 2 casas decimais - usa formatação manual para controle total
    sign = '-' if v < 0 else ''
    abs_v = abs(v)
    # Formata com separador de milhar (.) e decimal (,)
    formatted = f"{abs_v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    # Non-breaking space (\u00a0) entre R$ e valor para consistência com format_currency e evitar quebra no PDF
    return f"{sign}R$\u00a0{formatted}"

def try_detect_holder_name(text_pages) -> str:
    """
    Detecta o titular no extrato (Nubank/OCR): a linha imediatamente acima
    da linha que contém "CPF" é o nome do titular.
    PERF-7: 2 páginas + regex compilada.
    """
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

def _process_single_pdf(uploaded_file, mode: str = "local", gemini_ok: bool = False):
    """
    Processa um único PDF e retorna os resultados.
    
    Modos de extração:
    - "local": Apenas pipeline local determinístico (padrão, sem API)
    - "hybrid": Tenta local primeiro; se PDF for só imagem (sem camada de texto) E gemini_ok, usa Gemini
    - "force_gemini": Força uso do Gemini (requer gemini_ok=True) - BYPASSA CACHE LOCAL
    
    Cache: Usa cache persistente SHA-256 com versionamento automático de pipeline.
    Namespaces de cache separados por modo: "local", "gemini", "force_gemini".
    """
    info_gemini = {"used": False, "mismatches": []}
    start_time = time.perf_counter()
    
    uploaded_file.seek(0)
    pdf_bytes = uploaded_file.read()
    
    # --- Cache persistente SHA-256 ---
    # BYPASS NO MODO "force_gemini": Não verifica cache local/hibrido para forçar chamada real à API
    # O cache "force_gemini" é namespace separado e começa vazio
    cache_mode = mode
    check_cache = True
    if mode == "force_gemini":
        # No modo forçado, usa namespace "force_gemini" (separado do "gemini" normal)
        # e NÃO verifica cache para garantir chamada à API
        cache_mode = "force_gemini"
        check_cache = False
        logger.info(f"Modo FORÇAR GEMINI: Bypass de cache para {uploaded_file.name} - forçando chamada à API")
    
    if check_cache:
        cached = load_from_cache(pdf_bytes, mode=cache_mode)
        if cached is not None:
            txs, bank, holder, source_name = cached
            elapsed = time.perf_counter() - start_time
            logger.info(f"Cache hit para {uploaded_file.name}: {len(txs)} transações em {elapsed:.3f}s (modo: {cache_mode})")
            return (uploaded_file.name, True, txs, bank, holder, None, info_gemini, elapsed, "cache")
    
    # --- Determina se deve tentar Gemini ---
    use_gemini_now = False
    if mode == "force_gemini" and gemini_ok:
        use_gemini_now = True
    elif mode == "hybrid" and gemini_ok:
        # Verifica se PDF tem camada de texto
        try:
            from src.pdf_extractor import pdf_has_text
            uploaded_file.seek(0)
            if not pdf_has_text(pdf_bytes):
                logger.info(f"PDF {uploaded_file.name} sem camada de texto - tentando Gemini (modo híbrido)")
                use_gemini_now = True
        except Exception:
            pass
    
    # --- Caminho 1: Gemini (nuvem), conforme modo ---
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
            txs, data, mismatches = extract_transactions_via_gemini(
                pdf_bytes, uploaded_file.name, bank
            )
            if txs:
                holder = (data.get("titular") or "").strip() or None
                info_gemini["used"] = True
                info_gemini["mismatches"] = mismatches
                elapsed = time.perf_counter() - start_time
                # Salva no cache com namespace apropriado
                save_mode = "force_gemini" if mode == "force_gemini" else "gemini"
                save_to_cache(pdf_bytes, txs, bank, holder, uploaded_file.name, mode=save_mode)
                return (uploaded_file.name, True, txs, bank, holder, None, info_gemini, elapsed, save_mode)
            logger.warning(
                "Gemini retornou 0 transações para %s; usando fallback local.",
                uploaded_file.name,
            )
        except GeminiExtractionError as ge:
            logger.warning(
                "Gemini indisponível/erro em %s (%s); usando fallback local.",
                uploaded_file.name, ge,
            )
    
    # --- Caminho 2: pipeline local determinístico (sempre disponível) ---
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
        
        # CORREÇÃO CRÍTICA: Usa parse_statement_with_holder para capturar o titular 
        # específico do banco (ex: extract_santander_holder para Santander)
        txs, detected_holder = parse_statement_with_holder(full_text, bank=bank, source_file=uploaded_file.name)
        
        # Fallback para detecção genérica (ex: Nubank/OCR) caso o parser específico não encontre
        if not detected_holder:
            detected_holder = try_detect_holder_name(pages)
            
        elapsed = time.perf_counter() - start_time
        # Salva no cache com namespace "local"
        save_to_cache(pdf_bytes, txs, bank, detected_holder, uploaded_file.name, mode="local")
        return (uploaded_file.name, True, txs, bank, detected_holder, None, info_gemini, elapsed, "local")
    except Exception as e:
        elapsed = time.perf_counter() - start_time
        logger.error("Erro ao processar %s: %s", uploaded_file.name, e)
        return (uploaded_file.name, False, [], None, None, str(e), info_gemini, elapsed, "local_error")

def build_review_dataframe(raw) -> pd.DataFrame:
    """
    Monta a tabela de revisão manual.
    Pré-marca "Incluir" apenas para créditos automáticos.
    """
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
            "Valor": t.amount,
            "Sinal": sinal,
            "Status": status,
            "Incluir na apuração": incluir,
            "Motivo da exclusão (manual)": "",
        })
    return pd.DataFrame(rows)

# ---------------------------------------------------------------------------
# HERO SECTION (Header profissional com logo, título, autoria e badge)
# ---------------------------------------------------------------------------
def render_hero_section(extraction_mode: str = "local", gemini_ok: bool = False) -> None:
    """Renderiza o cabeçalho hero com logo SVG, título, autoria e badge de status.
    
    CORREÇÃO: HTML compacto sem indentação para evitar vazamento de código no Markdown
    (textwrap.dedent com 4+ espaços no início da linha vira bloco de código).
    Layout flex: ícone + texto à esquerda, badge à direita (alinhado no fluxo).
    """
    mode_badges = {
        "local": ("badge-info", "⚡ Modo Local Instantâneo", ""),
        "hybrid": ("badge-success" if gemini_ok else "badge-warning", "🧠 Modo Híbrido", '<span class="badge-dot"></span>' if gemini_ok else ""),
        "force_gemini": ("badge-success" if gemini_ok else "badge-danger", "🤖 Forçar API Gemini", '<span class="badge-dot"></span>' if gemini_ok else ""),
    }
    badge_class, badge_text, badge_dot = mode_badges.get(extraction_mode, ("badge-info", "Modo Local", ""))
    
    # HTML compacto - layout flex com badge no fluxo (não abaixo do ícone)
    html = (
        '<div class="app-header">'
        '<div class="app-header-content">'
        '<div class="app-header-icon" aria-label="Ícone da aplicação">'
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        '<path d="M9 12h6m-6 4h6m2 5H7a2 2 0 01-2-2V5a2 2 0 012-2h5.586a1 1 0 01.707.293l5.414 5.414a1 1 0 01.293.707V19a2 2 0 01-2 2z" stroke-linecap="round" stroke-linejoin="round"/>'
        '</svg>'
        '</div>'
        '<div class="app-header-text">'
        '<h1>Apuração de Renda via Extratos PDF</h1>'
        '<p>Consolidação inteligente, revisão humana e relatório executivo em segundos.</p>'
        '<p class="app-header-author">Desenvolvido por Lana Gleizi Vieira Paes</p>'
        '</div>'
        '</div>'
        f'<div class="badge {badge_class}" aria-label="Status do modo de extração">'
        f'{badge_dot}{badge_text}'
        '</div>'
        '</div>'
    )
    
    st.markdown(html, unsafe_allow_html=True)

def render_footer() -> None:
    """Renderiza o rodapé com autoria e links para GitHub/README.
    
    CORREÇÃO: HTML compacto sem indentação para evitar vazamento de código no Markdown.
    """
    html = (
        '<div class="app-footer">'
        '<div class="app-footer-content">'
        '<p class="app-footer-author">Desenvolvido por Lana Gleizi Vieira Paes</p>'
        '<div class="app-footer-links">'
        '<a href="https://github.com/sunstrix/apuracao-renda-extratos-LANA" target="_blank" rel="noopener noreferrer" aria-label="Repositório no GitHub">'
        '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="currentColor">'
        '<path d="M12 0c-6.626 0-12 5.373-12 12 0 5.302 3.438 9.8 8.207 11.387.599.111.793-.261.793-.577v-2.234c-3.338.726-4.033-1.416-4.033-1.416-.546-1.387-1.333-1.756-1.333-1.756-1.089-.745.083-.729.083-.729 1.205.084 1.839 1.237 1.839 1.237 1.07 1.834 2.807 1.304 3.492.997.107-.775.418-1.305.762-1.604-2.665-.305-5.467-1.334-5.467-5.931 0-1.311.469-2.381 1.236-3.221-.124-.303-.535-1.524.117-3.176 0 0 1.008-.322 3.301 1.23.957-.266 1.983-.399 3.003-.404 1.02.005 2.047.138 3.006.404 2.291-1.552 3.297-1.23 3.297-1.23.653 1.653.242 2.874.118 3.176.77.84 1.235 1.911 1.235 3.221 0 4.609-2.807 5.624-5.479 5.921.43.372.823 1.102.823 2.222v3.293c0 .319.192.694.801.576 4.765-1.589 8.199-6.086 8.199-11.386 0-6.627-5.373-12-12-12z"/>'
        '</svg>'
        'GitHub'
        '</a>'
        '<a href="https://github.com/sunstrix/apuracao-renda-extratos-LANA/blob/main/README.md" target="_blank" rel="noopener noreferrer" aria-label="Documentação">'
        '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M14 2H6a2 2 0 00-2 2v16a2 2 0 002 2h12a2 2 0 002-2V8z"></path>'
        '<polyline points="14 2 14 8 20 8"></polyline>'
        '<line x1="16" y1="13" x2="8" y2="13"></line>'
        '<line x1="16" y1="17" x2="8" y2="17"></line>'
        '<polyline points="10 9 9 9 8 9"></polyline>'
        '</svg>'
        'Documentação'
        '</a>'
        '</div>'
        '</div>'
        '</div>'
    )
    
    st.markdown(html, unsafe_allow_html=True)

def main():
    gemini_ok = gemini_available()
    
    # Inicializar extraction_mode com valor padrão (Local-First) para evitar UnboundLocalError
    # O valor será atualizado pelo seletor na sidebar
    if "extraction_mode" not in st.session_state:
        st.session_state.extraction_mode = "local"
    extraction_mode = st.session_state.extraction_mode
    
    # Hero section (com autoria no topo)
    render_hero_section(extraction_mode, gemini_ok)
    
    # ------------------------------------------------------------------ #
    # Configuração de extração: Seletor de modo (LOCAL-FIRST)
    # ------------------------------------------------------------------ #
    with st.sidebar:
        st.header("Configuração de Extração")
        
        mode_options = {
            "local": "⚡ Local Instantâneo (Sem API - Recomendado)",
            "hybrid": "🧠 Híbrido (Local + IA apenas se PDF escaneado/falhar)",
            "force_gemini": "🤖 Forçar API Gemini",
        }
        
        # Default para "local" (funciona sem API key)
        default_mode = "local"
        if not gemini_ok:
            # Se não tem API key, desabilita modos que precisam dela
            mode_options = {
                "local": "⚡ Local Instantâneo (Sem API - Recomendado)",
                "hybrid": "🧠 Híbrido (Indisponível - sem GEMINI_API_KEY)",
                "force_gemini": "🤖 Forçar API Gemini (Indisponível - sem GEMINI_API_KEY)",
            }
        
        extraction_mode = st.radio(
            "Modo de Extração",
            options=list(mode_options.keys()),
            format_func=lambda k: mode_options[k],
            index=list(mode_options.keys()).index(st.session_state.extraction_mode),
            help=(
                "⚡ Local Instantâneo: Pipeline determinístico 100% offline (PyMuPDF/pdfplumber/OCR + parsers). "
                "Mais rápido, sem dependência de rede, privacidade total.\n\n"
                "🧠 Híbrido: Usa local por padrão; aciona Gemini APENAS se PDF for imagem escaneada "
                "(sem camada de texto) E houver GEMINI_API_KEY configurada.\n\n"
                "🤖 Forçar API Gemini: Tenta Gemini em todos os PDFs. Requer GEMINI_API_KEY válida e consentimento LGPD."
            ),
            key="extraction_mode_radio",
        )
        # Sincronizar com session_state
        st.session_state.extraction_mode = extraction_mode
        
        # Consentimento LGPD para modos que usam Gemini
        consent_gemini = False
        if extraction_mode in ("hybrid", "force_gemini"):
            if not gemini_ok:
                st.error("⚠️ GEMINI_API_KEY não configurada no .env ou variáveis de ambiente. "
                         "Configure a chave para usar modos com IA.")
            else:
                consent_gemini = st.checkbox(
                    "Autorizo o envio dos PDFs à API Gemini (dados financeiros sensíveis - LGPD).",
                    value=False,
                    help="Obrigatório para qualquer uso da API Gemini. "
                         "Sem consentimento, o fluxo local será usado mesmo no modo Híbrido/Forçar.",
                )
                if not consent_gemini:
                    st.caption("⚠️ Sem consentimento LGPD, o fluxo local será usado.")
        
        # Determina se Gemini será realmente usado
        use_gemini = consent_gemini and extraction_mode in ("hybrid", "force_gemini") and gemini_ok
        
        if not gemini_ok and extraction_mode != "local":
            st.caption("💡 Configure GEMINI_API_KEY no arquivo .env para habilitar modos com IA.")
        
        # Info de cache
        with st.expander("📦 Cache & Performance", expanded=False):
            stats = get_cache_stats()
            st.caption(f"Entradas em cache: {stats['entries']} | Tamanho: {stats['total_size_mb']} MB")
            if st.button("Limpar Cache", help="Remove todos os caches persistentes (SHA-256)"):
                from src.cache_manager import clear_cache
                cleared = clear_cache()
                st.success(f"Cache limpo: {cleared} entradas removidas.")
                st.rerun()
        
    for key, default in (("raw_transactions", None), ("metrics", None),
                         ("detected_holder", ""), ("institutions", None),
                         ("reviewed", False),
                         ("manual_inclusions", set()), ("manual_exclusions", {}),
                         ("duplicates_removed", 0)):
        if key not in st.session_state:
            st.session_state[key] = default
            
    uploaded_files = st.file_uploader(
        "Selecione os arquivos PDF dos extratos",
        type=["pdf"],
        accept_multiple_files=True,
        help="Aceita múltiplos PDFs de qualquer banco brasileiro. Extratos com períodos sobrepostos serão automaticamente deduplicados.",
    )
    
    holder_input = st.text_input(
        "Nome do Titular (opcional - será tentada a auto-detecção)",
        value=st.session_state.detected_holder or "",
        help="Informe o nome completo do titular das contas. Se deixado em branco, o sistema tentará detectá-lo automaticamente no extrato.",
    )
    
    # ------------------------------------------------------------------ #
    # Etapa 1: extração + parsing (com status/progresso e PARALELIZAÇÃO)
    # ------------------------------------------------------------------ #
    if st.button("Processar Extratos", type="primary", disabled=not uploaded_files):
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
                        # Nova tupla: (file_name, success, txs, bank, holder, error, info_gemini, elapsed, source)
                        # CORREÇÃO: Adicionado timeout de 10 minutos (600s) para evitar travamento infinito
                        result = future.result(timeout=600)
                        if len(result) == 9:
                            (file_name, success, txs, bank, holder, error, info_gemini, elapsed, source) = result
                        else:
                            # Compatibilidade com versão antiga (sem elapsed, source)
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
                            
                            # Ícone por fonte
                            if source == "cache":
                                selo = "⚡"  # cache hit
                            elif source == "gemini" or info_gemini.get("used"):
                                selo = "\U0001F916"  # 🤖
                            else:
                                selo = "\u2705"  # ✅
                            
                            status.write(f"{selo} {file_name}: {len(txs)} transações ({bank_display_name(bank)}) [{source}, {elapsed:.2f}s]")
                        else:
                            failed_files.append((file_name, error))
                            status.write(f"\u26A0\uFE0F {file_name}: {error}")  # ⚠️
                        
                        progress.progress(
                            completed_count / total,
                            text=f"Processado {completed_count}/{total} arquivos"
                        )
                    except TimeoutError as te:
                        completed_count += 1
                        logger.error("Timeout ao processar %s: %s", uf.name, te)
                        failed_files.append((uf.name, "Timeout: o processamento excedeu 10 minutos."))
                        status.write(f"\u26A0\uFE0F {uf.name}: Timeout (excedeu 10 minutos)")
                        progress.progress(
                            completed_count / total,
                            text=f"Processado {completed_count}/{total} arquivos"
                        )
                    except Exception as e:
                        completed_count += 1
                        logger.error("Erro inesperado ao processar %s: %s", uf.name, e)
                        failed_files.append((uf.name, str(e)))
                        status.write(f"\u26A0\uFE0F {uf.name}: {e}")
                        progress.progress(
                            completed_count / total,
                            text=f"Processado {completed_count}/{total} arquivos"
                        )
            progress.progress(1.0, text="Processamento concluído!")
            
            # Mensagem de resumo com tempo total
            mode_label = mode_options.get(extraction_mode, extraction_mode)
            status.update(
                label=f"Processamento concluído! {total} arquivo(s) em {total_time:.2f}s "
                      f"(Cache: {cache_hits}, Local: {local_count}, Gemini: {gemini_count}) — Modo: {mode_label}",
                state="complete"
            )
            
        # CORREÇÃO CRÍTICA: Deduplicação ANTES da revisão manual
        raw_all, duplicates_removed = deduplicate_transactions(raw_all)
        if duplicates_removed > 0:
            logger.info(
                "Deduplicação: %d transação(ões) duplicada(s) removida(s) antes da revisão.",
                duplicates_removed
            )
            
        if raw_all:
            st.toast(f"\u2705 {len(raw_all)} transações extraídas de {total - len(failed_files)} arquivo(s) em {total_time:.2f}s", icon="\u2705")
        if failed_files:
            st.toast(f"\u26A0\uFE0F {len(failed_files)} arquivo(s) com erro", icon="\u26A0\uFE0F")
            
        if gemini_used_any and gemini_mismatches:
            st.warning(
                f"\u26A0\uFE0F Gemini: {len(gemini_mismatches)} seção(ões) com somatório divergente "
                "do total impresso pelo banco. Confira a tabela de auditoria antes de confirmar."
            )
            
        if failed_files:
            with st.expander(f"\u26A0\uFE0F {len(failed_files)} arquivo(s) com erro — clique para detalhes"):
                for fname, err in failed_files:
                    st.error(f"**{fname}**: {err}")
                    st.button(
                        f"Tentar novamente: {fname}",
                        key=f"retry_{fname}",
                        on_click=lambda f=fname: st.rerun(),
                    )
                    
        st.session_state.raw_transactions = raw_all
        st.session_state.institutions = institutions
        st.session_state.detected_holder = detected_holder or holder_input
        st.session_state.metrics = None
        st.session_state.reviewed = False
        st.session_state.duplicates_removed = duplicates_removed
        if "review_df" in st.session_state:
            del st.session_state["review_df"]
            
    raw = st.session_state.raw_transactions
    if raw is None:
        render_footer()
        return
    if not raw:
        st.error("Nenhuma transação pôde ser extraída dos arquivos fornecidos.")
        render_footer()
        return
        
    holder_name = holder_input or st.session_state.detected_holder or "Titular Não Identificado"
    institutions = list(st.session_state.institutions or [])
    
    # ------------------------------------------------------------------ #
    # Etapa 2: transações brutas (antes das regras) para validação visual
    # ------------------------------------------------------------------ #
    with st.expander(f"Validar transações brutas extraídas ({len(raw)} lançamentos)"):
        df_raw = pd.DataFrame([{
            "Data": t.date.strftime("%d/%m/%Y"),
            "Descrição": t.description,
            "Valor": brl(t.amount),
            "Banco": bank_display_name(t.bank) if t.bank else "-",
            "Arquivo": t.source_file or "-",
        } for t in raw])
        st.dataframe(df_raw, width="stretch", height=320)
        
    # ------------------------------------------------------------------ #
    # Etapa 3: revisão manual obrigatória (st.data_editor melhorado)
    # ------------------------------------------------------------------ #
    st.divider()
    st.subheader("Revisão Manual — obrigatória antes da exportação")
    st.caption(
        "Linhas 'Indeterminado' tiveram sinal indeterminado pelo parser: decida manualmente. "
        "Débitos ficam fora por padrão. Desmarque créditos que NÃO sejam renda "
        "recorrente (ex.: Pix de parente) e informe o motivo na última coluna."
    )
    
    if "review_df" not in st.session_state:
        st.session_state.review_df = build_review_dataframe(raw)
        
    df_preview = st.session_state.review_df
    n_credit = int((df_preview["Sinal"] == "Crédito").sum())
    n_debit = int((df_preview["Sinal"] == "Débito").sum())
    n_pending = int((df_preview["Sinal"] == "Indeterminado").sum())
    
    col_res1, col_res2, col_res3, col_res4 = st.columns(4)
    col_res1.metric("Total de Linhas", len(df_preview))
    col_res2.metric("Créditos Automáticos", n_credit)
    col_res3.metric("Débitos (excluídos)", n_debit)
    col_res4.metric("Pendentes de Revisão", n_pending)
    
    edited = st.data_editor(
        st.session_state.review_df,
        num_rows="fixed",
        width="stretch",
        height=420,
        column_config={
            "ID": st.column_config.NumberColumn(
                "ID",
                disabled=True,
                width="small",
                help="Índice único da transação na lista bruta.",
            ),
            "Data": st.column_config.TextColumn(
                "Data",
                disabled=True,
                width="small",
                help="Data do lançamento conforme extraída do extrato.",
            ),
            "Descrição": st.column_config.TextColumn(
                "Descrição",
                disabled=True,
                width="large",
                help="Descrição completa do lançamento + contraparte (se visível).",
            ),
            "Valor": st.column_config.NumberColumn(
                "Valor",
                disabled=True,
                format="R$ %.2f",
                width="small",
                help="Valor do lançamento em R$ (positivo para créditos, negativo para débitos).",
            ),
            "Sinal": st.column_config.SelectboxColumn(
                "Sinal Detectado",
                disabled=True,
                width="small",
                options=["Crédito", "Débito", "Indeterminado"],
                help="Direção do lançamento: Crédito (entrada), Débito (saída) ou Indeterminado (requer revisão manual).",
            ),
            "Status": st.column_config.TextColumn(
                "Status",
                disabled=True,
                width="medium",
                help="Status da classificação: Automático (crédito/débito) ou Revisão manual obrigatória (indeterminado).",
            ),
            "Incluir na apuração": st.column_config.CheckboxColumn(
                "Incluir na apuração",
                help="Marque para incluir este lançamento na apuração de renda. Débitos ficam fora por padrão.",
            ),
            "Motivo da exclusão (manual)": st.column_config.TextColumn(
                "Motivo da exclusão (manual)",
                help="Informe o motivo caso esteja excluindo um crédito que seria automaticamente incluído.",
            ),
        },
        key="review_editor",
    )
    
    pendentes = int(
        ((edited["Sinal"].astype(str) == "Indeterminado")
         & (~edited["Incluir na apuração"])).sum()
    )
    if pendentes:
        st.warning(
            f"\u26A0\uFE0F {pendentes} linha(s) indeterminada(s) sem decisão. Pelo padrão de "
            "segurança, elas serão EXCLUÍDAS da apuração e listadas na auditoria. "
            "Marque 'Incluir na apuração' nas que forem renda efetiva."
        )
        
    if st.button("Confirmar Revisão e Gerar Relatório", type="primary"):
        manual_inclusions = set()
        manual_exclusions = {}
        for _, row in edited.iterrows():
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
        
    # ------------------------------------------------------------------ #
    # Etapa 4: resultados + exportações (em TABS para reduzir rolagem)
    # ------------------------------------------------------------------ #
    metrics = st.session_state.metrics
    if st.session_state.reviewed and metrics is not None:
        st.divider()
        st.subheader("Prévia dos Resultados")
        
        n_gemini = sum(1 for t in raw if getattr(t, "extraction_source", "") == "gemini")
        revisao = metrics.get("revisao_manual", {})
        if n_gemini or revisao:
            info_parts = []
            if n_gemini:
                info_parts.append(f"\U0001F916 {n_gemini} lançamento(s) via IA (Gemini)")
            if revisao:
                info_parts.append(
                    f"Revisão: {len(revisao.get('incluidas', []))} confirmado(s) • "
                    f"{len(revisao.get('excluidas', []))} exclusão(ões)"
                )
            st.caption(" • ".join(info_parts))
            
        col_kpi1, col_kpi2, col_kpi3 = st.columns(3)
        with col_kpi1:
            st.metric(
                label="Total Geral Apurado",
                value=brl(metrics["total_geral"]),
                help="Soma de todas as entradas válidas",
            )
        with col_kpi2:
            st.metric(
                label="Média Mensal Geral",
                value=brl(metrics["media_mensal_geral"]),
                help="Total / número de meses com lançamentos",
            )
        with col_kpi3:
            st.metric(
                label="Média Meses Completos",
                value=brl(metrics["media_meses_completos"]),
                help="Total / meses com >20 dias cobertos",
            )
            
        tab_resumo, tab_validas, tab_auditoria, tab_export = st.tabs([
            "Resumo por Mês",
            "Entradas Válidas",
            "Auditoria",
            "Exportações",
        ])
        
        with tab_resumo:
            if metrics["resumo_mensal"]:
                df_resumo = pd.DataFrame(metrics["resumo_mensal"])
                df_resumo.columns = ["Mês/Ano", "Dias Cobertos", "Qtd Entradas Válidas", "Total Válido Mensal"]
                # Formatar valores em R$ brasileiro
                df_resumo["Total Válido Mensal"] = df_resumo["Total Válido Mensal"].apply(brl)
                st.dataframe(df_resumo, width="stretch")
            else:
                st.info("Nenhum dado mensal consolidado disponível.")
                
        with tab_validas:
            if metrics["entradas_validas"]:
                df_validas = pd.DataFrame([{
                    "Data": t.date.strftime("%d/%m/%Y"),
                    "Descrição": t.description,
                    "Valor": brl(t.amount),
                } for t in metrics["entradas_validas"]])
                st.dataframe(df_validas, width="stretch")
            else:
                st.info("Nenhuma entrada válida encontrada.")
                
        with tab_auditoria:
            if metrics["entradas_excluidas"]:
                df_exc = pd.DataFrame(metrics["entradas_excluidas"])
                df_exc["date"] = pd.to_datetime(df_exc["date"]).dt.strftime("%d/%m/%Y")
                df_exc.columns = ["Data", "Descrição Original", "Regra de Exclusão", "Valor"]
                # Formatar valores em R$ brasileiro
                df_exc["Valor"] = df_exc["Valor"].apply(brl)
                st.dataframe(df_exc, width="stretch", column_config={
                    "Data": st.column_config.TextColumn("Data", width="small"),
                    "Descrição Original": st.column_config.TextColumn("Descrição Original", width="large"),
                    "Regra de Exclusão": st.column_config.TextColumn("Regra de Exclusão", width="large"),
                    "Valor": st.column_config.TextColumn("Valor", width="small"),
                })
            else:
                st.info("Nenhum valor excluído.")
                
        with tab_export:
            st.subheader("Relatório Executivo e Exportações")
            st.caption("Gere os relatórios em PDF, Excel ou CSV para download.")
            col_pdf, col_xlsx, col_csv = st.columns(3)
            
            with col_pdf:
                try:
                    with st.spinner("Gerando PDF..."):
                        pdf_buffer = generate_report(metrics, holder_name, institutions)
                        pdf_bytes = pdf_buffer.getvalue()
                    st.download_button(
                        "Gerar Relatório PDF",
                        data=pdf_bytes,
                        file_name="relatorio_apuracao_renda.pdf",
                        mime="application/pdf",
                        type="primary",
                        width="stretch",
                    )
                except Exception as e:
                    logger.error("Erro ao gerar PDF: %s", e, exc_info=True)
                    st.error(f"Erro ao gerar PDF: {str(e)}")
                    
            with col_xlsx:
                try:
                    with st.spinner("Gerando Excel..."):
                        xlsx_bytes = generate_excel(metrics, holder_name, institutions)
                    st.download_button(
                        "Baixar Excel",
                        data=xlsx_bytes,
                        file_name="apuracao_renda.xlsx",
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        width="stretch",
                    )
                except Exception as e:
                    logger.error("Erro ao gerar Excel: %s", e, exc_info=True)
                    st.error(f"Erro ao gerar Excel: {str(e)}")
                    
            with col_csv:
                try:
                    with st.spinner("Gerando CSV..."):
                        csv_bytes = generate_csv(metrics)
                    st.download_button(
                        "Baixar CSV",
                        data=csv_bytes,
                        file_name="apuracao_renda.csv",
                        mime="text/csv",
                        width="stretch",
                    )
                except Exception as e:
                    logger.error("Erro ao gerar CSV: %s", e, exc_info=True)
                    st.error(f"Erro ao gerar CSV: {str(e)}")
                    
    render_footer()

if __name__ == "__main__":
    main()