import pytest
from datetime import date

from src.transaction_parser import Transaction
from src.rules_engine import evaluate_transaction, normalize_text


def test_exclude_same_ownership():
    """Testa exclusão de transferências de mesma titularidade."""
    tx = Transaction(
        date=date(2023, 10, 1),
        description="Transferência mesma titularidade",
        amount=1500.00
    )
    is_excluded, reason = evaluate_transaction(tx)
    assert is_excluded is True
    # O motivo agora inclui "(palavra-chave)" pois é detectado via regex de fronteira
    assert reason == "Transferência de mesma titularidade (palavra-chave)"


def test_exclude_investment():
    """Testa exclusão de rendimentos de investimentos."""
    tx = Transaction(
        date=date(2023, 10, 5),
        description="Rendimento CDB",
        amount=250.00
    )
    is_excluded, reason = evaluate_transaction(tx)
    assert is_excluded is True
    assert reason == "Resgate/Rendimento de aplicação financeira"


def test_exclude_gambling():
    """Testa exclusão de créditos de apostas."""
    tx = Transaction(
        date=date(2023, 10, 10),
        description="PIX recebido Bet",
        amount=500.00
    )
    is_excluded, reason = evaluate_transaction(tx)
    assert is_excluded is True
    assert reason == "Crédito de aposta/jogo de azar"


def test_include_valid_income():
    """Testa inclusão de renda válida (ex: salário)."""
    tx = Transaction(
        date=date(2023, 10, 15),
        description="Salário Empresa XYZ",
        amount=3500.00
    )
    is_excluded, reason = evaluate_transaction(tx)
    assert is_excluded is False
    assert reason == "Entrada válida de renda"


def test_debit_is_excluded():
    """Testa que débitos (is_credit=False) são excluídos da apuração de renda."""
    tx = Transaction(
        date=date(2023, 10, 20),
        description="Pagamento boleto",
        amount=120.00,
        is_credit=False  # Explícitamente débito
    )
    is_excluded, reason = evaluate_transaction(tx)
    assert is_excluded is True
    assert "débito" in reason.lower()


def test_normalize_text():
    """Testa normalização de texto para busca de palavras-chave."""
    assert normalize_text("Crédito Bet") == "credito bet"
    assert normalize_text("Rendimento CDB") == "rendimento cdb"
    assert normalize_text("Transferência Própria") == "transferencia propria"


def test_exclude_with_accents_and_uppercase():
    """Testa exclusão mesmo com acentos e caixa alta."""
    tx = Transaction(
        date=date(2023, 10, 25),
        description="RESGATE FUNDO INVESTIMENTO",
        amount=1000.00
    )
    is_excluded, reason = evaluate_transaction(tx)
    assert is_excluded is True
    assert reason == "Resgate/Rendimento de aplicação financeira"


def test_fallback_holder_name_never_triggers_same_ownership():
    """BUG FIX: Nome de titular fallback (ex: 'Titular Não Identificado') NUNCA deve disparar regra de mesma titularidade.
    
    Antes do fix: 'Titular Não Identificado' gerava tokens ['titular', 'nao', 'identificado'] 
    que casavam com 'Lancamento nao identificado' (2 hits: 'nao', 'identificado').
    """
    fallback_names = [
        "Titular Não Identificado",
        "Titular Nao Identificado", 
        "Titular Não Informado",
        "Titular Nao Informado",
        "Titular Desconhecido",
        "Não Identificado",
        "Nao Identificado",
        "",
        None,
    ]
    
    for holder_name in fallback_names:
        # Transação com descrição que contém "nao identificado" (comum em OCR ruim)
        tx = Transaction(
            date=date(2023, 10, 1),
            description="Lancamento nao identificado",
            amount=100.00,
            is_credit=True,
        )
        is_excluded, reason = evaluate_transaction(tx, holder_name=holder_name)
        # NUNCA deve ser excluída por "mesma titularidade" quando holder é fallback
        assert not (is_excluded and "mesma titularidade" in reason.lower()), \
            f"Falhou para holder_name={holder_name!r}: {reason}"


def test_same_ownership_still_works_for_real_names():
    """Garante que a regra de mesma titularidade ainda funciona para nomes reais."""
    tx = Transaction(
        date=date(2023, 10, 1),
        description="Transferencia para Maria Silva",
        amount=100.00,
        is_credit=True,
    )
    is_excluded, reason = evaluate_transaction(tx, holder_name="Maria Silva")
    assert is_excluded is True
    assert "mesma titularidade" in reason.lower()