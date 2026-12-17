"""
Gerenciador de cache persistente baseado em SHA-256 para extração de PDFs.

Arquitetura:
- Chave de cache = SHA-256(bytes_do_pdf) + SHA-256(config/exclusion_keywords.json) + hash do pipeline
- Armazenamento em ~/.cache/apuracao_renda/ (cross-platform)
- Invalidação automática quando exclusion_keywords.json muda OU quando código do pipeline muda
- Serialização via pickle para preservar objetos Transaction (Decimal, date, etc.)
- Versionamento AUTOMÁTICO do pipeline via hash dos arquivos fonte
- PROIBIÇÃO ABSOLUTA: Nunca cachear resultado vazio (0 transações) ou erro
- Separação estrita de namespace por modo: "local", "gemini", "force_gemini"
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

# Arquivos que compõem o pipeline de extração (mudanças nestes arquivos invalidam o cache)
PIPELINE_SOURCE_FILES = [
    "src/pdf_extractor.py",
    "src/transaction_parser.py",
    "src/rules_engine.py",
    "src/bank_detector.py",
    "config/exclusion_keywords.json",
]

def _compute_pipeline_hash() -> str:
    """
    Computa hash SHA-256 do conteúdo dos arquivos do pipeline.
    Isso gera versionamento AUTOMÁTICO - qualquer mudança no código invalida o cache.
    """
    hasher = hashlib.sha256()
    for rel_path in PIPELINE_SOURCE_FILES:
        abs_path = Path(rel_path)
        if abs_path.exists():
            try:
                content = abs_path.read_bytes()
                hasher.update(content)
            except Exception:
                pass
    return hasher.hexdigest()[:16]  # 16 chars = 64 bits, suficiente para versionamento

# Pipeline version computado automaticamente na inicialização
PIPELINE_VERSION = _compute_pipeline_hash()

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
            return hashlib.sha256(content).hexdigest()[:16]
        return "no_config"
    except Exception:
        return "config_error"


def _get_cache_key(pdf_bytes: bytes, mode: str = "local") -> str:
    """
    Gera chave de cache única combinando:
    - hash do PDF (16 chars)
    - hash da config de exclusão (16 chars)  
    - hash do pipeline/versão do código (16 chars)
    - modo de extração (local, gemini, force_gemini)
    Formato: {pdf_hash}_{config_hash}_{pipeline_version}_{mode}
    """
    pdf_hash = _compute_file_hash(pdf_bytes)[:16]
    config_hash = _compute_config_hash()
    return f"{pdf_hash}_{config_hash}_{PIPELINE_VERSION}_{mode}"


def _get_cache_path(cache_key: str) -> Path:
    """Retorna o caminho do arquivo de cache."""
    return CACHE_DIR / f"{cache_key}.pkl"


def save_to_cache(pdf_bytes: bytes, transactions: List[Transaction], bank: str, holder: Optional[str], source_name: str, mode: str = "local") -> bool:
    """
    Salva resultado da extração no cache.
    
    PROIBIÇÃO ABSOLUTA: Nunca salva cache com 0 transações ou erro.
    
    Args:
        pdf_bytes: Bytes do PDF processado
        transactions: Lista de transações extraídas
        bank: Banco detectado
        holder: Nome do titular (pode ser None)
        source_name: Nome do arquivo fonte
        mode: Modo de extração ("local", "gemini", "force_gemini")
        
    Returns:
        True se salvou com sucesso, False caso contrário
    """
    # PROIBIÇÃO ABSOLUTA: Não salva cache vazio (0 transações) ou com erro
    if not transactions or len(transactions) == 0:
        logger.debug(f"PROIBIDO: Não salvando cache vazio para {source_name} (modo: {mode})")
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
            "cache_version": "2.0",  # Versão do formato de cache
            "pipeline_version": PIPELINE_VERSION,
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
    
    REGRAS:
    - Cache legacy com 0 transações é tratado como MISS e removido automaticamente
    - Mudança de pipeline_version invalida o cache
    - Mudança de modo invalida o cache (separação estrita de namespaces)
    
    Args:
        pdf_bytes: Bytes do PDF para buscar no cache
        mode: Modo de extração ("local", "gemini", "force_gemini")
        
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
            
        required_keys = {"transactions", "bank", "holder", "source_name", "cache_version", "pipeline_version", "mode"}
        if not all(k in cache_data for k in required_keys):
            logger.warning(f"Cache legacy/corrompido (chaves faltando): {cache_key}")
            cache_path.unlink(missing_ok=True)
            return None
        
        # Verifica versão do pipeline - invalida cache se código mudou
        if cache_data.get("pipeline_version") != PIPELINE_VERSION:
            logger.info(f"Cache invalidado por mudança de pipeline: {cache_data.get('pipeline_version')} -> {PIPELINE_VERSION}")
            cache_path.unlink(missing_ok=True)
            return None
            
        # Verifica modo - invalida se modo diferente (separação estrita de namespaces)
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
        
        # PROIBIÇÃO ABSOLUTA: Cache legacy com 0 transações = MISS + remoção automática
        if len(transactions) == 0:
            logger.warning(f"Cache legacy com 0 transações detectado e removido: {cache_key}")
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
            "pipeline_version": PIPELINE_VERSION,
        }
    except Exception:
        return {"entries": 0, "total_size_mb": 0, "cache_dir": str(CACHE_DIR), "pipeline_version": PIPELINE_VERSION}


def get_pipeline_version() -> str:
    """Retorna a versão atual do pipeline (para debug/info)."""
    return PIPELINE_VERSION