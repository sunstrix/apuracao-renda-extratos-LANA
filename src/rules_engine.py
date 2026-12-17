"""
Motor de regras de negócio da apuração de renda.

Prioridade de avaliação (da mais alta para a mais baixa):
1. Exclusão manual pelo operador (tela de revisão) — motivo propagado;
2. Mesma titularidade detectada pelo NOME do titular na contraparte;
3. Lançamento de débito/compra (is_credit == False) — excluído incondicionalmente;
4. Lançamento com valor negativo (segurança contra parsers defeituosos);
5. Regras automáticas por palavras-chave (config/exclusion_keywords.json).

Identificador de exclusão manual: índice da transação na lista bruta
(mesmo índice exibido/editado no st.data_editor da tela de revisão),
com o motivo digitado pelo operador como valor (Dict[int, str]).

Compatibilidade retroativa: todos os parâmetros novos são opcionais;
chamadas antigas evaluate_transaction(tx) continuam idênticas.

RODADA 2:
FIX D: CONFIG_PATH agora resolve relativo ao projeto (fallback para o CWD
inexistente), eliminando o fallback SILENCIOSO para DEFAULT_KEYWORDS quando
o app é executado fora da raiz do repositório.
FIX E: canário de inconsistência — crédito com valor negativo gera
logger.error (regressão de parser) sem alterar o fluxo de decisão.

RODADA 3 (CORREÇÃO CRÍTICA DE REGRAS):
- Bloqueio explícito de transações com is_credit == False (débitos/compras),
  garantindo que NENHUM débito entre na apuração, mesmo que o parser tenha
  atribuído um valor positivo por engano.

RODADA ATUAL (CORREÇÃO DE FRONTIERA DE PALAVRA):
- Substituição da correspondência por substring pura por regex com fronteira
  de palavra (\b), evitando falsos positivos de palavras curtas (ex: "bet",
  "cdb") casando dentro de nomes próprios legítimos (ex: "ELIZABETH", "ACDBA").
"""

import json
import os
import re
import unicodedata
import logging
from typing import Dict, List, Optional, Tuple

from src.transaction_parser import Transaction, normalize_ocr_text

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# FIX D (rodada 2): resolução robusta do caminho de configuração.
# ---------------------------------------------------------------------------
# Prefere o caminho relativo ao CWD (comportamento histórico, preserva testes
# e execuções que dependam dele); se não existir, resolve relativo ao
# diretório do projeto (pai de src/), garantindo que o JSON seja encontrado
# mesmo quando o app roda fora da raiz (IDEs, serviços, Streamlit Cloud com
# CWD diferente, pytest a partir de outro diretório).
_CONFIG_PATH_CWD = os.path.join("config", "exclusion_keywords.json")
CONFIG_PATH = (
    _CONFIG_PATH_CWD
    if os.path.exists(_CONFIG_PATH_CWD)
    else os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "config",
        "exclusion_keywords.json",
    )
)

DEFAULT_KEYWORDS: Dict[str, List[str]] = {
    "same_ownership": [
        "mesma titularidade",
        "transferencia entre contas",
        "conta propria",
        "transferencia propria",
        "auto transferencia",
        "transferencia interna",
        "movimentacao interna",
    ],
    "investments": [
        "cdb", "rendimento", "aplicacao", "resgate", "fundo", "corretora",
        "investimento", "tesouro", "lci", "lca", "dividendos",
        "juros capital proprio", "rendimento conta corrente",
        "rendimento poupanca", "aplicacao financeira", "resgate financeiro",
        "aporte investimento", "renda variavel", "acoes", "fii",
        "criptomoeda", "binance", "mercado pago rendimento",
        "picpay rendimento",
    ],
    "gambling": [
        "bet", "aposta", "jogo", "loteria", "premio", "pix bet", "cassino",
        "sportsbook", "blaze", "estrela bet", "kto", "superbet", "novabet",
        "aposta esportiva", "jogo do tigrinho", "fortune tiger",
        "cassino online", "plataforma de jogo", "pix premio", "pix sorte",
    ],
}

# Cache simples do JSON de palavras-chave, invalidado por mtime do arquivo.
_KEYWORDS_CACHE: Dict[str, object] = {"mtime": None, "data": None}

# Cache de regex compiladas para performance (evita recompilação a cada chamada).
_REGEX_CACHE: Dict[str, re.Pattern] = {}

def load_exclusion_keywords() -> Dict[str, List[str]]:
    """
    Carrega as palavras-chave de exclusão do arquivo JSON.
    Retorna o dicionário padrão se o arquivo não existir ou for inválido.
    """
    try:
        mtime = os.path.getmtime(CONFIG_PATH)
    except OSError:
        return DEFAULT_KEYWORDS

    if _KEYWORDS_CACHE["mtime"] == mtime and _KEYWORDS_CACHE["data"] is not None:
        return _KEYWORDS_CACHE["data"]  # type: ignore[return-value]

    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        merged = {
            "same_ownership": data.get("same_ownership", DEFAULT_KEYWORDS["same_ownership"]),
            "investments": data.get("investments", DEFAULT_KEYWORDS["investments"]),
            "gambling": data.get("gambling", DEFAULT_KEYWORDS["gambling"]),
        }
        _KEYWORDS_CACHE["mtime"] = mtime
        _KEYWORDS_CACHE["data"] = merged
        return merged
    except (json.JSONDecodeError, OSError) as e:
        logger.error("Erro ao ler arquivo de palavras-chave: %s. Usando fallback.", e)
        return DEFAULT_KEYWORDS

def normalize_text(text: str) -> str:
    """Remove acentos e baixa caixa para comparação semântica."""
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in nfkd if unicodedata.category(c) != "Mn").lower().strip()

def _compile_keyword_regex(word: str) -> re.Pattern:
    """
    Compila e cacheia uma regex com fronteira de palavra para a palavra-chave.
    Usa re.escape para segurança contra caracteres especiais.
    """
    if word not in _REGEX_CACHE:
        pattern = r'\b' + re.escape(normalize_text(word)) + r'\b'
        _REGEX_CACHE[word] = re.compile(pattern)
    return _REGEX_CACHE[word]

def _keyword_matches(keyword: str, description_normalized: str) -> bool:
    """
    Verifica se a palavra-chave casam na descrição usando fronteira de palavra.
    Evita falsos positivos de substring (ex: "bet" em "ELIZABETH").
    """
    regex = _compile_keyword_regex(keyword)
    return bool(regex.search(description_normalized))

def _holder_tokens(name: str) -> List[str]:
    """
    Extrai tokens significativos (3+ caracteres) do nome do titular.
    Ex.: "Davi Herculano e Silva" -> ["davi", "herculano", "silva"].
    """
    return [t for t in re.split(r"[^a-z0-9]+", normalize_text(name)) if len(t) >= 3]

def _holder_matches(holder_name: str, description: str) -> bool:
    """
    Verifica se o nome do titular aparece na descrição da contraparte.
    
    Critério (case-insensitive e tolerante a variação de ordem):
    - nome completo normalizado presente na descrição, OU
    - pelo menos 2 tokens de 3+ letras do nome presentes como tokens
      da descrição (casamento por token, não por substring livre).
      
    Isso exclui "DAVI HERCULANO E SILVA" (3 acertos) mas NÃO exclui
    "ELIANE HERCULANO DE ANDRADE" (apenas 1 acerto: "herculano").
    
    PROTEÇÃO: Se o holder_name for um fallback genérico (ex: "Titular Não Identificado",
    "Titular Nao Identificado", vazio, None), NUNCA dispara a regra de mesma titularidade.
    """
    if not holder_name:
        return False
    
    # Lista de nomes fallback que NUNCA devem disparar a regra de mesma titularidade
    FALLBACK_HOLDER_NAMES = frozenset({
        "titular nao identificado",
        "titular não identificado",
        "titular nao informado",
        "titular não informado",
        "titular desconhecido",
        "nao identificado",
        "não identificado",
        "não informado",
        "unknown",
        "not identified",
    })
    
    norm_holder = normalize_text(holder_name)
    if norm_holder in FALLBACK_HOLDER_NAMES:
        return False
    
    norm_desc = normalize_text(description)
    
    if not norm_holder or not norm_desc:
        return False
        
    # Match exato do nome completo normalizado
    if norm_holder in norm_desc:
        return True
        
    # Match por tokens significativos (tolerante a ordem e variações)
    holder_words = _holder_tokens(holder_name)
    if len(holder_words) < 2:
        return False
        
    desc_tokens = set(re.split(r"[^a-z0-9]+", norm_desc))
    hits = sum(1 for w in holder_words if w in desc_tokens)
    
    return hits >= 2

def evaluate_transaction(
    transaction: Transaction,
    holder_name: Optional[str] = None,
    manual_exclusions: Optional[Dict[int, str]] = None,
    transaction_index: Optional[int] = None,
) -> Tuple[bool, str]:
    """
    Avalia uma transação contra as regras de negócio.

    Args:
        transaction: Transação parseada.
        holder_name: Nome do titular (habilita a regra de mesma titularidade
            por contraparte). Opcional.
        manual_exclusions: Dict {índice da transação na lista bruta: motivo}
            preenchido pela tela de revisão. Tem PRIORIDADE máxima. Opcional.
        transaction_index: Posição desta transação na lista bruta, para
            consulta em manual_exclusions. Opcional.

    Returns:
        (is_excluded: bool, reason: str)
    """
    # 1) Exclusão manual do operador — prioridade máxima, motivo propagado.
    if (
        manual_exclusions
        and transaction_index is not None
        and transaction_index in manual_exclusions
    ):
        motivo = (manual_exclusions[transaction_index] or "").strip()
        if motivo:
            return True, f"Excluída manualmente pelo usuário ({motivo})"
        return True, "Excluída manualmente pelo usuário"

    # 2) Mesma titularidade pelo nome do titular na contraparte.
    # (Comparação case-insensitive e tolerante a variação de ordem de nome)
    if holder_name and _holder_matches(holder_name, transaction.description):
        return True, (
            "Transferência de mesma titularidade "
            "(nome do titular identificado na contraparte)"
        )

    # 3) CORREÇÃO CRÍTICA: Débitos e compras NUNCA são renda.
    # Se o parser identificou como débito (is_credit == False), excluímos
    # INCONDICIONALMENTE, independentemente do valor ou texto da descrição.
    if transaction.is_credit is False:
        return True, "Lançamento de débito/compra (não é entrada de renda)"

    # 3b) Segurança: valores negativos também são excluídos (caso is_credit
    # seja None/True mas o amount tenha sido parseado como negativo).
    if transaction.amount < 0:
        return True, "Lançamento com valor negativo (não é entrada de renda)"
    
    # 3c) Excluir valores zerados (R$ 0,00) - não são renda
    if transaction.amount == 0:
        return True, "Lançamento com valor zero (R$ 0,00)"

    # FIX E (rodada 2): CANÁRIO de inconsistência de sinal.
    # Contrato do sistema: is_credit=True => amount > 0.
    # Se esta condição disparar, algum parser REGREDIU.
    if transaction.is_credit is True and transaction.amount < 0:
        logger.error(
            "INCONSISTÊNCIA DE SINAL: transação marcada como CRÉDITO com valor "
            "negativo (%s | %s | %.2f | %s). Regressão de parser suspeita — "
            "verifique o parser do banco correspondente.",
            transaction.date,
            transaction.description,
            transaction.amount,
            transaction.source_file or "PDF",
        )

    # 4) Regras automáticas por palavras-chave (com fronteira de palavra).
    # CORREÇÃO: Aplica normalização de OCR ANTES da normalização de texto padrão
    # para separar palavras coladas (ex: "PIXENVIADO" -> "PIX ENVIADO") e melhorar matching.
    keywords = load_exclusion_keywords()
    desc_for_matching = normalize_ocr_text(transaction.description)
    norm = normalize_text(desc_for_matching)
    
    for word in keywords.get("same_ownership", []):
        if _keyword_matches(word, norm):
            return True, "Transferência de mesma titularidade (palavra-chave)"
            
    for word in keywords.get("investments", []):
        if _keyword_matches(word, norm):
            return True, "Resgate/Rendimento de aplicação financeira"
            
    for word in keywords.get("gambling", []):
        if _keyword_matches(word, norm):
            return True, "Crédito de aposta/jogo de azar"

    return False, "Entrada válida de renda"