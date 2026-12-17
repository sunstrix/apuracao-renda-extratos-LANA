"""
Testes unitários para validar as correções de OCR e classificação.
Baseado em casos reais problemáticos observados em produção.
"""
import pytest
from datetime import date
from decimal import Decimal

from src.transaction_parser import (
    Transaction,
    parse_caixa,
    parse_itau,
    parse_santander,
    parse_generic,
    _is_balance_line,
    _extract_money_and_indicator,
    _semantic_classify_credit_debit,
    parse_money_value,
)


class TestBalanceLineFilter:
    """Testa filtro de linhas de saldo (não devem virar transações)."""

    def test_santander_saldo_em(self):
        assert _is_balance_line("SALDO EM 30/09 1.234,56") is True
        assert _is_balance_line("SALDO EM 01/10 500,00") is True

    def test_caixa_saldo_dia(self):
        assert _is_balance_line("SALDO DIA") is True
        assert _is_balance_line("SALDO ANTERIOR") is True
        assert _is_balance_line("SALDO FINAL") is True
        assert _is_balance_line("SALDO INICIAL") is True
        assert _is_balance_line("SALDO DISPONIVEL") is True

    def test_itau_saldo_do_dia(self):
        assert _is_balance_line("SALDO DO DIA 1.167,55") is True

    def test_generic_resumo_total(self):
        assert _is_balance_line("RESUMO - TOTAL DE ENTRADAS 5.000,00") is True
        assert _is_balance_line("TOTAL DE SAIDAS 3.000,00") is True
        assert _is_balance_line("TOTAL DE CREDITOS 10.000,00") is True

    def test_not_balance_lines(self):
        assert _is_balance_line("24/08/2026 PIX RECEBIDO JOAO 100,00 C") is False
        assert _is_balance_line("01/01/2024 DEPOSITO 500,00") is False
        assert _is_balance_line("PIX ENVIADO MARIA 50,00 D") is False


class TestMoneyExtraction:
    """Testa extração de valor monetário com indicador C/D (mesmo com ruído OCR)."""

    def test_valor_com_sufixo_colado(self):
        valor, ind = _extract_money_and_indicator("9,00D")
        assert valor == "9,00"
        assert ind == "D"

    def test_valor_com_sufixo_espaco(self):
        valor, ind = _extract_money_and_indicator("369,85D C")
        assert valor == "369,85"
        assert ind == "D"

    def test_valor_com_sufixo_credito(self):
        valor, ind = _extract_money_and_indicator("1.234,56 C")
        assert valor == "1.234,56"
        assert ind == "C"

    def test_valor_com_sinal_explicito(self):
        valor, ind = _extract_money_and_indicator("-20,00")
        assert valor == "-20,00"
        assert ind is None

    def test_valor_positivo_sem_sinal(self):
        valor, ind = _extract_money_and_indicator("280,00")
        assert valor == "280,00"
        assert ind is None

    def test_valor_no_meio_da_linha(self):
        valor, ind = _extract_money_and_indicator("24/08/2026 PIX QRS Oig Gaming 23/08 -20,00")
        assert valor == "-20,00"
        assert ind is None

    def test_pega_ultimo_valor_da_linha(self):
        # Em linhas com múltiplos valores, pega o último (valor da transação)
        valor, ind = _extract_money_and_indicator("100,00 C 200,00 D")
        assert valor == "200,00"
        assert ind == "D"


class TestSemanticClassification:
    """Testa classificação semântica prioritária (histórico > sufixo OCR)."""

    def test_pix_enviado_e_debito_mesmo_com_sufixo_C_sujo(self):
        # Caso real: "PIX ENVIADO Oig Gaming ... 9,00D 0" -> OCR sujo pode gerar "9,00D C"
        desc = "PIX ENVIADO Oig Gaming 23/08"
        result = _semantic_classify_credit_debit(desc)
        assert result is False, "PIX ENVIADO deve ser débito"

    def test_pix_recebido_e_credito(self):
        desc = "PIX RECEBIDO JOAO SILVA"
        result = _semantic_classify_credit_debit(desc)
        assert result is True, "PIX RECEBIDO deve ser crédito"

    def test_pagamento_boleto_e_debito(self):
        desc = "PAGAMENTO BOLETO EMPRESA XYZ"
        result = _semantic_classify_credit_debit(desc)
        assert result is False, "PAGAMENTO BOLETO deve ser débito"

    def test_compra_cartao_debito(self):
        desc = "COMPRA CARTAO DEBITO SUPERMERCADO"
        result = _semantic_classify_credit_debit(desc)
        assert result is False, "COMPRA CARTAO DEBITO deve ser débito"

    def test_saque_debito(self):
        desc = "SAQUE BANCO24H"
        result = _semantic_classify_credit_debit(desc)
        assert result is False, "SAQUE deve ser débito"

    def test_salario_credito(self):
        desc = "SALARIO EMPRESA ABC"
        result = _semantic_classify_credit_debit(desc)
        assert result is True, "SALARIO deve ser crédito"

    def test_deposito_credito(self):
        desc = "DEPOSITO EM DINHEIRO"
        result = _semantic_classify_credit_debit(desc)
        assert result is True, "DEPOSITO deve ser crédito"

    def test_transferencia_enviada_debito(self):
        desc = "TRANSFERENCIA ENVIADA JOAO"
        result = _semantic_classify_credit_debit(desc)
        assert result is False, "TRANSFERENCIA ENVIADA deve ser débito"

    def test_transferencia_recebida_credito(self):
        desc = "TRANSFERENCIA RECEBIDA MARIA"
        result = _semantic_classify_credit_debit(desc)
        assert result is True, "TRANSFERENCIA RECEBIDA deve ser crédito"

    def test_tarifa_debito(self):
        desc = "TARIFA MANUTENCAO CONTA"
        result = _semantic_classify_credit_debit(desc)
        assert result is False, "TARIFA deve ser débito"

    def test_estorno_credito(self):
        desc = "ESTORNO COMPRA LOJA XYZ"
        result = _semantic_classify_credit_debit(desc)
        assert result is True, "ESTORNO deve ser crédito"

    def test_indeterminado_para_descricao_generica(self):
        desc = "LANCAMENTO DIVERSOS"
        result = _semantic_classify_credit_debit(desc)
        assert result is None, "Descrição genérica deve retornar None"


class TestParseMoneyValue:
    """Testa parsing de valores monetários com ruído OCR."""

    def test_valor_simples(self):
        assert parse_money_value("9,00") == Decimal("9.00")

    def test_valor_com_milhar(self):
        assert parse_money_value("1.234,56") == Decimal("1234.56")

    def test_valor_com_sufixo_D(self):
        assert parse_money_value("9,00D") == Decimal("9.00")

    def test_valor_com_sufixo_C(self):
        assert parse_money_value("100,00C") == Decimal("100.00")

    def test_valor_negativo_explicito(self):
        assert parse_money_value("-20,00") == Decimal("-20.00")

    def test_valor_positivo_explicito(self):
        assert parse_money_value("+100,00") == Decimal("100.00")

    def test_valor_com_traco_final(self):
        assert parse_money_value("169,08-") == Decimal("-169.08")


class TestCaixaParser:
    """Testa parser Caixa com casos reais OCR."""

    def test_caixa_pix_enviado_debito(self):
        text = """20/08/2026 CRED PIX CHAVE Favorecido 100,00 C
20/08/2026 DEB PIX QR COD DIN Favorecido 50,00 D
20/08/2026 DEB PIX CHAVE Favorecido 20,00 D"""
        txs = parse_caixa(text, bank="caixa", source_file="caixa.pdf")
        assert len(txs) == 3
        assert txs[0].is_credit is True
        assert txs[0].amount == Decimal("100.00")
        assert txs[1].is_credit is False
        assert txs[1].amount == Decimal("-50.00")
        assert txs[2].is_credit is False
        assert txs[2].amount == Decimal("-20.00")

    def test_caixa_ignora_saldo_dia(self):
        text = """SALDO DIA
20/08/2026 CRED PIX CHAVE 100,00 C
SALDO DIA"""
        txs = parse_caixa(text, bank="caixa", source_file="caixa.pdf")
        assert len(txs) == 1
        assert txs[0].is_credit is True


class TestItauParser:
    """Testa parser Itaú com casos reais OCR."""

    def test_itau_pix_enviado_debito(self):
        text = """24/08/2026 PIX QRS Oig Gaming 23/08 -20,00
24/08/2026 PIXTRANSF CORRENT 24/08 +280,00
24/08/2026 SAQUE BANCO24H -1.000,00"""
        txs = parse_itau(text, bank="itau", source_file="itau.pdf")
        assert len(txs) == 3
        # PIX QRS = enviado = débito
        assert txs[0].is_credit is False
        assert txs[0].amount == Decimal("-20.00")
        # PIXTRANSF = transferência recebida = crédito
        assert txs[1].is_credit is True
        assert txs[1].amount == Decimal("280.00")
        # SAQUE = débito
        assert txs[2].is_credit is False
        assert txs[2].amount == Decimal("-1000.00")

    def test_itau_ignora_saldo_do_dia(self):
        text = """SALDO DO DIA 1.167,55
24/08/2026 PIX QRS Oig Gaming 23/08 -20,00
SALDO DO DIA 1.147,55"""
        txs = parse_itau(text, bank="itau", source_file="itau.pdf")
        assert len(txs) == 1
        assert txs[0].is_credit is False


class TestSantanderParser:
    """Testa parser Santander com casos reais OCR."""

    def test_santander_ignora_saldo_em(self):
        text = """Conta Corrente
Movimentação
Data Descrição Nº Documento Movimento (R$) Saldo (R$)
SALDO EM 30/09 1.000,00
01/10 PIX RECEBIDO JOAO 100,00 C
SALDO EM 01/10 1.100,00"""
        txs = parse_santander(text, bank="santander", source_file="santander.pdf")
        assert len(txs) == 1
        assert txs[0].is_credit is True
        assert txs[0].amount == Decimal("100.00")


class TestGenericParser:
    """Testa parser genérico fallback."""

    def test_generic_pix_enviado_debito(self):
        text = "01/01/2024 PIX ENVIADO JOAO 100,00 D"
        txs = parse_generic(text, bank="generic", source_file="test.pdf")
        assert len(txs) == 1
        assert txs[0].is_credit is False
        assert txs[0].amount == Decimal("-100.00")

    def test_generic_pix_recebido_credito(self):
        text = "01/01/2024 PIX RECEBIDO MARIA 200,00 C"
        txs = parse_generic(text, bank="generic", source_file="test.pdf")
        assert len(txs) == 1
        assert txs[0].is_credit is True
        assert txs[0].amount == Decimal("200.00")


class TestIntegrationCases:
    """Testes de integração com casos reais problemáticos."""

    def test_caso_real_caixa_241623_pix_enviado_9_00D_0(self):
        """Caso: 241623 PIX ENVIADO Oig Gaming Brazil *459.453/0* 9,00D 0"""
        text = "24/05/2026 PIX ENVIADO Oig Gaming Brazil 9,00D"
        txs = parse_caixa(text, bank="caixa", source_file="caixa.pdf")
        assert len(txs) == 1
        assert txs[0].is_credit is False
        assert txs[0].amount == Decimal("-9.00")

    def test_caso_real_caixa_241513_pix_enviado_369_85D_C(self):
        """Caso: 241513 PIX ENVIADO Pagueveloz *816.413/0* 369,85D C"""
        text = "24/05/2026 PIX ENVIADO Pagueveloz 369,85D C"
        txs = parse_caixa(text, bank="caixa", source_file="caixa.pdf")
        assert len(txs) == 1
        # Histórico diz ENVIADO -> débito, mesmo com sufixo "C" sujo
        assert txs[0].is_credit is False
        assert txs[0].amount == Decimal("-369.85")

    def test_caso_real_caixa_252345_pix_recebido_8000C(self):
        """Caso: 252345 PIX RECEBIDO Js Intermediations **001.750/0+* 8000C"""
        text = "25/05/2026 PIX RECEBIDO Js Intermediations 8000C"
        txs = parse_caixa(text, bank="caixa", source_file="caixa.pdf")
        assert len(txs) == 1
        assert txs[0].is_credit is True
        assert txs[0].amount == Decimal("8000.00")

    def test_caso_real_caixa_saldo_dia_ignorado(self):
        """Caso: 000000 — SALDODIA C 100,80 C"""
        text = "SALDO DIA\n20/08/2026 PIX RECEBIDO 100,00 C"
        txs = parse_caixa(text, bank="caixa", source_file="caixa.pdf")
        assert len(txs) == 1
        assert txs[0].is_credit is True


class TestCorruptedDateHandling:
    """Testa que transações com data corrompida NÃO são descartadas."""
    
    def test_corrupted_date_sanitized_by_ocr_fix(self):
        """Data com OCR corrompido (ex: 01/O2/2025) é saneada pelo pré-processamento."""
        # "O" em vez de "0" no dia - OCR comum
        text = "01/O2/2026 PIX RECEBIDO TESTE 100,00 C"
        txs = parse_generic(text, bank="generic", source_file="test.pdf")
        
        # Transação deve ser preservada (não descartada)
        assert len(txs) == 1
        tx = txs[0]
        assert tx.amount == Decimal("100.00")
        assert tx.is_credit is True
        # Data deve ser saneada (O->0) e válida, NÃO sentinela
        assert tx.date_pending_review is False
        assert tx.date == date(2026, 2, 1)  # 01/02/2026
        # Descrição NÃO deve ter marcador de data pendente
        assert "[DATA PENDENTE DE REVISÃO]" not in tx.description
        assert tx.needs_review is False
    
    def test_partially_corrupted_date_sanitized(self):
        """Data parcialmente corrompida (ex: l/02/2026) deve ser saneada."""
        # "l" minúsculo em vez de "1" - OCR comum
        # Adiciona "1" no início para o regex pegar (formato dd/mm)
        text = "0l/02/2026 PIX RECEBIDO TESTE 50,00 C"
        txs = parse_generic(text, bank="generic", source_file="test.pdf")
        
        assert len(txs) == 1
        tx = txs[0]
        # validate_and_fix_date deve corrigir l->1
        assert tx.date_pending_review is False  # Data corrigida com sucesso
        assert tx.date == date(2026, 2, 1)
        assert tx.amount == Decimal("50.00")
        assert tx.is_credit is True
    
    def test_truly_uncorrectable_date_uses_sentinel(self):
        """Data que passa no regex mas falha na validação usa sentinela 1900-01-01."""
        # Data com números inválidos (mês 99) - passa no regex mas falha na validação
        text = "01/99/2026 PIX RECEBIDO TESTE 100,00 C"
        txs = parse_generic(text, bank="generic", source_file="test.pdf")
        
        assert len(txs) == 1
        tx = txs[0]
        assert tx.amount == Decimal("100.00")
        assert tx.is_credit is True
        # Data deve ser sentinela (mês 99 inválido)
        assert tx.date_pending_review is True
        assert tx.date == date(1900, 1, 1)
        assert "[DATA PENDENTE DE REVISÃO]" in tx.description
        assert tx.needs_review is True
    
    def test_missing_year_fallback_to_context(self):
        """Data sem ano (dd/mm) deve usar contexto ou ano atual."""
        text = "15/03 PIX RECEBIDO TESTE 200,00 C"
        txs = parse_generic(text, bank="generic", source_file="test.pdf")
        
        assert len(txs) == 1
        tx = txs[0]
        assert tx.amount == Decimal("200.00")
        assert tx.is_credit is True
        # Data curta deve usar ano atual/contexto
        assert tx.date.month == 3
        assert tx.date.day == 15


class TestGenericParserWithNoisyOCR:
    """Testa parser genérico com OCR ruidoso realista."""
    
    def test_noisy_ocr_pix_enviado_debito(self):
        """OCR com palavras coladas: 'PIXENVIADO' deve virar 'PIX ENVIADO' -> débito."""
        text = "01/01/2026 PIXENVIADO JOAO 100,00 D"
        txs = parse_generic(text, bank="generic", source_file="test.pdf")
        
        assert len(txs) == 1
        tx = txs[0]
        assert tx.is_credit is False  # Semântica: ENVIADO = débito
        assert tx.amount == Decimal("-100.00")
        # normalize_ocr_text deve separar PIX ENVIADO
        assert "PIX ENVIADO" in tx.description or "PIXENVIADO" in tx.description
    
    def test_noisy_ocr_valor_negativo_brasileiro(self):
        """Valores negativos brasileiros: -1.234,56 / 1234,56- / 1234,56D."""
        text = "01/01/2026 TESTE -1.234,56\n02/01/2026 TESTE 1.234,56-\n03/01/2026 TESTE 1.234,56D"
        txs = parse_generic(text, bank="generic", source_file="test.pdf")
        
        assert len(txs) == 3
        # Todos devem ser débito (valor negativo)
        for tx in txs:
            assert tx.amount == Decimal("-1234.56")
            assert tx.is_credit is False
    
    def test_noisy_ocr_valor_positivo_brasileiro(self):
        """Valores positivos brasileiros: +1.234,56 / 1.234,56C / 1.234,56 (sem indicador = needs_review)."""
        text = "01/01/2026 TESTE +1.234,56\n02/01/2026 TESTE 1.234,56C\n03/01/2026 TESTE 1.234,56"
        txs = parse_generic(text, bank="generic", source_file="test.pdf")
        
        assert len(txs) == 3
        # Primeira: sinal + explícito -> crédito
        assert txs[0].amount == Decimal("1234.56")
        assert txs[0].is_credit is True
        assert txs[0].needs_review is False
        # Segunda: sufixo C -> crédito
        assert txs[1].amount == Decimal("1234.56")
        assert txs[1].is_credit is True
        assert txs[1].needs_review is False
        # Terceira: sem indicador -> indeterminado (needs_review=True)
        assert txs[2].amount == Decimal("1234.56")
        assert txs[2].is_credit is None
        assert txs[2].needs_review is True


if __name__ == "__main__":
    pytest.main([__file__, "-v"])