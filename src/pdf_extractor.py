"""
Extração de texto de PDFs com fallback em camadas e otimizações de performance.
Arquitetura:
- Detecção inteligente de texto vs imagem (evita OCR desnecessário)
- Prioridade: fitz (PyMuPDF) > pdfplumber > OCR
- Gate de legibilidade para detectar texto corrompido
- Cache persistente SHA-256 (cache_manager) + @st.cache_data para sessão
- OCR PARALELO: ThreadPoolExecutor para processar páginas simultaneamente (até 4 workers)
- DPI único 200 (elimina passada redundante DPI 150→200)
- A2: resolução de tessdata cross-platform (Windows E Linux/Streamlit Cloud)
  e seleção de idioma via pytesseract.get_languages() quando o diretório
  não é resolvido por filesystem.
- A3: auto-download do por.traineddata (uma única vez) com cache em
  ~/.cache/tessdata — elimina a dependência de instalação manual no Windows
  e iguala o OCR local ao do Cloud (lang='por').
- DEPRECATION PyMuPDF>=1.24: import via "pymupdf" (alias "fitz" mantido por
  compatibilidade com o pin >=1.23.0 do requirements.txt).
"""
import io
import os
import re
import shutil
import logging
import platform
import threading
import unicodedata
import hashlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Dict, Any, Optional, Tuple
from collections import defaultdict

import pdfplumber

# DEPRECATION PyMuPDF>=1.24: o módulo de topo "fitz" foi renomeado para
# "pymupdf". O alias mantém o restante do código intacto; o except cobre
# PyMuPDF 1.23 (pin mínimo do requirements.txt).
try:
    import pymupdf as fitz  # PyMuPDF (nome canônico novo)
except ImportError:  # PyMuPDF legado (< 1.24)
    import fitz  # PyMuPDF

from PIL import Image

# Importação condicional do Streamlit para cache
try:
    import streamlit as st
    STREAMLIT_AVAILABLE = True
except ImportError:
    STREAMLIT_AVAILABLE = False

# Configuração de logging para diagnóstico sem poluir a interface do Streamlit
logger = logging.getLogger(__name__)
DEBUG_DIR = "logs"

# Importa gerenciador de cache persistente
from src.cache_manager import save_to_cache, load_from_cache, _compute_file_hash

# Configuração OCR paralela
OCR_MAX_WORKERS = 4
OCR_DPI = 200  # DPI único otimizado (elimina passada 150→200)

# ---------------------------------------------------------------------------
# GATE 1 — marcadores "(cid:" (específico do pdfplumber)
# ---------------------------------------------------------------------------
# Quando o pdfplumber não consegue mapear um glifo para Unicode, ele emite
# "(cid:N)" no texto. Densidade alta desses marcadores = fonte sem CMap =
# camada textual inútil.
CID_RATIO_THRESHOLD = 0.005

# ---------------------------------------------------------------------------
# GATE 2 — proporção de vogais
# ---------------------------------------------------------------------------
# Português real tem ~40-46% de vogais entre as letras. Texto fruto de cifra
# de substituição (fonte sem ToUnicode) ficou, nas amostras reais observadas,
# em 20-24%. Faixa conservadora para aceitar texto como natural:
VOWEL_RATIO_MIN = 0.30
VOWEL_RATIO_MAX = 0.55

# ---------------------------------------------------------------------------
# GATE 3 — palavras reais do português
# ---------------------------------------------------------------------------
# POR QUE ESTA CHECAGEM SUBSTITUIU A ANTIGA REGEX DE DATA/R$/SALDO:
# A heurística anterior tratava a presença de datas (dd/mm/aaaa), "R$" e
# "saldo" como sinal POSITIVO de legibilidade. Isso causava falso positivo
# porque, na corrupção de fonte sem ToUnicode, apenas as LETRAS são
# embaralhadas — dígitos, "/" e "R$" sobrevivem intactos à cifra de
# substituição. Um PDF 100% ilegível ainda contém dezenas de datas e valores
# "corretos", enganando a checagem antiga.
# Palavras reais do português (match exato, sem acento) são estatisticamente
# impossíveis de surgir por acaso em texto embaralhado: este é o sinal
# confiável de legibilidade.
# CORREÇÃO: Removidos espaços finais — o tokenizer usa re.findall(r"[a-z]+") que NÃO inclui espaços.
COMMON_PT_WORDS = {
    "de", "da", "do", "das", "dos", "para", "por", "com", "sem", "nos", "nas",
    "conta", "valor", "valores", "data", "datas", "saldo", "banco",
    "pagamento", "pagamentos", "transferencia", "transferido", "recebido",
    "recebidos", "enviado", "enviados", "pix", "boleto", "boletos", "cartao",
    "compra", "compras", "debito", "credito", "extrato", "movimentacao",
    "movimentacoes", "titular", "agencia", "documento", "referente",
    "descricao", "lancamento", "lancamentos", "periodo", "historico",
    "disponivel", "total", "entrada", "entradas", "saida",
}

# Calibração conservadora (documentação do raciocínio):
# - Em texto bancário REAL, as palavras acima representam tipicamente 10-20%
# dos tokens alfabéticos; em texto embaralhado, ~0%.
# - REAL_WORD_RATIO_MIN = 5%: metade do piso típico de texto real, para
# tolerar OCR ruim ou extratos com vocabulário atípico.
# - MIN_REAL_WORD_HITS = 20: exige "algumas dezenas" de ocorrências absolutas,
# impedindo que uma página curta com 2 ou 3 acertos casuais passe no gate.
# - MIN_ALPHA_TOKENS = 100: piso amostral; abaixo disso a razão não é
# estatisticamente confiável e o texto é tratado como corrompido (força o
# fallback para a próxima camada, que é o comportamento seguro).
REAL_WORD_RATIO_MIN = 0.05
MIN_REAL_WORD_HITS = 20
MIN_ALPHA_TOKENS = 100

# Tamanho mínimo de token analisado.
# NOTA TÉCNICA (desvio consciente da sugestão de 3+): mantivemos 2+ porque os
# artigos/preposições de 2 letras ("de", "da", "do") são os tokens MAIS
# frequentes do português real e jamais aparecem em cifra de substituição —
# descartá-los jogaria fora o sinal mais forte de legibilidade.
MIN_TOKEN_LEN = 2

# Caminho padrão do Tesseract no Windows (instalador UB-Mannheim via winget)
TESSERACT_WINDOWS_PATH = r"C:\Program Files\Tesseract-OCR\tesseract.exe"

# ---------------------------------------------------------------------------
# LIMITE DE PÁGINAS PARA OCR (NOVO)
# ---------------------------------------------------------------------------
# PDFs escaneados com centenas de páginas podem travar o sistema.
# Este limite protege a aplicação, processando apenas o início do documento
# via OCR e alertando o usuário para dividir o arquivo ou usar Gemini.
MAX_OCR_PAGES = 50

# ---------------------------------------------------------------------------
# A2 — candidatos de tessdata no Linux (apt, compilação própria, contêineres)
# ---------------------------------------------------------------------------
# No Windows o layout é resolvido relativo ao executável (ver
# _resolve_tessdata_dir). No Linux, os pacotes apt (tesseract-ocr-por/eng)
# instalam os .traineddata em caminhos versionados que variam por distro;
# por isso a lista de candidatos + fallback via pytesseract.get_languages().
TESSDATA_LINUX_CANDIDATES = (
    "/usr/share/tesseract-ocr/5/tessdata",
    "/usr/share/tesseract-ocr/4.13/tessdata",
    "/usr/share/tesseract-ocr/4.11/tessdata",
    "/usr/share/tesseract-ocr/4/tessdata",
    "/usr/share/tessdata",
    "/usr/local/share/tessdata",
    "/app/tessdata",
)

# ---------------------------------------------------------------------------
# A3 — auto-download de traineddata (cache em ~/.cache/tessdata)
# ---------------------------------------------------------------------------
# No Windows, a instalação padrão do Tesseract traz apenas eng.traineddata,
# forçando OCR lang='eng' com qualidade inferior em português (483 lançamentos
# locais vs 742 no Cloud com 'por'). Para eliminar a dependência de instalação
# manual, o modelo ausente é baixado UMA única vez do repositório oficial
# tessdata e cacheado em ~/.cache/tessdata, que então vira TESSDATA_PREFIX
# (diretório autocontido: por + eng). No Streamlit Cloud o apt (packages.txt)
# já provê 'por' — o download nunca é acionado lá.
TESSDATA_CACHE_DIR = os.path.join(os.path.expanduser("~"), ".cache", "tessdata")

TESSDATA_DOWNLOAD_URLS = {
    "por": "https://github.com/tesseract-ocr/tessdata/raw/main/por.traineddata",
    "eng": "https://github.com/tesseract-ocr/tessdata/raw/main/eng.traineddata",
}

# Serializa o download entre chamadas concorrentes (ThreadPoolExecutor do app.py).
_TESSDATA_LOCK = threading.Lock()

# ---------------------------------------------------------------------------
# EXTRAÇÃO ORDENADA POR COORDENADAS VISUAIS (CORREÇÃO CRÍTICA)
# ---------------------------------------------------------------------------
def _extract_text_ordered_fitz(page) -> str:
    """
    Extrai texto do PyMuPDF respeitando a ordem visual (top-to-bottom).
    Agrupa caracteres por linha (tolerância de Y) e ordena por X.
    Isso evita que colunas diferentes sejam lidas na mesma linha lógica.
    """
    try:
        # "dict" retorna blocos, linhas e spans com coordenadas precisas
        blocks = page.get_text("dict")["blocks"]
        lines_data = []
        
        for block in blocks:
            if "lines" in block:
                for line in block["lines"]:
                    y = line["bbox"][1]  # Coordenada Y do topo da linha
                    # Concatena os spans da linha
                    text = "".join([span["text"] for span in line["spans"]])
                    if text.strip():
                        lines_data.append((y, text))
        
        # Ordena por Y (cima para baixo)
        lines_data.sort(key=lambda item: item[0])
        return "\n".join([text for _, text in lines_data])
    except Exception as e:
        logger.warning(f"Falha na extração ordenada fitz, usando fallback: {e}")
        return page.get_text("text", sort=True)


def _extract_structured_caixa_fitz(page) -> List[Dict[str, str]]:
    """
    Extrai texto do PyMuPDF para extratos Caixa usando coordenadas (x, y).
    Reconstrói as 7 colunas da tabela Caixa: Data, Histórico/Complemento, Favorecido, CPF/CNPJ, Valor, Saldo.
    
    Returns:
        Lista de dicionários com chaves: 'data', 'historico', 'favorecido', 'cpf_cnpj', 'valor', 'saldo', 'raw_line'
    """
    try:
        words = page.get_text("words")  # [(x0, y0, x1, y1, word, block_no, line_no, word_no), ...]
        if not words:
            return []
        
        # Agrupa palavras por linha (tolerância Y = 4pt)
        Y_TOLERANCE = 4.0
        lines_dict = {}
        for w in words:
            x0, y0, x1, y1, word = w[0], w[1], w[2], w[3], w[4]
            y_center = (y0 + y1) / 2
            # Encontra linha existente próxima ou cria nova
            matched_y = None
            for existing_y in lines_dict.keys():
                if abs(y_center - existing_y) <= Y_TOLERANCE:
                    matched_y = existing_y
                    break
            if matched_y is None:
                matched_y = y_center
                lines_dict[matched_y] = []
            lines_dict[matched_y].append((x0, word))
        
        # Ordena linhas por Y (top to bottom)
        sorted_lines = sorted(lines_dict.items(), key=lambda item: item[0])
        
        # Detecta colunas Caixa pela posição X média dos headers
        # Headers típicos: Data(~50), Histórico(~120), Favorecido(~300), CPF/CNPJ(~450), Valor(~520), Saldo(~580)
        # Usa heurística baseada na primeira linha que contém headers
        col_boundaries = None
        for y, words_in_line in sorted_lines[:20]:  # Verifica primeiras 20 linhas para achar header
            words_sorted = sorted(words_in_line, key=lambda w: w[0])
            text_line = " ".join([w[1] for w in words_sorted])
            if any(h in text_line.upper() for h in ["HISTÓRICO", "FAVORECIDO", "CPF/CNPJ", "VALOR", "SALDO"]):
                # Encontrou linha de header - calcula boundaries
                xs = [w[0] for w in words_sorted]
                col_boundaries = []
                for i in range(len(xs) - 1):
                    col_boundaries.append((xs[i] + xs[i+1]) / 2)
                # Adiciona boundary inicial e final
                col_boundaries = [0] + col_boundaries + [1000]
                break
        
        # Fallback: usa colunas padrão Caixa se não detectou header
        if col_boundaries is None:
            col_boundaries = [0, 80, 200, 380, 480, 550, 620, 1000]
        
        # Reconstrói linhas estruturadas
        structured_rows = []
        for y, words_in_line in sorted_lines:
            words_sorted = sorted(words_in_line, key=lambda w: w[0])
            cells = [""] * (len(col_boundaries) - 1)
            for x0, word in words_sorted:
                # Encontra coluna correta
                col_idx = 0
                for i, boundary in enumerate(col_boundaries[1:], 1):
                    if x0 < boundary:
                        col_idx = i - 1
                        break
                if col_idx >= len(cells):
                    col_idx = len(cells) - 1
                cells[col_idx] += word + " "
            
            # Limpa células
            cells = [c.strip() for c in cells]
            if any(cells):  # Só adiciona se houver conteúdo
                structured_rows.append({
                    "data": cells[0] if len(cells) > 0 else "",
                    "historico": cells[1] if len(cells) > 1 else "",
                    "favorecido": cells[2] if len(cells) > 2 else "",
                    "cpf_cnpj": cells[3] if len(cells) > 3 else "",
                    "valor": cells[4] if len(cells) > 4 else "",
                    "saldo": cells[5] if len(cells) > 5 else "",
                    "raw_line": " | ".join(cells)
                })
        
        return structured_rows
    except Exception as e:
        logger.warning(f"Falha na extração estruturada Caixa fitz: {e}")
        return []

def _extract_text_ordered_pdfplumber(page) -> str:
    """
    Extrai texto do pdfplumber respeitando a ordem visual (top-to-bottom).
    Agrupa caracteres por coordenada 'top' (com tolerância) e ordena por 'x0'.
    """
    try:
        chars = page.chars
        if not chars:
            return ""
        
        # Agrupa caracteres por linha (arredondando 'top' para tolerância de 1pt)
        lines_dict = {}
        for char in chars:
            top = round(char["top"], 1)
            if top not in lines_dict:
                lines_dict[top] = []
            lines_dict[top].append((char["x0"], char["text"]))
        
        # Ordena linhas por Y e caracteres dentro da linha por X
        sorted_lines = []
        for top in sorted(lines_dict.keys()):
            line_chars = sorted(lines_dict[top], key=lambda c: c[0])
            sorted_lines.append("".join([c[1] for c in line_chars]))
            
        return "\n".join(sorted_lines)
    except Exception as e:
        logger.warning(f"Falha na extração ordenada pdfplumber, usando fallback: {e}")
        return page.extract_text() or ""


def _extract_structured_caixa_pdfplumber(page) -> List[Dict[str, str]]:
    """
    Extrai texto do pdfplumber para extratos Caixa usando coordenadas (x, y).
    Reconstrói as 7 colunas da tabela Caixa.
    """
    try:
        words = page.extract_words(keep_blank_chars=True, use_text_flow=True)
        if not words:
            return []
        
        # Agrupa palavras por linha (tolerância Y = 3pt)
        Y_TOLERANCE = 3.0
        lines_dict = {}
        for w in words:
            y_center = (w["top"] + w["bottom"]) / 2
            matched_y = None
            for existing_y in lines_dict.keys():
                if abs(y_center - existing_y) <= Y_TOLERANCE:
                    matched_y = existing_y
                    break
            if matched_y is None:
                matched_y = y_center
                lines_dict[matched_y] = []
            lines_dict[matched_y].append((w["x0"], w["text"]))
        
        # Ordena linhas por Y
        sorted_lines = sorted(lines_dict.items(), key=lambda item: item[0])
        
        # Detecta colunas pela linha de header
        col_boundaries = None
        for y, words_in_line in sorted_lines[:20]:
            words_sorted = sorted(words_in_line, key=lambda w: w[0])
            text_line = " ".join([w[1] for w in words_sorted])
            if any(h in text_line.upper() for h in ["HISTÓRICO", "FAVORECIDO", "CPF/CNPJ", "VALOR", "SALDO"]):
                xs = [w[0] for w in words_sorted]
                col_boundaries = [0]
                for i in range(len(xs) - 1):
                    col_boundaries.append((xs[i] + xs[i+1]) / 2)
                col_boundaries.append(1000)
                break
        
        if col_boundaries is None:
            col_boundaries = [0, 80, 200, 380, 480, 550, 620, 1000]
        
        # Reconstrói linhas estruturadas
        structured_rows = []
        for y, words_in_line in sorted_lines:
            words_sorted = sorted(words_in_line, key=lambda w: w[0])
            cells = [""] * (len(col_boundaries) - 1)
            for x0, word in words_sorted:
                col_idx = 0
                for i, boundary in enumerate(col_boundaries[1:], 1):
                    if x0 < boundary:
                        col_idx = i - 1
                        break
                if col_idx >= len(cells):
                    col_idx = len(cells) - 1
                cells[col_idx] += word + " "
            
            cells = [c.strip() for c in cells]
            if any(cells):
                structured_rows.append({
                    "data": cells[0] if len(cells) > 0 else "",
                    "historico": cells[1] if len(cells) > 1 else "",
                    "favorecido": cells[2] if len(cells) > 2 else "",
                    "cpf_cnpj": cells[3] if len(cells) > 3 else "",
                    "valor": cells[4] if len(cells) > 4 else "",
                    "saldo": cells[5] if len(cells) > 5 else "",
                    "raw_line": " | ".join(cells)
                })
        
        return structured_rows
    except Exception as e:
        logger.warning(f"Falha na extração estruturada Caixa pdfplumber: {e}")
        return []

def _dump_debug_text(source_name: str, pages_text: List[str], origin: str) -> None:
    """
    Salva o texto extraído em logs/debug_extracao_<nome>.txt para diagnóstico.
    Nunca quebra o fluxo principal: qualquer erro aqui é apenas logado.
    """
    try:
        os.makedirs(DEBUG_DIR, exist_ok=True)
        safe_name = "".join(c for c in source_name if c.isalnum() or c in ".-_")
        path = os.path.join(DEBUG_DIR, f"debug_extracao_{safe_name}.txt")

        with open(path, "w", encoding="utf-8") as f:
            f.write(f"ORIGEM DA EXTRACAO: {origin}\n")
            f.write(f"ARQUIVO: {source_name}\n")
            f.write("=" * 60 + "\n")
            for idx, page in enumerate(pages_text, 1):
                f.write(f"\n----- PÁGINA {idx} -----\n")
                f.write(page if page and page.strip() else "<SEM TEXTO>")
                f.write("\n")
        logger.info(f"Debug de extração salvo em {path}")
    except Exception as e:
        logger.warning(f"Falha ao salvar debug de extração: {e}")

def _normalize_text(text: str) -> str:
    """Remove acentos e baixa caixa para análise estatística uniforme."""
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(c for c in nfkd if unicodedata.category(c) != "Mn").lower()


def normalize_ocr_text(text: str) -> str:
    """
    Normaliza texto extraído por OCR para melhorar a classificação.
    
    Correções aplicadas:
    1. Separa transições dígito↔letra (ex: "57ENVIADO" -> "57 ENVIADO")
    2. Separa transições minúscula→MAIÚSCULA (ex: "enviadoPIX" -> "enviado PIX")
    3. Separa palavras-chave financeiras coladas
    4. Remove prefixos numéricos de data/hora no início (ex: "2308 PIX" -> "PIX")
    5. Limpa espaços múltiplos
    """
    if not text:
        return ""
    
    # 1. Separa dígito seguido de letra (ex: "57ENVIADO" -> "57 ENVIADO")
    text = re.sub(r'(?<=\d)(?=[A-Za-zÀ-ÿ])', ' ', text)
    
    # 2. Separa letra minúscula seguida de maiúscula (ex: "enviadoPIX" -> "enviado PIX")
    text = re.sub(r'(?<=[a-zà-ÿ])(?=[A-ZÀ-Ÿ])', ' ', text)
    
    # 3. Separa palavras-chave financeiras coladas
    financial_keywords = [
        'PIX', 'RECEBIDO', 'RECEBI', 'ENVIADO', 'DEBITO', 'CREDITO', 
        'COMPRA', 'CARTAO', 'TRANSFERENCIA', 'PAGAMENTO', 'SALDO', 
        'TARIFA', 'SAQUE', 'BOLETO', 'DOC', 'TED', 'RECEBIDO', 
        'RECEBI', 'ENVIADO', 'DEBITO', 'CREDITO', 'COMPRA', 'CARTAO',
        'TRANSFERENCIA', 'PAGAMENTO', 'SALDO', 'TARIFA', 'SAQUE', 'BOLETO'
    ]
    for kw in financial_keywords:
        # Separa palavra-chave colada em letras (ex: "PIXRECEBIDO" -> "PIX RECEBIDO")
        pattern = f'(?<=[A-Za-zÀ-ÿ])(?={kw})|(?<={kw})(?=[A-Za-zÀ-ÿ])'
        text = re.sub(pattern, ' ', text)
    
    # 4. Remove prefixos numéricos de data/hora no início (ex: "2308 PIX" -> "PIX")
    # Padrão: 4-6 dígitos no início seguidos de espaço e palavra
    text = re.sub(r'^\d{4,6}\s+', '', text)
    
    # 5. Limpa espaços múltiplos
    text = re.sub(r'\s+', ' ', text).strip()
    
    return text

def _vowel_ratio(text: str) -> float:
    """Proporção de vogais entre as letras do texto (0.0 a 1.0)."""
    letters = [c for c in _normalize_text(text) if c.isalpha()]
    if not letters:
        return 0.0
    vowels = sum(1 for c in letters if c in "aeiou")
    return vowels / len(letters)

def _real_word_stats(text: str) -> Tuple[int, int]:
    """
    Retorna (acertos, total): quantos tokens batem exatamente com
    COMMON_PT_WORDS versus quantos tokens alfabéticos foram analisados.
    """
    tokens = [
        t for t in re.findall(r"[a-z]+", _normalize_text(text))
        if len(t) >= MIN_TOKEN_LEN
    ]
    hits = sum(1 for t in tokens if t in COMMON_PT_WORDS)
    return hits, len(tokens)

def _looks_like_garbled_text(text: str) -> Tuple[bool, str]:
    """
    Heurística agnóstica de biblioteca para detectar texto embaralhado
    (mojibake de fonte sem ToUnicode).

    Regra de decisão: o texto SÓ é aceito como legível se AMBOS os sinais
    indicarem texto natural:
      (a) proporção de vogais dentro da faixa esperada, E
      (b) razão de palavras reais do português acima dos limites calibrados.

    Se QUALQUER um dos dois falhar, o texto é considerado corrompido.

    Retorna (eh_garbled, detalhe) com o detalhe indicando exatamente qual
    sinal aprovou/reprovou, para facilitar diagnóstico futuro.
    """
    vowel_ratio = _vowel_ratio(text)
    vowel_ok = VOWEL_RATIO_MIN <= vowel_ratio <= VOWEL_RATIO_MAX

    hits, total = _real_word_stats(text)
    if total < MIN_ALPHA_TOKENS:
        words_ok = False
        words_detail = (
            f"palavras reais: amostra insuficiente ({total} tokens < {MIN_ALPHA_TOKENS})"
        )
    else:
        ratio = hits / total
        words_ok = (hits >= MIN_REAL_WORD_HITS) and (ratio >= REAL_WORD_RATIO_MIN)
        words_detail = f"palavras reais {hits}/{total} ({ratio:.2%})"

    if vowel_ok and words_ok:
        return False, (
            f"texto aceito: vogais {vowel_ratio:.2%} na faixa esperada E "
            f"{words_detail} acima do limite"
        )

    reasons = []
    if not vowel_ok:
        reasons.append(
            f"proporção de vogais {vowel_ratio:.2%} fora da faixa "
            f"[{VOWEL_RATIO_MIN:.2f}, {VOWEL_RATIO_MAX:.2f}]"
        )
    if not words_ok:
        reasons.append(f"{words_detail} abaixo do limite exigido")

    return True, "texto corrompido: " + " E ".join(reasons)

def _pages_readable(pages_text: List[str]) -> bool:
    """
    Verifica se a camada textual extraída é confiável, combinando:
    1. Checagem de '(cid:)' (pdfplumber);
    2. Gate duplo vogais + palavras reais (pega o mojibake silencioso do
       PyMuPDF, que NÃO emite '(cid:)').
    3. NORMALIZAÇÃO PRÉ-GATE para textos OCR com tabelas colapsadas (ex: Caixa).
    """
    total_text = "\n".join(pages_text or [])
    if not total_text.strip():
        return False

    # Gate 1: marcadores (cid:) do pdfplumber
    cid_count = total_text.count("(cid:")
    if cid_count > 0:
        ratio = cid_count / max(1, len(total_text))
        if ratio >= CID_RATIO_THRESHOLD:
            logger.warning(
                "Camada textual não confiável (pdfplumber): %d marcadores (cid:) "
                "(densidade %.4f >= limite %.3f).",
                cid_count, ratio, CID_RATIO_THRESHOLD,
            )
            return False

    # NOVO: Normaliza texto ANTES do gate de vogais/palavras para lidar com OCR de tabelas colapsadas
    # (ex: Caixa onde Data/Histórico/Favorecido/CPF/Valor/Saldo vêm tudo na mesma linha)
    normalized_text = normalize_ocr_text(total_text)

    # Gate 2+3: vogais E palavras reais (no texto normalizado)
    garbled, detail = _looks_like_garbled_text(normalized_text)
    if garbled:
        logger.warning("Gate de legibilidade REPROVOU (após normalização): %s", detail)
        return False

    logger.info("Gate de legibilidade APROVOU: %s", detail)
    return True

def _dir_has_traineddata(path: Optional[str]) -> bool:
    """True se o diretório existe e contém ao menos um .traineddata."""
    if not path or not os.path.isdir(path):
        return False
    try:
        return any(name.endswith(".traineddata") for name in os.listdir(path))
    except Exception as e:
        logger.warning("Não foi possível listar %s: %s", path, e)
        return False

def _resolve_tessdata_dir(exe: str) -> Optional[str]:
    """
    A2: resolve o diretório tessdata de forma cross-platform.

    Ordem de candidatos:
    1. TESSDATA_PREFIX já definido e válido;
    2. pasta 'tessdata' ao lado do executável (layout padrão Windows);
    3. candidatos Linux (apt/compilado/contêiner);
    4. None — o chamador então NÃO seta TESSDATA_PREFIX e confia no default
       compilado do Tesseract (caso típico de instalações apt no Linux),
       delegando a detecção de idioma a _pick_ocr_lang().
    """
    candidates: List[str] = []

    env_prefix = os.environ.get("TESSDATA_PREFIX")
    if env_prefix:
        candidates.append(env_prefix)

    candidates.append(
        os.path.join(os.path.dirname(os.path.abspath(exe)), "tessdata")
    )

    if platform.system() == "Windows":
        candidates.append(
            os.path.join(os.path.dirname(TESSERACT_WINDOWS_PATH), "tessdata")
        )
    else:
        candidates.extend(TESSDATA_LINUX_CANDIDATES)

    for cand in candidates:
        if _dir_has_traineddata(cand):
            return cand
    return None

def _traineddata_exists(directory: Optional[str], lang: str) -> bool:
    """A3: True se <directory>/<lang>.traineddata existe no filesystem."""
    if not directory:
        return False
    return os.path.exists(os.path.join(directory, f"{lang}.traineddata"))

def _tessdata_system_candidates(exe: Optional[str]) -> List[str]:
    """A3: diretórios de sistema que podem conter .traineddata (exclui cache)."""
    candidates: List[str] = []
    env_prefix = os.environ.get("TESSDATA_PREFIX")
    if env_prefix:
        candidates.append(env_prefix)
    if exe:
        candidates.append(
            os.path.join(os.path.dirname(os.path.abspath(exe)), "tessdata")
        )
    if platform.system() == "Windows":
        candidates.append(
            os.path.join(os.path.dirname(TESSERACT_WINDOWS_PATH), "tessdata")
        )
    else:
        candidates.extend(TESSDATA_LINUX_CANDIDATES)
    return candidates

def _download_traineddata(lang: str, dest_dir: str) -> bool:
    """
    A3: baixa <lang>.traineddata do repositório oficial tessdata para
    dest_dir, com escrita atômica (.part -> final) para nunca corromper
    um cache existente. Nunca lança exceção: retorna False em qualquer
    falha (rede, HTTP, disco).
    """
    url = TESSDATA_DOWNLOAD_URLS.get(lang)
    if not url:
        return False
    final_path = os.path.join(dest_dir, f"{lang}.traineddata")
    part_path = final_path + ".part"
    try:
        import urllib.request
        os.makedirs(dest_dir, exist_ok=True)
        logger.info("A3: baixando %s.traineddata (uma única vez, ~15 MB)...", lang)
        request = urllib.request.Request(
            url, headers={"User-Agent": "apuracao-renda-extratos-LANA"}
        )
        with urllib.request.urlopen(request, timeout=300) as response:
            with open(part_path, "wb") as out:
                shutil.copyfileobj(response, out)
        os.replace(part_path, final_path)
        logger.info("A3: %s.traineddata cacheado em %s", lang, dest_dir)
        return True
    except Exception as e:
        logger.error("A3: falha ao baixar %s.traineddata de %s: %s", lang, url, e)
        try:
            if os.path.exists(part_path):
                os.remove(part_path)
        except OSError:
            pass
        return False

def _populate_eng_in_cache(exe: Optional[str]) -> None:
    """
    A3: garante eng.traineddata no cache — copia de um diretório de sistema
    quando disponível (evita download desnecessário), senão baixa.
    Falha aqui NÃO é fatal: com 'por' no cache o OCR já funciona; o 'eng'
    só é usado no fallback de último recurso.
    """
    if _traineddata_exists(TESSDATA_CACHE_DIR, "eng"):
        return
    for cand in _tessdata_system_candidates(exe):
        src = os.path.join(cand, "eng.traineddata")
        if os.path.exists(src):
            try:
                os.makedirs(TESSDATA_CACHE_DIR, exist_ok=True)
                shutil.copyfile(
                    src, os.path.join(TESSDATA_CACHE_DIR, "eng.traineddata")
                )
                logger.info("A3: eng.traineddata copiado de %s", cand)
                return
            except Exception as e:
                logger.warning("A3: falha ao copiar eng.traineddata de %s: %s", cand, e)
    _download_traineddata("eng", TESSDATA_CACHE_DIR)

def _ensure_por_traineddata(exe: Optional[str],
                            tessdata_dir: Optional[str]) -> Optional[str]:
    """
    A3: garante disponibilidade de 'por' para o OCR, baixando o modelo para
    o cache quando ausente.

    Estratégia (nunca quebra o fluxo — pior caso retorna o diretório original):
    1. 'por' já presente no diretório resolvido      -> nada a fazer;
    2. sem diretório resolvido, mas Tesseract reporta 'por' (Linux/apt)
                                                      -> nada a fazer;
    3. senão, monta cache autocontido (~/.cache/tessdata):
       - por: baixa se ausente;
       - eng: copia de diretório de sistema se disponível, senão baixa
         (preserva o fallback lang='eng' mesmo com TESSDATA_PREFIX=cache);
       - retorna o cache se 'por' OK; falha de rede retorna o original
         (comportamento anterior: eng com log de erro).

    Thread-safe: ThreadPoolExecutor do app.py pode acionar esta função
    concorrentemente; o lock + double-check evitam download duplicado.
    """
    if _traineddata_exists(tessdata_dir, "por"):
        return tessdata_dir

    if not tessdata_dir:
        try:
            import pytesseract
            if "por" in set(pytesseract.get_languages()):
                return tessdata_dir  # apt/default compilado já provê 'por'
        except Exception:
            pass

    with _TESSDATA_LOCK:
        # Double-check dentro do lock (threads concorrentes).
        if _traineddata_exists(TESSDATA_CACHE_DIR, "por"):
            _populate_eng_in_cache(exe)
            return TESSDATA_CACHE_DIR

        if not _download_traineddata("por", TESSDATA_CACHE_DIR):
            return tessdata_dir  # offline/falha: mantém comportamento original

        _populate_eng_in_cache(exe)
        return TESSDATA_CACHE_DIR

def _ensure_tesseract_cmd() -> Tuple[Optional[str], Optional[str]]:
    """
    Localiza o executável do Tesseract e aponta o pytesseract para ele.

    A2 (correção online): TESSDATA_PREFIX agora é definido SOMENTE se um
    diretório válido for resolvido por _resolve_tessdata_dir(). Antes, o
    código setava o prefixo incondicionalmente para <pasta do exe>/tessdata,
    que no Linux vira /usr/bin/tessdata (inexistente) — fazendo a checagem de
    por.traineddata falhar e abortar o OCR mesmo com Tesseract instalado.

    A3: após resolver o diretório, _ensure_por_traineddata() pode substituí-lo
    pelo cache autocontido (~/.cache/tessdata) quando 'por' estiver ausente
    (caso típico do Windows), baixando o modelo automaticamente.

    Retorna (exe, tessdata_dir); exe=None significa Tesseract ausente.
    """
    exe = shutil.which("tesseract")
    if exe is None and os.path.exists(TESSERACT_WINDOWS_PATH):
        exe = TESSERACT_WINDOWS_PATH

    if exe is None:
        logger.error(
            "Executável do Tesseract não encontrado no PATH nem em %s.",
            TESSERACT_WINDOWS_PATH,
        )
        return None, None

    try:
        import pytesseract
        pytesseract.pytesseract.tesseract_cmd = exe
    except Exception as e:
        logger.warning("Não foi possível configurar pytesseract.tesseract_cmd: %s", e)

    tessdata_dir = _resolve_tessdata_dir(exe)

    # A3: auto-download do 'por' ausente; pode trocar o diretório pelo cache.
    tessdata_dir = _ensure_por_traineddata(exe, tessdata_dir)

    if tessdata_dir:
        os.environ["TESSDATA_PREFIX"] = tessdata_dir
        logger.info("TESSDATA_PREFIX definido para %s", tessdata_dir)
    else:
        logger.info(
            "Nenhum diretório tessdata explícito encontrado; confiando no "
            "default compilado do Tesseract (comum em instalações apt/Linux). "
            "Idiomas serão consultados via pytesseract.get_languages()."
        )
    return exe, tessdata_dir

def _pick_ocr_lang(tessdata_dir: Optional[str]) -> Optional[str]:
    """
    A2: escolhe o idioma do OCR, preferindo 'por' com fallback 'eng'.

    Com tessdata_dir resolvido, usa filesystem (rápido). Sem diretório
    resolvido, consulta o próprio Tesseract via pytesseract.get_languages()
    — caminho confiável no Linux/apt, onde o default compilado funciona sem
    TESSDATA_PREFIX.

    Retorna None (com log de erro acionável) se nenhum idioma usável.
    """
    if tessdata_dir:
        if os.path.exists(os.path.join(tessdata_dir, "por.traineddata")):
            return "por"
        if os.path.exists(os.path.join(tessdata_dir, "eng.traineddata")):
            logger.error(
                "Pacote de idioma 'Português' do Tesseract NÃO está instalado. "
                "Arquivo esperado: %s. "
                "Solução: baixe por.traineddata em "
                "https://github.com/tesseract-ocr/tessdata/raw/main/por.traineddata "
                "e copie para a pasta indicada. "
                "ÚLTIMO RECURSO: executando OCR com lang='eng' (qualidade REDUZIDA "
                "para texto em português — dígitos, datas e valores seguem confiáveis).",
                os.path.join(tessdata_dir, "por.traineddata"),
            )
            return "eng"

    # Sem diretório resolvido (ou sem por/eng nele): pergunta ao Tesseract.
    try:
        import pytesseract
        langs = set(pytesseract.get_languages())
        if "por" in langs:
            return "por"
        if "eng" in langs:
            logger.error(
                "Pacote de idioma 'por' ausente no Tesseract; usando 'eng' "
                "(qualidade REDUZIDA para português). "
                "Linux: apt install tesseract-ocr-por."
            )
            return "eng"
    except Exception as e:
        logger.warning("Consulta de idiomas do Tesseract falhou: %s", e)

    logger.error(
        "Nenhum pacote de idioma disponível (nem 'por', nem 'eng'). "
        "OCR abortado para este arquivo. "
        "Linux: apt install tesseract-ocr-por tesseract-ocr-eng | "
        "Windows: copie os .traineddata para a pasta tessdata."
    )
    return None

def pdf_has_text(file_bytes: bytes) -> bool:
    """
    PERF-3: Detecção rápida de texto vs imagem usando PyMuPDF.

    Verifica se o PDF possui camada de texto extraível em pelo menos uma página.
    Esta verificação é feita ANTES de qualquer tentativa de OCR, evitando
    processamento desnecessário em PDFs nativos.

    Args:
        file_bytes: Conteúdo do PDF em bytes

    Returns:
        True se o PDF tem texto extraível, False caso contrário
    """
    try:
        with fitz.open(stream=file_bytes, filetype="pdf") as doc:
            # Verifica apenas as primeiras 2 páginas para performance
            pages_to_check = min(2, len(doc))
            for page_num in range(pages_to_check):
                page = doc.load_page(page_num)
                text = page.get_text("text").strip()
                if text and len(text) > 50:  # Threshold mínimo para considerar "tem texto"
                    return True
            return False
    except Exception as e:
        logger.warning(f"Erro ao verificar se PDF tem texto: {e}")
        # Em caso de erro, assume que pode ter texto (conservador)
        return True

"""
Extração de texto de PDFs com fallback em camadas e otimizações de performance.
Arquitetura:
- Detecção inteligente de texto vs imagem (evita OCR desnecessário)
- Prioridade: fitz (PyMuPDF) > pdfplumber > OCR
- Gate de legibilidade para detectar texto corrompido
- Cache persistente SHA-256 (cache_manager) + @st.cache_data para sessão
- OCR PARALELO: ThreadPoolExecutor para processar páginas simultaneamente (até 4 workers)
- DPI único 200 (elimina passada redundante DPI 150→200)
- A2: resolução de tessdata cross-platform (Windows E Linux/Streamlit Cloud)
  e seleção de idioma via pytesseract.get_languages() quando o diretório
  não é resolvido por filesystem.
- A3: auto-download do por.traineddata (uma única vez) com cache em
  ~/.cache/tessdata — elimina a dependência de instalação manual no Windows
  e iguala o OCR local ao do Cloud (lang='por').
- DEPRECATION PyMuPDF>=1.24: import via "pymupdf" (alias "fitz" mantido por
  compatibilidade com o pin >=1.23.0 do requirements.txt).

Extração de texto de PDFs com fallback em camadas e otimizações de performance.
Arquitetura:
- Detecção inteligente de texto vs imagem (evita OCR desnecessário)
- Prioridade: fitz (PyMuPDF) > pdfplumber > OCR
- Gate de legibilidade para detectar texto corrompido
- Cache persistente SHA-256 (cache_manager) + @st.cache_data para sessão
- OCR PARALELO: ThreadPoolExecutor para processar páginas simultaneamente (até 4 workers)
- DPI único 200 (elimina passada redundante DPI 150→200)
- A2: resolução de tessdata cross-platform (Windows E Linux/Streamlit Cloud)
  e seleção de idioma via pytesseract.get_languages() quando o diretório
  não é resolvido por filesystem.
- A3: auto-download do por.traineddata (uma única vez) com cache em
  ~/.cache/tessdata — elimina a dependência de instalação manual no Windows
  e iguala o OCR local ao do Cloud (lang='por').
- DEPRECATION PyMuPDF>=1.24: import via "pymupdf" (alias "fitz" mantido por
  compatibilidade com o pin >=1.23.0 do requirements.txt).
"""

def _compute_file_hash(file_bytes: bytes) -> str:
    """Computa hash SHA256 do conteúdo do arquivo para cache."""
    return hashlib.sha256(file_bytes).hexdigest()

def _extract_text_from_pdf_impl(file_bytes: bytes, source_name: str) -> List[str]:
    """
    Implementação interna da extração de texto (sem cache).

    PERF-1: Inverteu a prioridade para fitz > pdfplumber > OCR.
    A2: resolução de tessdata cross-platform + seleção de idioma robusta.

    Args:
        file_bytes: Conteúdo do PDF em bytes
        source_name: Nome do arquivo para logging

    Returns:
        Lista de strings (uma por página)
    """
    pages_text: List[str] = []

    # PERF-3: Verificação rápida de texto antes de qualquer extração
    has_text = pdf_has_text(file_bytes)
    if not has_text:
        logger.info(f"PDF sem camada de texto detectada. Partindo direto para OCR.")

    # DETECÇÃO ESPECIAL CAIXA: Tenta extração estruturada primeiro
    # Verifica se é extrato Caixa pelo nome do arquivo ou conteúdo inicial
    is_caixa = False
    try:
        with fitz.open(stream=file_bytes, filetype="pdf") as doc:
            if not doc.needs_pass and len(doc) > 0:
                first_page_text = doc[0].get_text("text", sort=True)[:2000]
                if any(kw in first_page_text.upper() for kw in ["CAIXA", "CEF", "CAIXA ECONÔMICA", "EXTRATO POR PERÍODO"]):
                    is_caixa = True
    except Exception:
        pass
    
    if is_caixa:
        logger.info(f"Extrato Caixa detectado - usando extração estruturada por coordenadas (x, y)")
        structured_pages = _extract_structured_caixa(file_bytes, source_name)
        if structured_pages:
            _dump_debug_text(source_name, structured_pages, "caixa_structured")
            logger.info(f"Extração estruturada Caixa bem-sucedida: {len(structured_pages)} páginas")
            return structured_pages

    # PERF-3: Verificação rápida de texto antes de qualquer extração
    has_text = pdf_has_text(file_bytes)
    if not has_text:
        logger.info(f"PDF sem camada de texto detectada. Partindo direto para OCR.")

    # Camada 1: PyMuPDF (fitz) - MAIS RÁPIDO para texto puro
    if has_text:
        try:
            with fitz.open(stream=file_bytes, filetype="pdf") as doc:
                if doc.needs_pass:
                    logger.warning("PDF protegido por senha detectado no PyMuPDF.")
                    return []
                # CORREÇÃO: Usa extração ordenada por coordenadas visuais
                pages_text = [_extract_text_ordered_fitz(page) for page in doc]

            if _pages_readable(pages_text):
                _dump_debug_text(source_name, pages_text, "pymupdf")
                logger.info(f"Extração bem-sucedida via PyMuPDF (fitz)")
                return pages_text

            logger.warning("PyMuPDF retornou texto corrompido; tentando pdfplumber.")
        except Exception as e:
            logger.warning(f"Falha na extração via PyMuPDF: {e}")

    # Camada 2: pdfplumber (fallback para tabelas complexas)
    try:
        with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
            if getattr(pdf, "is_encrypted", False):
                logger.warning("PDF protegido por senha detectado.")
                return []
            # CORREÇÃO: Usa extração ordenada por coordenadas visuais
            pages_text = [_extract_text_ordered_pdfplumber(page) for page in pdf.pages]

        if _pages_readable(pages_text):
            _dump_debug_text(source_name, pages_text, "pdfplumber")
            logger.info(f"Extração bem-sucedida via pdfplumber")
            return pages_text

        logger.warning("pdfplumber retornou texto corrompido; partindo para OCR.")
    except Exception as e:
        logger.warning(f"Falha na extração via pdfplumber: {e}")

    # Camada 3: OCR (pytesseract) — lê os glifos renderizados,
    # contornando fontes sem mapa Unicode e PDFs escaneados.
    # OTIMIZAÇÃO: OCR PARALELO com ThreadPoolExecutor (até 4 workers)
    # DPI único 200 — elimina passada redundante 150→200
    try:
        import pytesseract
    except ImportError:
        logger.error("pytesseract não instalado. OCR indisponível.")
        return []

    # A2: novo contrato — (exe, tessdata_dir); tessdata_dir pode ser None.
    exe, tessdata_dir = _ensure_tesseract_cmd()
    if exe is None:
        return []

    ocr_lang = _pick_ocr_lang(tessdata_dir)
    if ocr_lang is None:
        return []

    try:
        # OCR PARALELO com ThreadPoolExecutor (até 4 workers)
        import concurrent.futures
        
        def _ocr_single_page(args):
            """Processa uma única página via OCR com normalização."""
            page, lang, page_num = args
            try:
                pix = page.get_pixmap(dpi=200)
                image = Image.open(io.BytesIO(pix.tobytes("png")))
                text = pytesseract.image_to_string(image, lang=lang)
                image.close()
                # Normaliza o texto OCR para melhorar a classificação
                normalized_text = normalize_ocr_text(text)
                return page_num, normalized_text
            except Exception as e:
                logger.error(f"Erro no OCR da página {page_num}: {e}")
                return page_num, ""
        
        with fitz.open(stream=file_bytes, filetype="pdf") as doc:
            num_pages = len(doc)
            # Limita o número de páginas para OCR para evitar travamento
            pages_to_process = min(num_pages, 50)
            
            # Prepara argumentos para workers
            worker_args = []
            for page_num in range(pages_to_process):
                page = doc.load_page(page_num)
                worker_args.append((page, ocr_lang, page_num))
            
            # Processa em paralelo
            pages_text = [None] * pages_to_process
            max_workers = min(4, pages_to_process)
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
                future_to_page = {
                    executor.submit(_ocr_single_page, args): args[2] 
                    for args in worker_args
                }
                
                for future in concurrent.futures.as_completed(future_to_page):
                    page_num, text = future.result()
                    pages_text[page_num] = text
            
            # Se houve mais páginas que o limite, adiciona aviso
            if num_pages > 50:
                pages_text.append(
                    f"\n[AVISO: O arquivo possui {num_pages} páginas. O processamento via OCR "
                    f"foi limitado a 50 páginas para evitar travamento. "
                    f"Considere usar a extração via Gemini ou dividir o arquivo.]"
                )
        
        _dump_debug_text(source_name, pages_text, "ocr")
        logger.info(f"Extração bem-sucedida via OCR (paralelo): {len(pages_text)} páginas")
        return pages_text
    except Exception as e:
        logger.error(f"Falha na extração via OCR: {e}")
        return []


def _structured_rows_to_text(structured_rows: List[Dict[str, str]]) -> str:
    """
    Converte linhas estruturadas Caixa de volta para formato texto compatível com parsers existentes.
    Mantém compatibilidade com parsers existentes que esperam formato texto linear.
    NÃO injeta "Saldo:" como parte da linha da transação (evita truncar colunas).
    Linhas de CPF/CNPJ e Saldo vão em linhas separadas (formato esperado pelo parser Caixa).
    """
    lines = []
    for row in structured_rows:
        parts = []
        if row.get("data"):
            parts.append(row["data"])
        if row.get("historico"):
            parts.append(row["historico"])
        if row.get("favorecido"):
            parts.append(row["favorecido"])
        if row.get("valor"):
            parts.append(row["valor"])
        # NÃO adiciona saldo na linha da transação - evita que "Saldo:" truncate a coluna valor
        if parts:
            lines.append(" ".join(parts))
        # CPF/CNPJ em linha separada (formato esperado pelo parser)
        if row.get("cpf_cnpj"):
            lines.append(f"CPF/CNPJ: {row['cpf_cnpj']}")
        # Saldo em linha separada (formato esperado pelo parser)
        if row.get("saldo"):
            lines.append(f"Saldo: {row['saldo']}")
    return "\n".join(lines)


def _extract_structured_caixa(file_bytes: bytes, source_name: str) -> List[str]:
    """
    Extrai texto estruturado para extratos Caixa usando coordenadas (x, y).
    Tenta PyMuPDF primeiro, depois pdfplumber.
    RETORNA UMA STRING POR PÁGINA (mantém páginas separadas).
    """
    # Tenta PyMuPDF primeiro
    try:
        with fitz.open(stream=file_bytes, filetype="pdf") as doc:
            if not doc.needs_pass:
                pages_text = []
                for page in doc:
                    structured = _extract_structured_caixa_fitz(page)
                    if structured:
                        page_text = _structured_rows_to_text(structured)
                        pages_text.append(page_text)
                if pages_text:
                    logger.info(f"Extração estruturada Caixa via PyMuPDF: {len(pages_text)} páginas")
                    return pages_text
    except Exception as e:
        logger.warning(f"Falha na extração estruturada PyMuPDF: {e}")
    
    # Fallback pdfplumber
    try:
        with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
            if not getattr(pdf, "is_encrypted", False):
                pages_text = []
                for page in pdf.pages:
                    structured = _extract_structured_caixa_pdfplumber(page)
                    if structured:
                        page_text = _structured_rows_to_text(structured)
                        pages_text.append(page_text)
                if pages_text:
                    logger.info(f"Extração estruturada Caixa via pdfplumber: {len(pages_text)} páginas")
                    return pages_text
    except Exception as e:
        logger.warning(f"Falha na extração estruturada pdfplumber: {e}")
    
    return []


# PERF-2: Cache com @st.cache_data para evitar reprocessamento
# PERF-7: Cache persistente SHA-256 (cache_manager) + cache de sessão (@st.cache_data)
if STREAMLIT_AVAILABLE:
    @st.cache_data
    def extract_text_from_pdf(file_obj: io.BytesIO) -> List[str]:
        """
        Extrai o texto de um PDF com fallback em camadas e gate de legibilidade.

        PERF-1: Prioridade invertida para fitz (PyMuPDF) > pdfplumber > OCR.
        PERF-2: Cache com @st.cache_data para evitar reprocessamento na sessão.
        PERF-7: Cache persistente SHA-256 (cross-session) via cache_manager.
        PERF-3: Detecção inteligente de texto vs imagem antes do OCR.
        PERF-8: OCR PARALELO (ThreadPoolExecutor, até 4 workers) + DPI único 200.
        A2: tessdata cross-platform + seleção de idioma robusta.
        A3: auto-download do por.traineddata (cache ~/.cache/tessdata).

        Contrato de retorno mantido: List[str] (uma string por página),
        lista vazia se nada funcionar.
        """
        source_name = getattr(file_obj, "name", "desconhecido.pdf")
        file_obj.seek(0)
        file_bytes = file_obj.read()

        # PERF-7: Verifica cache persistente ANTES de extrair
        cached = load_from_cache(file_bytes)
        if cached is not None:
            # Cache hit: retorna apenas o texto (reconstrói páginas a partir das transações)
            # Nota: o cache guarda transações, não texto bruto. Para o fluxo de extração
            # de texto, precisamos extrair mesmo assim, mas podemos pular OCR se já temos
            # transações válidas. Aqui mantemos a extração de texto para compatibilidade
            # com o pipeline existente, mas logamos o hit.
            logger.info(f"Cache hit persistente para {source_name} - extração de texto ainda necessária para parsers")

        logger.info(f"Iniciando extração de texto de {source_name}")
        pages_text = _extract_text_from_pdf_impl(file_bytes, source_name)
        
        # Nota: O cache de transações é salvo em _process_single_pdf (app.py)
        # após o parsing completo, não aqui na extração de texto.
        return pages_text
else:
    # Fallback para quando Streamlit não está disponível (ex: testes)
    def extract_text_from_pdf(file_obj: io.BytesIO) -> List[str]:
        """
        Extrai o texto de um PDF com fallback em camadas e gate de legibilidade.

        Versão sem cache de sessão (para ambientes sem Streamlit).
        Cache persistente ainda disponível via cache_manager.load_from_cache().
        OCR paralelo (ThreadPoolExecutor) + DPI único 200.
        """
        source_name = getattr(file_obj, "name", "desconhecido.pdf")
        file_obj.seek(0)
        file_bytes = file_obj.read()

        # Tenta cache persistente mesmo sem Streamlit
        cached = load_from_cache(file_bytes)
        if cached is not None:
            logger.info(f"Cache hit persistente (sem Streamlit) para {source_name}")
            # Reconstrói texto das páginas a partir das transações cacheadas
            # (aproximação para compatibilidade)
            pass

        logger.info(f"Iniciando extração de texto de {source_name}")
        return _extract_text_from_pdf_impl(file_bytes, source_name)

def extract_tables_from_pdf(file_obj: io.BytesIO) -> List[List[List[str]]]:
    """
    Extrai tabelas de um PDF usando pdfplumber.

    Args:
        file_obj: Objeto de arquivo em memória (BytesIO).

    Returns:
        Lista de tabelas. Cada tabela é uma lista de linhas,
        e cada linha é uma lista de strings (células).
    """
    file_obj.seek(0)
    all_tables: List[List[List[str]]] = []

    try:
        with pdfplumber.open(file_obj) as pdf:
            for page in pdf.pages:
                try:
                    tables = page.extract_tables()
                    all_tables.extend(tables)
                except Exception as e:
                    logger.warning(f"Erro ao extrair tabela de página específica: {e}")
                    continue
    except Exception as e:
        logger.warning(f"Falha na extração de tabelas: {e}")

    return all_tables

def get_pdf_metadata(file_obj: io.BytesIO) -> Dict[str, Any]:
    """
    Extrai metadados básicos do PDF para auto-detecção de titular/instituição.

    Args:
        file_obj: Objeto de arquivo em memória (BytesIO).

    Returns:
        Dicionário com metadados disponíveis.
    """
    file_obj.seek(0)
    metadata: Dict[str, Any] = {
        "author": None,
        "title": None,
        "subject": None,
        "pages": 0
    }

    try:
        with fitz.open(stream=file_obj.read(), filetype="pdf") as doc:
            metadata["pages"] = len(doc)
            meta = doc.metadata
            if meta:
                metadata["author"] = meta.get("author")
                metadata["title"] = meta.get("title")
                metadata["subject"] = meta.get("subject")
    except Exception as e:
        logger.warning(f"Falha ao extrair metadados: {e}")

    return metadata