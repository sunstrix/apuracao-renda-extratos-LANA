"""
Gerenciador de cache persistente baseado em SHA-256 para extração de PDFs.

Arquitetura:
- Chave de cache = SHA-256(bytes_do_pdf) + SHA-256(config/exclusion_keywords.json)
- Armazenamento em ~/.cache/apuracao_renda/ (cross-platform)
- Invalidação automática quando exclusion_keywords.json muda
- Serialização via pickle para preservar objetos Transaction (Decimal, date, etc.)
- Versionamento do parser via PARSER_VERSION para invalidar caches antigos
"""
import hashlib
import json
import os
import pickle
import logging
from pathlib import Path
from typing import Any, Optional, List, Tuple
from datetime import datetime

from src.transaction_parser import Transaction

logger = logging.getLogger(__name__)

# Versão do parser para versionamento de cache
# Incrementar esta versão quando houver mudanças na lógica de parsing/extração
PARSER_VERSION = "v3.1"

# Diretório de cache cross-platform
CACHE_DIR = Path.home() / ".cache" / "apuracao_renda"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

EXCLUSION_KEYWORDS_PATH = Path("config/exclusion_keywords.json")


def _compute_file_hash(file_bytes: bytes) -> str:
    """Computa hash SHA-256 dos bytes do arquivo."""
    return hashlib.sha256(file_bytes).hexdigest()


def _compute_config_hash() -> str:
    """Computa hash SHA-256 do arquivo de palavras-chave de exclusão."""
    try:
        if EXCLUSION_KEYWORDS_PATH.exists():
            content = EXCLUSION_KEYWORDS_PATH.read_bytes()
            return hashlib.sha256(content).hexdigest()[:16]  # Truncado para nome de arquivo
        return "no_config"
    except Exception:
        return "config_error"


def _get_cache_key(pdf_bytes: bytes, mode: str = "local") -> str:
    """
    Gera chave de cache única combinando hash do PDF + hash da config + versão do parser + modo.
    Formato: {pdf_hash[:16]}_{config_hash}_{parser_version}_{mode}
    """
    pdf_hash = _compute_file_hash(pdf_bytes)[:16]
    config_hash = _compute_config_hash()
    return f"{pdf_hash}_{config_hash}_{PARSER_VERSION}_{mode}"


def _get_cache_path(cache_key: str) -> Path:
    """Retorna o caminho do arquivo de cache."""
    return CACHE_DIR / f"{cache_key}.pkl"


def save_to_cache(pdf_bytes: bytes, transactions: List[Transaction], bank: str, holder: Optional[str], source_name: str, mode: str = "local") -> bool:
    """
    Salva resultado da extração no cache.
    
    Args:
        pdf_bytes: Bytes do PDF processado
        transactions: Lista de transações extraídas
        bank: Banco detectado
        holder: Nome do titular (pode ser None)
        source_name: Nome do arquivo fonte
        mode: Modo de extração ("local" ou "gemini")
        
    Returns:
        True se salvou com sucesso, False caso contrário
    """
    # Não salva cache vazio (0 transações)
    if not transactions or len(transactions) == 0:
        logger.debug(f"Não salvando cache vazio para {source_name} (modo: {mode})")
        return False
        
    try:
        cache_key = _get_cache_key(pdf_bytes, mode)
        cache_path = _get_cache_path(cache_key)
        
        cache_data = {
            "transactions": transactions,
            "bank": bank,
            "holder": holder,
            "source_name": source_name,
            "cached_at": datetime.now().isoformat(),
            "cache_version": "1.0",
            "parser_version": PARSER_VERSION,
            "mode": mode,
        }
        
        with open(cache_path, "wb") as f:
            pickle.dump(cache_data, f, protocol=pickle.HIGHEST_PROTOCOL)
            
        logger.debug(f"Cache salvo: {cache_key} ({len(transactions)} transações, modo: {mode})")
        return True
    except Exception as e:
        logger.warning(f"Falha ao salvar cache: {e}")
        return False


def load_from_cache(pdf_bytes: bytes, mode: str = "local") -> Optional[Tuple[List[Transaction], str, Optional[str], str]]:
    """
    Carrega resultado da extração do cache.
    
    Args:
        pdf_bytes: Bytes do PDF para buscar no cache
        mode: Modo de extração ("local" ou "gemini")
        
    Returns:
        Tupla (transactions, bank, holder, source_name) ou None se cache miss
    """
    try:
        cache_key = _get_cache_key(pdf_bytes, mode)
        cache_path = _get_cache_path(cache_key)
        
        if not cache_path.exists():
            logger.debug(f"Cache miss: {cache_key}")
            return None
            
        with open(cache_path, "rb") as f:
            cache_data = pickle.load(f)
            
        # Validação básica de integridade
        if not isinstance(cache_data, dict):
            logger.warning(f"Cache corrompido (formato inválido): {cache_key}")
            cache_path.unlink(missing_ok=True)
            return None
            
        required_keys = {"transactions", "bank", "holder", "source_name", "cache_version", "parser_version"}
        if not all(k in cache_data for k in required_keys):
            logger.warning(f"Cache corrompido (chaves faltando): {cache_key}")
            cache_path.unlink(missing_ok=True)
            return None
        
        # Verifica versão do parser - invalida cache se versão mudou
        if cache_data.get("parser_version") != PARSER_VERSION:
            logger.info(f"Cache invalidado por mudança de versão do parser: {cache_data.get('parser_version')} -> {PARSER_VERSION}")
            cache_path.unlink(missing_ok=True)
            return None
            
        # Verifica modo - invalida se modo diferente
        if cache_data.get("mode") != mode:
            logger.info(f"Cache invalidado por mudança de modo: {cache_data.get('mode')} -> {mode}")
            cache_path.unlink(missing_ok=True)
            return None
            
        transactions = cache_data["transactions"]
        bank = cache_data["bank"]
        holder = cache_data["holder"]
        source_name = cache_data["source_name"]
        
        if not isinstance(transactions, list):
            logger.warning(f"Cache corrompido (transações inválidas): {cache_key}")
            cache_path.unlink(missing_ok=True)
            return None
            
        logger.info(f"Cache hit: {cache_key} ({len(transactions)} transações, modo: {mode})")
        return (transactions, bank, holder, source_name)
        
    except Exception as e:
        logger.warning(f"Falha ao carregar cache: {e}")
        return None


def clear_cache() -> int:
    """
    Limpa todo o cache.
    
    Returns:
        Número de arquivos removidos
    """
    count = 0
    try:
        for cache_file in CACHE_DIR.glob("*.pkl"):
            cache_file.unlink()
            count += 1
        logger.info(f"Cache limpo: {count} arquivos removidos")
    except Exception as e:
        logger.error(f"Erro ao limpar cache: {e}")
    return count


def get_cache_stats() -> dict:
    """Retorna estatísticas do cache."""
    try:
        files = list(CACHE_DIR.glob("*.pkl"))
        total_size = sum(f.stat().st_size for f in files)
        return {
            "entries": len(files),
            "total_size_mb": round(total_size / (1024 * 1024), 2),
            "cache_dir": str(CACHE_DIR),
        }
    except Exception:
        return {"entries": 0, "total_size_mb": 0, "cache_dir": str(CACHE_DIR)}