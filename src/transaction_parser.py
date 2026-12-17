"""
Conversão de texto bruto (OCR/camada textual) em transações.
Arquitetura:
detect_bank() (bank_detector) escolhe o parser específico;
parse_nubank(): layout "dd MMM yyyy" com ruído de OCR, seções
Total de entradas/saídas, classificação crédito/débito em camadas,
look-ahead de valor inline (FIX H/J) e ALINHAMENTO POSICIONAL POR
PÁGINA com o bloco "VALORES EM R$" (FIX N, rodada 5);
parse_itau/bradesco/santander/caixa/bb/picpay: variações do layout dd/mm;
parse_generic(): fallback universal.
RODADA 10 - CORREÇÕES CRÍTICAS OCR:
- Filtro obrigatório de linhas de saldo (SALDODIA, SALDO DO DIA, SALDO ANTERIOR, etc.)
- Classificação semântica prioritária: histórico da transação > sufixo OCR sujo
- Limpeza de valores monetários com letras coladas (ex: "9,00D" -> 9.00 + D)
- Regex robusto para capturar valor + indicador C/D mesmo com ruído
- Normalização de texto OCR para separar palavras coladas
- Validação de datas para evitar anos impossíveis (ex: 04/07/418)
"""
import re
import logging
import unicodedata
import hashlib
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, getcontext, InvalidOperation
from typing import Any, Dict, List, Optional, Set, Tuple
from dateutil import parser as date_parser



# Configuração de precisão para valores monetários (2 casas decimais)
getcontext().prec = 28
getcontext().rounding = 'ROUND_HALF_UP'

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Normalização e helpers genéricos
# ---------------------------------------------------------------------------
def _normalize_text(text: str) -> str:
    """Remove acentos e baixa caixa para análise estatística/semântica."""
    nfkd = unicodedata.normalize("NFKD", text or " ")
    return "".join(c for c in nfkd if unicodedata.category(c) != "Mn").lower()

@dataclass
class Transaction:
    date: date
    description: str
    amount: Decimal
    is_credit: Optional[bool] = None
    bank: str = ""
    source_file: str = ""
    needs_review: bool = False
    manually_confirmed: bool = False
    # CORREÇÃO: Flag para datas corrompidas/ilegíveis pelo OCR que não puderam ser corrigidas
    # Quando True, a data é um sentinela (1900-01-01) e a transação requer revisão humana
    date_pending_review: bool = False

# ---------------------------------------------------------------------------
# Constantes compartilhadas
# ---------------------------------------------------------------------------
MESES_PT = {
    "JAN": 1, "FEV": 2, "MAR": 3, "ABR": 4, "MAI": 5, "JUN": 6,
    "JUL": 7, "AGO": 8, "SET": 9, "OUT": 10, "NOV": 11, "DEZ": 12,
}
DATE_FULL_REGEX = r'\b(\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4})\b'
DATE_SHORT_REGEX = r'^(\d{1,2}[/.-]\d{1,2})\b'
MONTH_HEADER_REGEX = r'^(0[1-9]|1[0-2])/\d{2,4}$'
# Regex melhorado: captura valor monetário BR + indicador opcional C/D (mesmo colado)
# Exemplos: "1.234,56", "1234,56", "9,00D", "369,85D", "-1.234,56", "+1.234,56"
MONEY_REGEX = r'(?:R\$\s*)?([-+]?(?:\d{1,3}(?:\.\d{3})+|\d+),\d{2})\s*([CD])?'
MONEY_END_REGEX = r'([-+]?(?:\d{1,3}(?:\.\d{3})+|\d+),\d{2})\s*([CD])?\s*$'
MONEY_ONLY_REGEX = r'[-+]?\d{1,3}(?:\.\d{3})*,\d{2}'

# Palavras-chave para identificar linhas de SALDO (devem ser IGNORADAS, não são movimentação)
BALANCE_KEYWORDS = (
    "SALDODIA", "SALDO DIA", "SALDO DO DIA", "SALDO ANTERIOR", "SALDO FINAL",
    "SALDO INICIAL", "SALDO DISPONIVEL", "SALDO DISPONÍVEL", "SALDO BLOQUEADO",
    "SALDO TOTAL", "RESUMO", "TOTAL DE ENTRADAS", "TOTAL DE SAIDAS", "TOTAL DE SAÍDAS",
    "TOTAL DE CREDITOS", "TOTAL DE DEBITOS", "TOTAL DE DÉBITOS", "TOTAL CRÉDITOS",
    "SALDO CREDOR", "SALDO DEVEDOR", "SALDO EM", "SALDO ATUAL", "SALDO ANTERIOR",
)

SKIP_LINE_PREFIXES = (
    "SALDO ", "EXTRATO ", "PERIODO ", "PERÍODO ", "PAGINA ", "PÁGINA ",
    "BANCO ", "AGENCIA ", "AGÊNCIA ", "CONTA ", "CPF ", "CNPJ ",
    "DATA ", "HISTORICO ", "HISTÓRICO ", "LANCAMENTO ", "LANÇAMENTO ",
    "MOVIMENTACAO ", "MOVIMENTAÇÃO ", "CLIENTE ", "ENDERECO ", "ENDEREÇO ",
    "VALORES EM R$ ",
    # Cabeçalhos de período comuns em extratos Caixa/Banco do Brasil/etc.
    "JANEIRO ATÉ ", "FEVEREIRO ATÉ ", "MARÇO ATÉ ", "ABRIL ATÉ ", "MAIO ATÉ ", "JUNHO ATÉ ",
    "JULHO ATÉ ", "AGOSTO ATÉ ", "SETEMBRO ATÉ ", "OUTUBRO ATÉ ", "NOVEMBRO ATÉ ", "DEZEMBRO ATÉ ",
    "JAN ATÉ ", "FEV ATÉ ", "MAR ATÉ ", "ABR ATÉ ", "MAI ATÉ ", "JUN ATÉ ",
    "JUL ATÉ ", "AGO ATÉ ", "SET ATÉ ", "OUT ATÉ ", "NOV ATÉ ", "DEZ ATÉ ",
    "JANEIRO | ATÉ ", "FEVEREIRO | ATÉ ", "MARÇO | ATÉ ", "ABRIL | ATÉ ", "MAIO | ATÉ ", "JUNHO | ATÉ ",
    "JULHO | ATÉ ", "AGOSTO | ATÉ ", "SETEMBRO | ATÉ ", "OUTUBRO | ATÉ ", "NOVEMBRO | ATÉ ", "DEZEMBRO | ATÉ ",
)

# Keywords anti-lixo (para o fallback genérico NÃO capturar linhas de tabelas informativas)
GENERIC_ANTI_LIXO_KEYWORDS_NORM = tuple(_normalize_text(k) for k in (
    "salario minimo ", "dolar comercial ", "euro ", "ipca ", "inpc ", "igpm ",
    "incc ", "cdi ", "poupanca ", "ibovespa ", "% indexador ", "minhas reservas ",
    "aplicacao n ", "rendimento bruto ", "valor ir/iof ", "valor liquido ",
    "saldo anterior ", "saldo atual ", "valor inicial ", "valor bruto ",
    "valor principal ", "data de vencimento ", "pagamento de juros ",
))

# --- Nubank -----------------------------------------------------------------
NU_TX_STARTERS = (
    "Transferência ", "Transferencia ", "Compra ", "Pagamento ", "Depósito ",
    "Deposito ", "Resgate ", "Estorno ", "Reembolso ", "Débito ", "Debito ", "Pix ",
)
NU_CONT_HINTS = (
    "agência ", "agencia ", "conta: ", "cnpj ", "cpf ", "pagamentos -", "- nu ",
    "unibanco ", "santander ", "bradesco ", "pagseguro ", "mercado ", "stone ",
    "adyen ", "ebanx ", "asaas ", "cloudwalk ", "neon ", "caixa ", "bco ",
    "itaú ", "itau ", "cora ", "btg ", "amazonia ", "efí ", "efi ",
)
NU_DATE_HDR_RE = re.compile(r'(\d{1,3})\s*([A-Za-z]{3,9}).?\sZ?\s(\d{4})')
NU_SUMMARY_PREFIXES = ("saldo inicial ", "rendimento ", "saldo final ")
NU_CREDIT_HINTS = (
    "transferencia recebida ", "reembolso recebido ", "deposito de emprestimo ",
    "estorno ",
)
NU_DEBIT_HINTS = (
    "compra no debito ", "transferencia enviada ", "pagamento de fatura ",
    "debito em conta ", "resgate de emprestimo ",
)

def _month_from_token(token: str) -> Optional[int]:
    return MESES_PT.get(_normalize_text(token)[:3].upper())

def _is_balance_line(text: str) -> bool:
    """
    Detecta se a linha é um saldo (não é movimentação financeira).
    Linhas de saldo contêm palavras-chave específicas e geralmente não têm
    contraparte clara ou descrição de transação.
    """
    if not text:
        return False
    upper = text.upper()
    # Verifica palavras-chave de saldo
    for kw in BALANCE_KEYWORDS:
        if kw in upper:
            return True
    # Captura linhas como "SALDO DIA 0,00 C 112 C" ou "SALDO EM 30/09 1.234,56"
    if re.search(r'SALDO\s+(DIA|EM|ANTERIOR|FINAL|INICIAL|DISPONIVEL|TOTAL|CREDOR|DEVEDOR)\b', upper):
        return True
    # Captura "000000 — SALDODIA C 100,80 C" (OCR ruim)
    if re.search(r'\d{6}\s*—?\s*SALDO(DIA)?\b', upper):
        return True
    return False

def _is_transaction_starter(text: str) -> bool:
    """
    Detecta se a linha parece início de uma transação real (tem data + descrição + valor).
    """
    if not text:
        return False
    upper = text.upper()
    # Deve ter data no início
    if not re.match(r'^\d{1,2}/\d{1,2}(?:/\d{2,4})?', text):
        return False
    # Não deve ser linha de saldo
    if _is_balance_line(text):
        return False
    return True

def _extract_money_and_indicator(line: str) -> Tuple[Optional[str], Optional[str]]:
    """
    Extrai valor monetário e indicador C/D de uma linha, lidando com ruído OCR.
    Retorna (valor_str, indicador) onde indicador é 'C', 'D' ou None.
    Exemplos:
      "9,00D" -> ("9,00", "D")
      "369,85D C" -> ("369,85", "D")
      "1.234,56 C" -> ("1.234,56", "C")
      "-20,00" -> ("-20,00", None)
      "+1.280,00" -> ("1.280,00", None)
      "1.234,56-" -> ("1.234,56-", None)  # Sinal trailing
      "1.234,56+" -> ("1.234,56+", None)  # Sinal trailing
    """
    if not line:
        return None, None
    
    # Procura padrão: valor monetário + indicador opcional C/D (mesmo colado ou com espaço)
    # Padrão: número com vírgula decimal + opcional sinal trailing (+/-) + opcional C/D
    # Captura: grupo1=valor (com sinal leading/trailing), grupo2=indicador C/D
    matches = list(re.finditer(r'([-+]?(?:\d{1,3}(?:\.\d{3})+|\d+),\d{2}[-+]?)\s*([CD])?', line, re.IGNORECASE))
    if not matches:
        return None, None
    
    # Pega o último match (geralmente o valor da transação está no final)
    match = matches[-1]
    valor = match.group(1)
    indicador = match.group(2).upper() if match.group(2) else None
    
    return valor, indicador

def parse_money_value(text: str) -> Decimal:
    """Converte 'R$ 1.234,56' / '-1.234,56' / '1500,00' / '169,08-' / '9,00D' / '700.00' -> Decimal.
    
    Suporta ambos os formatos:
    - Brasileiro: 1.234,56 (ponto=milhar, vírgula=decimal)
    - OCR com ponto decimal: 700.00, 1.234.567.00 (ponto=decimal, pode ter ponto de milhar)
    """
    if not text:
        return Decimal('0.00')
    # Remove indicador C/D se presente no final
    cleaned = text.strip()
    # Remove sufixo C/D
    cleaned = re.sub(r'\s*[CD]$', '', cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.replace("R$", "").replace("   ", "  ").strip()
    is_negative = cleaned.startswith("-") or cleaned.endswith("-")
    cleaned = cleaned.replace("-", "").replace("+", "")
    
    # Detecta formato: se tem vírgula, assume brasileiro (ponto=milhar, vírgula=decimal)
    # Se só tem pontos, verifica se último ponto tem 2 dígitos depois -> decimal com ponto
    if ',' in cleaned:
        # Formato brasileiro: remove pontos de milhar, troca vírgula por ponto
        cleaned = cleaned.replace(".", "").replace(",", ".")
    else:
        # Sem vírgula: pode ser "700.00" ou "1.234.567.00"
        # Se último ponto tem exatamente 2 dígitos depois, trata como decimal com ponto
        # Remove pontos de milhar (exceto o último se for decimal)
        parts = cleaned.split('.')
        if len(parts) > 1 and len(parts[-1]) == 2:
            # Último ponto é decimal: junta partes de milhar e mantém último como decimal
            cleaned = ''.join(parts[:-1]) + '.' + parts[-1]
        else:
            # Sem decimal claro: remove todos os pontos (inteiro)
            cleaned = cleaned.replace(".", "")
    
    try:
        value = Decimal(cleaned)
        return -value if is_negative else value
    except (InvalidOperation, ValueError):
        return Decimal('0.00')

def _semantic_classify_credit_debit(description: str) -> Optional[bool]:
    """
    Classifica crédito/débito baseado APENAS na semântica da descrição/histórico.
    Prioridade máxima sobre qualquer sufixo OCR sujo.
    Retorna True (crédito), False (débito), ou None (indeterminado).
    """
    if not description:
        return None
    low = _normalize_text(description)
    
    # CRÉDITO EXPLÍCITO (Entrada) - palavras-chave fortes
    credit_keywords = (
        "pix recebido", "pix creditado", "pix cred", "pix credito",
        "ted recebida", "ted recebido", "doc recebido", "doc recebida",
        "deposito", "depósito", "deposito em dinheiro", "deposito cheque",
        "transferencia recebida", "transferência recebida", "transf recebida",
        "salario", "salário", "vencimento", "proventos", "remuneracao", "remuneração",
        "rendimento", "juros", "dividendo", "juros sobre capital proprio",
        "credito", "crédito", "entrada", "aporte", "estorno", "reembolso",
        "pix estorno", "ted estorno", "doc estorno",
        "resgate", "resgate aplicacao", "resgate aplicacao financeira",
    )
    
    # DÉBITO EXPLÍCITO (Saída) - palavras-chave fortes
    debit_keywords = (
        "pix enviado", "pix debitado", "pix debito", "pix débito", "pix pago",
        "pix transferido", "pix transf", "pix saida", "pix saída",
        "ted enviada", "ted enviado", "doc enviado", "doc enviada",
        "saque", "saque caixa", "saque banco24h", "saque atm", "retirada",
        "pagamento", "pagto", "pagamento boleto", "boleto pago", "boleto",
        "compra cartao", "compra cartão", "compra debito", "compra débito",
        "compra credito", "compra crédito", "cartao debito", "cartão débito",
        "tarifa", "tarifa manutencao", "tarifa manutenção", "taxa",
        "iof", "tarifa iof",
        "debito automatico", "débito automático", "debito agendado",
        "fatura", "fatura cartao", "fatura cartão",
        "transferencia enviada", "transferência enviada", "transf enviada",
        "ted saida", "ted saída", "doc saida", "doc saída",
    )
    
    # Verifica crédito primeiro (mais específico)
    for kw in credit_keywords:
        if kw in low:
            return True
    
    # Verifica débito
    for kw in debit_keywords:
        if kw in low:
            return False
    
    return None

def _semantic_credit_debit(description: str) -> Optional[bool]:
    low = _normalize_text(description)
    if any(h in low for h in NU_CREDIT_HINTS):
        return True
    if any(h in low for h in NU_DEBIT_HINTS):
        return False
    return None

def _decide_credit(amount_str: str, section: Optional[str], description: str):
    amount = parse_money_value(amount_str)
    if amount_str.startswith("-") or amount_str.startswith("+"):
        return (not amount_str.startswith("-")), amount, False
    if section == "E":
        return True, abs(amount), False
    if section == "S":
        return False, -abs(amount), False
    sem = _semantic_credit_debit(description)
    if sem is True:
        return True, abs(amount), False
    if sem is False:
        return False, -abs(amount), False
    return None, amount, True

def _infer_credit(line: str, amount_str: str) -> Optional[bool]:
    idx = line.find(amount_str)
    if idx >= 0:
        after = line[idx + len(amount_str):].strip()[:1].upper()
        if after in ("-", "D"):
            return False
        if after in ("+", "C"):
            return True
    low = _normalize_text(line)
    if any(w in low for w in ("credito", "recebido", "recebida", "entrada", "deposito", "salário", "salario")):
        return True
    if any(w in low for w in ("debito", "enviada", "enviado", "saida", "pagamento efetuado", "resgate")):
        return False
    return None

def _build_date(date_str: str, is_short: bool, context_year: Optional[int]) -> Optional[date]:
    """
    Constrói data a partir de string, lidando com anos inválidos do OCR.
    Se o ano for inválido (< 2018 ou > 2027), tenta inferir o ano correto.
    """
    try:
        if is_short:
            year = context_year or date.today().year
            return date_parser.parse(f"{date_str}/{year}", dayfirst=True).date()
        
        parsed_date = date_parser.parse(date_str, dayfirst=True).date()
        
        # Validação de ano: se ano inválido (< 2018 ou > 2027), tenta corrigir
        if parsed_date.year < 2018 or parsed_date.year > 2027:
            # Tenta inferir ano do contexto ou usa ano atual
            inferred_year = context_year or date.today().year
            if 2018 <= inferred_year <= 2027:
                try:
                    # Reconstrói a data com o ano inferido
                    day = parsed_date.day
                    month = parsed_date.month
                    return date(inferred_year, month, day)
                except ValueError:
                    pass  # Se falhar, tenta outras abordagens
            
            # Se ainda inválido, usa ano atual como fallback
            if parsed_date.year < 2018 or parsed_date.year > 2027:
                inferred_year = context_year or date.today().year
                if 2018 <= inferred_year <= 2027:
                    try:
                        return date(inferred_year, parsed_date.month, parsed_date.day)
                    except ValueError:
                        pass
        
        return parsed_date
    except (ValueError, OverflowError):
        return None


def normalize_ocr_text(text: str) -> str:
    """
    Normaliza texto extraído por OCR para melhorar a classificação.
    
    Correções aplicadas:
    1. Separa transições dígito↔letra (ex: "57ENVIADO" -> "57 ENVIADO")
    2. Separa transições minúscula→MAIÚSCULA (ex: "enviadoPIX" -> "enviado PIX")
    3. Separa palavras-chave financeiras coladas
    4. Remove prefixos numéricos de data/hora no início (ex: "2308 PIX" -> "PIX")
    5. Remove números de documento no início (ex: "2008 PIX ENVIADO" -> "PIX ENVIADO")
    6. Remove pipes/timestamps finais (ex: "18:30:08|" -> "")
    7. Remove "$" solto e "R$" quebrado
    8. Limpa espaços múltiplos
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
    
    # 5. Remove números de documento no início (ex: "2008 PIX ENVIADO" -> "PIX ENVIADO")
    # Padrão: 3-6 dígitos no início seguidos de espaço (cobre números de documento curtos)
    text = re.sub(r'^\d{3,6}\s+', '', text)
    
    # 6. Remove pipes/timestamps finais (ex: "18:30:08|" ou "18:30|" ou "|")
    text = re.sub(r'\s*\d{1,2}:\d{2}(?::\d{2})?\s*\|?\s*$', '', text)
    text = re.sub(r'\s*\|\s*$', '', text)
    
    # 7. Remove "$" solto e "R$" quebrado
    text = re.sub(r'\$\s*', '', text)
    text = re.sub(r'R\$\s*', '', text)
    
    # 8. Limpa espaços múltiplos
    text = re.sub(r'\s+', ' ', text).strip()
    
    return text


def validate_and_fix_date(date_str: str, is_short: bool, context_year: Optional[int]) -> Tuple[Optional[date], Optional[str]]:
    """
    Valida e corrige data extraída do OCR.
    
    Retorna tupla: (data_corrigida, aviso) onde aviso é None se não houver problema,
    ou uma string de aviso se a data foi corrigida.
    """
    try:
        if is_short:
            year = context_year or date.today().year
            parsed_date = date_parser.parse(f"{date_str}/{year}", dayfirst=True).date()
        else:
            parsed_date = date_parser.parse(date_str, dayfirst=True).date()
        
        # Validação de ano: se ano inválido (< 2018 ou > 2027), tenta corrigir
        if parsed_date.year < 2018 or parsed_date.year > 2027:
            # Tenta inferir ano do contexto ou usa ano atual
            inferred_year = context_year or date.today().year
            if 2018 <= inferred_year <= 2027:
                try:
                    # Reconstrói a data com o ano inferido
                    day = parsed_date.day
                    month = parsed_date.month
                    corrected_date = date(inferred_year, month, day)
                    warning = f"Data corrigida: ano {parsed_date.year} -> {inferred_year} (original: {date_str})"
                    return corrected_date, warning
                except ValueError:
                    pass
            
            # Se ainda inválido, usa ano atual como fallback
            if parsed_date.year < 2018 or parsed_date.year > 2027:
                inferred_year = context_year or date.today().year
                if 2018 <= inferred_year <= 2027:
                    try:
                        corrected_date = date(inferred_year, parsed_date.month, parsed_date.day)
                        warning = f"Data corrigida: ano {parsed_date.year} -> {inferred_year} (original: {date_str})"
                        return corrected_date, warning
                    except ValueError:
                        pass
        
        return parsed_date, None
    except (ValueError, OverflowError):
        return None, "Data inválida"

def _clean_description(line: str, date_str: str, amount_str: str) -> str:
    desc = line
    if date_str:
        desc = desc.replace(date_str, "", 1)
    if amount_str:
        desc = desc.replace(amount_str, "", 1)
    desc = desc.replace("R$", "")
    # Remove "$" solto
    desc = re.sub(r'\$\s*', '', desc)
    # Remove números de documento no início (ex: "2008 PIX ENVIADO" -> "PIX ENVIADO")
    desc = re.sub(r'^\d{3,6}\s+', '', desc)
    # Remove pipes/timestamps finais (ex: "18:30:08|" ou "18:30|" ou "|")
    desc = re.sub(r'\s*\d{1,2}:\d{2}(?::\d{2})?\s*\|?\s*$', '', desc)
    desc = re.sub(r'\s*\|\s*$', '', desc)
    return re.sub(r'\s+', ' ', desc).strip(" -–|*")


# ===========================================================================
# PRÉ-PROCESSADOR PARA OCR DO CAIXA (TABELAS COLAPSADAS)
# ===========================================================================
# Padrões de cabeçalho/período que devem ser ignorados (não são transações)
CAIXA_SKIP_PATTERNS = (
    r'^\s*\w+\s+at[eé]\s+\d{1,2}/\d{1,2}/\d{2,4}',  # "Fevereiro até 28/02/2026", "Abril até 28/04/2026"
    r'^\s*\w+\s*\|\s*at[eé]\s+\d{1,2}/\d{1,2}/\d{2,4}',  # "Agosto | até 21/08/2026"
    r'^\s*PER[IÍ]ODO',  # "PERÍODO DOS LANÇAMENTOS"
    r'^\s*LAN[CÇ]AMENTOS',  # "LANÇAMENTOS"
    r'^\s*DATA\s+M[ÊE]S',  # "DATA MÊS"
    r'^\s*CLIENTE',  # "CLIENTE"
    r'^\s*CONTA',  # "CONTA"
    r'^\s*AG[ÊE]NCIA',  # "AGÊNCIA"
    r'^\s*HIST[OÓ]RICO',  # "HISTÓRICO"
    r'^\s*FAVORECIDO',  # "FAVORECIDO"
    r'^\s*CPF/CNPJ',  # "CPF/CNPJ"
    r'^\s*VALOR',  # "VALOR"
    r'^\s*SALDO',  # "SALDO" (cabeçalho de coluna)
    r'^\s*NR\.?\s*DOC',  # "NR. DOC" / "Nº DOC"
    r'^\s*HPESSOAL',  # "HPESSOAL" (rodape)
    r'^\s*AL[ÔO]\s+CAIXA',  # "ALÔ CAIXA"
    r'^\s*SAC\s+CAIXA',  # "SAC CAIXA"
    r'^\s*OUVIDORIA',  # "OUVIDORIA"
    r'^\s*PESSOAS\s+COM\s+DEFICI[ÊE]NCIA',  # "PESSOAS COM DEFICIÊNCIA"
    r'^\s*EXTRATO',  # "EXTRATO"
    r'^\s*SALDO\s+ANTERIOR',  # "SALDO ANTERIOR" (pode vir sozinho no início)
)

# Compila os padrões de skip
CAIXA_SKIP_REGEXES = tuple(re.compile(p, re.IGNORECASE) for p in CAIXA_SKIP_PATTERNS)

def _is_caixa_skip_line(line: str) -> bool:
    """Verifica se a linha é um cabeçalho/período/rodapé que deve ser ignorado no Caixa."""
    if not line:
        return True
    line_stripped = line.strip()
    if not line_stripped:
        return True
    # Ignora linhas que são apenas números (ex: números de documento soltos)
    if re.fullmatch(r'\d{6,}', line_stripped):
        return True
    for regex in CAIXA_SKIP_REGEXES:
        if regex.search(line_stripped):
            return True
    return False

# Padrão para detectar linhas de saldo (SALDO DIA, SALDO ANTERIOR, etc. com valor)
CAIXA_BALANCE_LINE_PATTERNS = (
    r'SALDO\s+DIA',
    r'SALDO\s+ANTERIOR',
    r'SALDO\s+FINAL',
    r'SALDO\s+INICIAL',
    r'SALDO\s+DISPON[IÍ]VEL',
    r'SALDO\s+TOTAL',
    r'SALDO\s+EM\s+\d{1,2}/\d{1,2}',
)
CAIXA_BALANCE_REGEXES = tuple(re.compile(p, re.IGNORECASE) for p in CAIXA_BALANCE_LINE_PATTERNS)

def _is_caixa_balance_line(line: str) -> bool:
    """Verifica se a linha é uma linha de saldo (não é movimentação financeira)."""
    if not line:
        return False
    line_upper = line.upper()
    for regex in CAIXA_BALANCE_REGEXES:
        if regex.search(line_upper):
            return True
    return False

# ===========================================================================
# PRÉ-PROCESSADOR PARA OCR DO CAIXA (TABELAS COLAPSADAS)
# ===========================================================================
def _normalize_br_decimal(text: str) -> str:
    """
    Normaliza valores decimais brasileiros no texto OCR.
    Converte ponto para vírgula como separador decimal (ex: "700.00" -> "700,00").
    Mantém separadores de milhar (ex: "1.234,56" permanece "1.234,56").
    """
    if not text:
        return text
    # Padrão: número com ponto como separador decimal (ex: "700.00", "1.234.567.00")
    # Mas NÃO converte se já tem vírgula como decimal (ex: "1.234,56")
    # Regex: dígitos, opcional ponto de milhar, ponto decimal seguido de 2 dígitos
    # Negativo lookahead para evitar converter "1.234,56" (já tem vírgula)
    def replace_decimal(match):
        full = match.group(0)
        # Se já tem vírgula, não mexe
        if ',' in full:
            return full
        # Substitui último ponto por vírgula (separador decimal)
        return full.replace('.', ',', 1)
    
    # Padrão: \d{1,3}(?:\.\d{3})*\.\d{2}  (ex: 700.00, 1.234.567.00)
    # Mas não captura se seguido de \d (evita capturar meio de número)
    pattern = r'(?<!\d)(\d{1,3}(?:\.\d{3})*|\d+)\.(\d{2})(?!\d)'
    return re.sub(pattern, lambda m: f"{m.group(1)},{m.group(2)}", text)


def _preprocess_caixa_ocr(text: str) -> str:
    """
    Reconstrói linhas de transação a partir do OCR do Caixa onde as colunas
    da tabela (Data, Histórico, Favorecido, CPF/CNPJ, Valor, Saldo) vêm 
    colapsadas em uma única linha.
    
    Exemplo entrada OCR:
    "20/08/2026 DEB PIX QR COD DIN Favorecido Nxp Gaming Solutio **895.043/0** 10,00 D 112 C"
    
    Saída esperada (linhas separadas por \n):
    "20/08/2026 DEB PIX QR COD DIN Favorecido Nxp Gaming Solutio 10,00 D"
    "CPF/CNPJ: **895.043/0**"
    "Saldo: 112 C"
    """
    if not text:
        return text
    
    # Normaliza decimais com ponto para vírgula ANTES do processamento
    text = _normalize_br_decimal(text)
    
    lines = text.split('\n')
    processed_lines = []
    
    for line in lines:
        line = line.strip()
        if not line:
            continue
            
        # Pula cabeçalhos, rodapés e linhas de saldo
        if _is_caixa_skip_line(line):
            continue
        if _is_caixa_balance_line(line):
            # Linhas de saldo (ex: "SALDO DIA 0,00 C 112 C") não são transações
            continue
            
        # Detecta linhas do Caixa com padrão: DATA TIPO HISTÓRICO FAVORECIDO CPF VALOR SALDO
        # Onde tudo está colapsado
        # Padrão: DD/MM/YYYY seguido de CRED/DEB/SALDO/PIX etc.
        caixa_line_pattern = re.match(
            r'^(\d{2}/\d{2}/\d{4})\s+(.+)$', line
        )
        
        if caixa_line_pattern:
            date_str = caixa_line_pattern.group(1)
            rest = caixa_line_pattern.group(2)
            
            # USA _extract_money_and_indicator PARA ENCONTRAR O ÚLTIMO VALOR MONETÁRIO
            # (evita o bug do regex ancorado em $ que casava "85D C" em vez de "369,85D")
            # Procura valor + saldo (dois valores no final)
            # Primeiro, tenta achar DOIS valores monetários com sufixo C/D no final
            # Regex atualizado para aceitar vírgula OU ponto como separador decimal
            money_matches = list(re.finditer(r'([-+]?(?:\d{1,3}(?:\.\d{3})+|\d+)[.,]\d{2})\s*([CD])?', rest, re.IGNORECASE))
            
            if len(money_matches) >= 2:
                # Tem pelo menos dois valores - assume que o penúltimo é o valor da transação
                # e o último é o saldo
                valor_match = money_matches[-2]
                saldo_match = money_matches[-1]
                
                valor_str = valor_match.group(1)
                # Normaliza para vírgula
                valor_str = valor_str.replace('.', ',')
                valor_suffix = valor_match.group(2).upper() if valor_match.group(2) else ''
                saldo_str = saldo_match.group(1)
                saldo_str = saldo_str.replace('.', ',')
                saldo_suffix = saldo_match.group(2).upper() if saldo_match.group(2) else ''
                
                # Remove ambos do resto (do início do penúltimo até o fim)
                desc_part = rest[:valor_match.start()].strip()
                
                # Extrai CPF/CNPJ se presente (padrão **XXX.XXX/0**)
                cpf_match = re.search(r'(\*\*\d{3}[\./]\d{3}[\./]\d{3}/\d\*\*)', desc_part)
                cpf_str = ""
                if cpf_match:
                    cpf_str = f"CPF/CNPJ: {cpf_match.group(1)}"
                    desc_part = desc_part[:cpf_match.start()].strip()
                
                # Reconstrói linha principal da transação
                main_line = f"{date_str} {desc_part} {valor_str} {valor_suffix}"
                processed_lines.append(main_line)
                
                if cpf_str:
                    processed_lines.append(cpf_str)
                processed_lines.append(f"Saldo: {saldo_str} {saldo_suffix}")
                continue
            
            elif len(money_matches) == 1:
                # Apenas um valor monetário - usa _extract_money_and_indicator logic
                valor_match = money_matches[0]
                valor_str = valor_match.group(1)
                valor_str = valor_str.replace('.', ',')
                valor_suffix = valor_match.group(2).upper() if valor_match.group(2) else ''
                
                desc_part = rest[:valor_match.start()].strip()
                
                # Extrai CPF/CNPJ se presente
                cpf_match = re.search(r'(\*\*\d{3}[\./]\d{3}[\./]\d{3}/\d\*\*)', desc_part)
                cpf_str = ""
                if cpf_match:
                    cpf_str = f"CPF/CNPJ: {cpf_match.group(1)}"
                    desc_part = desc_part[:cpf_match.start()].strip()
                
                main_line = f"{date_str} {desc_part} {valor_str} {valor_suffix}"
                processed_lines.append(main_line)
                if cpf_str:
                    processed_lines.append(cpf_str)
                continue
        
        # Linha que não casa com o padrão - mantém como está
        processed_lines.append(line)
    
    return '\n'.join(processed_lines)

def _nu_date_from_line(line: str) -> Optional[date]:
    fixed = re.sub(r'(?<=\d)O(?=\d)', '0', line)
    fixed = re.sub(r'O(?=\d)', '0', fixed)
    m = NU_DATE_HDR_RE.search(fixed)
    if not m:
        return None
    digits, mon, year = m.groups()
    day = None
    for cand in (digits, digits[:2], digits[-2:]):
        if cand.isdigit() and 1 <= int(cand) <= 31:
            day = int(cand)
            break
    if day is None:
        return None
    month = _month_from_token(mon)
    if month is None:
        return None
    try:
        return date(int(year), month, day)
    except ValueError:
        return None

def _is_nu_header_line(line: str, low_ns: str) -> bool:
    return (
        line.startswith(NU_TX_STARTERS)
        or _nu_date_from_line(line) is not None
        or "totaldeentradas" in low_ns
        or "totaldesaidas" in low_ns
        or any(low_ns.startswith(p) for p in NU_SUMMARY_PREFIXES)
    )

# ---------------------------------------------------------------------------
# Parser genérico (fallback universal) — COM FILTRO ANTI-LIXO REFORÇADO
# ---------------------------------------------------------------------------
def _parse_generic_lines(text: str, bank: str, source_file: str, use_suffix: bool = False) -> List[Transaction]:
    transactions: List[Transaction] = []
    lines = [ln.strip() for ln in (text or "").splitlines()]
    context_year: Optional[int] = None
    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        if not line:
            i += 1
            continue
        
        # PULA LINHAS DE SALDO (não são movimentação)
        if _is_balance_line(line):
            i += 1
            continue
            
        header = re.match(MONTH_HEADER_REGEX, line)
        if header:
            context_year = int(header.group(2))
            i += 1
            continue
        if line.upper().startswith(SKIP_LINE_PREFIXES):
            i += 1
            continue
        
        line_norm = _normalize_text(line)
        if any(kw in line_norm for kw in GENERIC_ANTI_LIXO_KEYWORDS_NORM):
            i += 1
            continue
             
        # CORREÇÃO: Saneamento conservador de OCR em datas ANTES do regex
        # Substitui O/o -> 0, l/I -> 1 em padrões que parecem datas
        line_for_date = line
        # Padrão: dd/mm/aaaa ou dd/mm/aa onde letras podem ser OCR ruins
        # Substitui O/o -> 0 e l/I -> 1 em contextos de data (entre separadores / . - ou dígitos)
        line_for_date = re.sub(r'(?<=[\d/.\-])[Oo](?=[\d/.\-])', '0', line_for_date)
        line_for_date = re.sub(r'(?<=[\d/.\-])[lI](?=[\d/.\-])', '1', line_for_date)
        # Também no início da string
        line_for_date = re.sub(r'^[Oo](?=\d)', '0', line_for_date)
        line_for_date = re.sub(r'^[lI](?=\d)', '1', line_for_date)
             
        date_str: Optional[str] = None
        is_short = False
        full_dates = re.findall(DATE_FULL_REGEX, line_for_date)
        if full_dates:
            if len(full_dates) > 1:
                i += 1
                continue
            date_str = full_dates[0]
        else:
            short = re.match(DATE_SHORT_REGEX, line_for_date)
            if short:
                date_str, is_short = short.group(1), True
                
        if not date_str:
            i += 1
            continue
            
        # Usa novo extrator de valor + indicador
        amount_str, suffix = _extract_money_and_indicator(line)
        consumed_until = i
        if not amount_str:
            j = i + 1
            while j < min(i + 4, n):
                nxt = lines[j]
                if nxt:
                    amt, suf = _extract_money_and_indicator(nxt)
                    if amt:
                        amount_str, suffix = amt, suf
                        consumed_until = j
                        break
                if nxt and (re.findall(DATE_FULL_REGEX, nxt) or re.match(DATE_SHORT_REGEX, nxt)):
                    break
                j += 1
                
        if not amount_str:
            i += 1
            continue
            
        parsed_date, date_warning = validate_and_fix_date(date_str, is_short, context_year)
        
        # CORREÇÃO CRÍTICA: Não descartar transações com data corrompida
        # Se a data não pôde ser validada/corrigida, usa sentinela 1900-01-01
        # e marca date_pending_review=True para revisão humana
        date_pending_review = False
        if parsed_date is None:
            parsed_date = date(1900, 1, 1)  # Sentinela para "data pendente de revisão"
            date_pending_review = True
            logger.warning(f"Data inválida/corrompida '{date_str}' - transação preservada com data pendente de revisão: {description[:80] if 'description' in locals() else line[:80]}")
        elif date_warning:
            logger.warning(f"Data corrigida na linha: {date_warning}")
            
        description = _clean_description(line, date_str, amount_str if consumed_until == i else "")
        if consumed_until > i:
            extra = [ln for ln in lines[i + 1:consumed_until] if ln]
            if extra:
                description = (description + " " + " ".join(extra)).strip()
                
        if not description:
            description = "Lançamento não identificado"
        
        # Adiciona marcador de data pendente na descrição se aplicável
        if date_pending_review:
            description = f"[DATA PENDENTE DE REVISÃO] {description}"
            
        # Classificação: prioridade semântica > sufixo > seção
        is_credit = _semantic_classify_credit_debit(description)
        if is_credit is None:
            # Fallback para sufixo C/D
            if suffix:
                is_credit = suffix == "C"
        if is_credit is None and use_suffix:
            idx = line.find(amount_str)
            if idx >= 0:
                old_suffix = line[idx + len(amount_str):].strip()[:1].upper()
                if old_suffix in ("C", "D"):
                    is_credit = old_suffix == "C"
                    
        needs_review = is_credit is None or date_pending_review
        amount = parse_money_value(amount_str)
        if is_credit is True and amount < 0:
            amount = -amount
            
        transactions.append(Transaction(
            date=parsed_date,
            description=description,
            amount=amount,
            is_credit=is_credit,
            bank=bank,
            source_file=source_file,
            needs_review=needs_review,
            date_pending_review=date_pending_review,
        ))
        i = consumed_until + 1
    return transactions

# ---------------------------------------------------------------------------
# Parser Genérico Inteligente para Extratos Brasileiros (fallback universal)
# ---------------------------------------------------------------------------
# Detecta padrões comuns em extratos BR:
# - Data: DD/MM/AAAA ou DD/MM no início da linha
# - Descrição: texto livre com tipos conhecidos (PIX, TED, DOC, BOLETO, etc.)
# - Valor: monetário brasileiro (1.234,56 / 1234,56 / 12,34)
# - Crédito/Débito: semântica do histórico > sufixo C/D > seção > prefixo +/-
def parse_generic_br(text: str, bank: str = "generic", source_file: str = "") -> List[Transaction]:
    """
    Parser genérico inteligente para extratos bancários brasileiros.
    Usado como fallback quando parser específico do banco falha ou não existe.
    PRIORIDADE: Semântica do histórico > Sufixo C/D > Seção > Prefixo +/-
    """
    transactions: List[Transaction] = []
    lines = [ln.strip() for ln in (text or "").splitlines()]
    context_year: Optional[int] = None
    current_section = None  # "E" para entradas/créditos, "S" para saídas/débitos
    
    # Detecta ano no cabeçalho (primeiras 30 linhas)
    for line in lines[:30]:
        year_match = re.search(r'(20\d{2})', line)
        if year_match:
            year = int(year_match.group(1))
            if 2020 <= year <= 2030:
                context_year = year
                break
    
    if context_year is None:
        context_year = date.today().year
    
    # Palavras-chave para identificar seções de crédito/débito
    CREDIT_SECTION_KEYWORDS = (
        'credito', 'creditos', 'entrada', 'entradas', 'receita', 'receitas',
        'total de creditos', 'total de entradas', 'saldo credor'
    )
    DEBIT_SECTION_KEYWORDS = (
        'debito', 'debitos', 'saida', 'saidas', 'despesa', 'despesas',
        'total de debitos', 'total de saidas', 'total de saídas', 'saldo devedor'
    )
    
    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        i += 1
        if not line:
            continue
        
        # PULA LINHAS DE SALDO (não são movimentação)
        if _is_balance_line(line):
            continue
        
        low = line.lower()
        low_nospace = low.replace(' ', '')
        
        # Detecta mudança de seção (créditos/débitos)
        if any(kw in low_nospace for kw in CREDIT_SECTION_KEYWORDS) and 'total' in low_nospace:
            current_section = "E"
            continue
        if any(kw in low_nospace for kw in DEBIT_SECTION_KEYWORDS) and 'total' in low_nospace:
            current_section = "S"
            continue
        
        # Pula cabeçalhos e rodapés comuns
        if line.upper().startswith(SKIP_LINE_PREFIXES):
            continue
        
        # Filtro anti-lixo
        line_norm = _normalize_text(line)
        if any(kw in line_norm for kw in GENERIC_ANTI_LIXO_KEYWORDS_NORM):
            continue
        
        # Procura data no início da linha (DD/MM/AAAA ou DD/MM)
        date_str: Optional[str] = None
        is_short = False
        date_match = re.match(r'^(\d{1,2}/\d{1,2}/\d{2,4})', line)
        if date_match:
            date_str = date_match.group(1)
            is_short = len(date_str.split('/')[-1]) == 2
        else:
            date_match = re.match(r'^(\d{1,2}/\d{1,2})\b', line)
            if date_match:
                date_str = date_match.group(1)
                is_short = True
        
        if not date_str:
            continue
        
        # Usa novo extrator de valor + indicador
        amount_str, suffix = _extract_money_and_indicator(line)
        consumed_until = i - 1
        if not amount_str:
            # Procura nas próximas 3 linhas
            j = i
            while j < min(i + 3, n):
                nxt = lines[j]
                if not nxt:
                    j += 1
                    continue
                amt, suf = _extract_money_and_indicator(nxt)
                if amt:
                    amount_str, suffix = amt, suf
                    consumed_until = j
                    break
                # Para se achar outra data
                if re.match(r'^\d{1,2}/\d{1,2}(?:/\d{2,4})?\b', nxt):
                    break
                j += 1
        
        if not amount_str:
            continue
        
        parsed_date, date_warning = validate_and_fix_date(date_str, is_short, context_year)
        
        # CORREÇÃO CRÍTICA: Não descartar transações com data corrompida
        date_pending_review = False
        if parsed_date is None:
            parsed_date = date(1900, 1, 1)  # Sentinela para "data pendente de revisão"
            date_pending_review = True
            logger.warning(f"Data inválida/corrompida '{date_str}' - transação preservada com data pendente de revisão")
        elif date_warning:
            logger.warning(f"Data corrigida na linha: {date_warning}")
        
        # Extrai descrição (tudo entre data e valor)
        val_idx = line.find(amount_str)
        if val_idx < 0 and consumed_until > i - 1:
            # Valor na linha seguinte
            val_idx = lines[consumed_until].find(amount_str)
            desc_line = line[len(date_str):].strip()
            extra_lines = [lines[k] for k in range(i, consumed_until) if lines[k].strip()]
            if extra_lines:
                desc_line += " " + " ".join(extra_lines)
        else:
            desc_line = line[len(date_str):val_idx].strip() if val_idx > 0 else line[len(date_str):].strip()
        
        description = _clean_description(desc_line, "", amount_str)
        if not description:
            description = "Lançamento não identificado"
        
        # Adiciona marcador de data pendente na descrição se aplicável
        if date_pending_review:
            description = f"[DATA PENDENTE DE REVISÃO] {description}"
        
        # PRIORIDADE 1: Classificação semântica baseada no histórico
        is_credit = _semantic_classify_credit_debit(description)
        
        # PRIORIDADE 2: Sufixo C/D explícito
        if is_credit is None and suffix:
            is_credit = suffix == 'C'
        
        # PRIORIDADE 3: Sinal explícito no valor (leading OU trailing)
        if is_credit is None:
            if amount_str.startswith('+') or amount_str.endswith('+'):
                is_credit = True
            elif amount_str.startswith('-') or amount_str.endswith('-'):
                is_credit = False
        
        # PRIORIDADE 4: Seção atual (cabeçalho de totais)
        if is_credit is None:
            if current_section == "E":
                is_credit = True
            elif current_section == "S":
                is_credit = False
        
        needs_review = is_credit is None or date_pending_review
        amount = parse_money_value(amount_str)
        
        # Ajusta sinal conforme classificação
        if is_credit is True and amount < 0:
            amount = -amount
        elif is_credit is False and amount > 0:
            amount = -amount
        
        transactions.append(Transaction(
            date=parsed_date,
            description=description,
            amount=amount,
            is_credit=is_credit,
            bank=bank,
            source_file=source_file,
            needs_review=needs_review,
            date_pending_review=date_pending_review,
        ))
        
        i = consumed_until + 1
    
    return transactions


def parse_generic(text: str, bank: str = "generic", source_file: str = "") -> List[Transaction]:
    """Wrapper que tenta o parser genérico inteligente primeiro, depois o legado."""
    # Tenta o novo parser inteligente
    txs = parse_generic_br(text, bank=bank, source_file=source_file)
    if txs:
        return txs
    # Fallback para o parser genérico legado
    return _parse_generic_lines(text, bank, source_file)

# ---------------------------------------------------------------------------
# Parser Nubank (preservado)
# ---------------------------------------------------------------------------
def parse_nubank(text: str, bank: str = "nubank", source_file: str = "") -> List[Transaction]:
    lines = [ln.strip() for ln in (text or "").splitlines()]
    n = len(lines)
    txs: List[Transaction] = []
    current_date: Optional[date] = None
    section: Optional[str] = None
    last_tx: Optional[Transaction] = None
    summary_labels = 0
    total_lines = 0
    in_values_block = False
    pending: List[dict] = []
    values_pool: List[str] = []
    page_slots: List[Dict[str, Any]] = []
    page_values: List[str] = []
    page_had_block = False
    section_records: List[Dict[str, Any]] = []

    def _make_tx(val_str, sec, desc, dte):
        is_credit, amount, needs_review = _decide_credit(val_str, sec, desc)
        if not desc:
            desc = "Lançamento não identificado"
        tx = Transaction(date=dte or date.today(), description=desc, amount=amount,
                         is_credit=is_credit, bank=bank, source_file=source_file,
                         needs_review=needs_review)
        txs.append(tx)
        return tx

    def _credit_rec(rec, amount):
        if rec is not None:
            rec["sum"] += abs(amount)
            rec["count"] += 1

    def _fix_k(item):
        desc = item.get("desc") or "Lançamento não identificado"
        txs.append(Transaction(date=item["date"] or date.today(), description=desc,
                               amount=Decimal('0.00'), is_credit=None, bank=bank,
                               source_file=source_file, needs_review=True))

    def _close_section_residual(rec, sec_label, sec_date):
        if rec is None or rec.get("expected") is None:
            return
        resid = rec["expected"] - rec["sum"]
        if abs(resid) > Decimal('0.01'):
            logger.warning("Nubank: residual %.2f em %s", resid, source_file)
            sign = 1 if sec_label == "E" else -1
            txs.append(Transaction(date=sec_date or date.today(),
                                   description="Residual de seção não recuperado pelo OCR",
                                   amount=sign * abs(resid),
                                   is_credit=(sec_label == "E"),
                                   bank=bank, source_file=source_file, needs_review=True))
            rec["sum"] += abs(resid)

    def _flush_page():
        nonlocal page_slots, page_values, page_had_block
        if not page_slots and not page_values:
            page_had_block = False
            return
        if not page_had_block:
            run = []
            last_hdr = None
            def close_run():
                nonlocal run
                if len(run) == 1 and last_hdr is not None and last_hdr.get("total_str"):
                    it = run[0]
                    tx = _make_tx(last_hdr["total_str"], it["section"], it["desc"], it["date"])
                    _credit_rec(last_hdr["rec"], tx.amount)
                else:
                    pending.extend(run)
                run = []
            for sl in page_slots:
                if sl["kind"] == "header":
                    close_run()
                    last_hdr = sl
                else:
                    run.append(sl)
            close_run()
        else:
            slots = page_slots
            vals = page_values
            skip = max(0, len(vals) - len(slots))
            paired = vals[skip:]
            if len(paired) >= len(slots) and slots:
                cur_rec = None
                cur_label = None
                cur_date = None
                vi = 0
                for sl in slots:
                    if vi >= len(paired):
                        break
                    val = paired[vi]
                    vi += 1
                    if sl["kind"] == "header":
                        _close_section_residual(cur_rec, cur_label, cur_date)
                        cur_rec = sl["rec"]
                        cur_rec["expected"] = abs(parse_money_value(val))
                        cur_label = sl["section"]
                        cur_date = sl["date"]
                    else:
                        tx = _make_tx(val, sl["section"], sl["desc"], sl["date"])
                        _credit_rec(sl["rec"], tx.amount)
                _close_section_residual(cur_rec, cur_label, cur_date)
            else:
                for sl in slots:
                    if sl["kind"] == "tx":
                        _fix_k(sl)
        page_slots = []
        page_values = []
        page_had_block = False

    i = 0
    while i < n:
        line = lines[i]
        i += 1
        if not line:
            continue
        low = _normalize_text(line)
        low_ns = low.replace(" ", "").replace(";", "")
        if "valoresemr$" in low_ns:
            in_values_block = True
            page_had_block = True
            continue
        if in_values_block:
            candidate = line.replace(" ", "")
            if re.fullmatch(MONEY_ONLY_REGEX, candidate):
                page_values.append(candidate)
                values_pool.append(candidate)
                continue
            in_values_block = False
            _flush_page()
        if any(low.startswith(p) for p in NU_SUMMARY_PREFIXES):
            summary_labels += 1
            continue
        is_total_e = "totaldeentradas" in low_ns
        is_total_s = "totaldesaidas" in low_ns
        d = _nu_date_from_line(line)
        if is_total_e or is_total_s:
            total_lines += 1
            if d is not None:
                current_date = d
            section = "E" if is_total_e else "S"
            mt = re.search(MONEY_END_REGEX, line)
            total_str = mt.group(1) if mt else None
            section_rec = {
                "label": section, "date": current_date,
                "expected": (abs(parse_money_value(total_str)) if total_str else None),
                "sum": Decimal('0.00'), "count": 0,
            }
            section_records.append(section_rec)
            page_slots.append({"kind": "header", "rec": section_rec,
                               "section": section, "date": current_date,
                               "total_str": total_str})
            continue
        if d is not None:
            current_date = d
        if line.startswith(NU_TX_STARTERS):
            m = re.search(MONEY_END_REGEX, line)
            amount_str = m.group(1) if m else None
            consumed_idx = -1
            if amount_str is None:
                j = i
                while j < min(i + 4, n):
                    nxt = lines[j].strip()
                    if not nxt:
                        j += 1
                        continue
                    cand = nxt.replace(" ", "")
                    if re.fullmatch(MONEY_ONLY_REGEX, cand):
                        amount_str = cand
                        consumed_idx = j
                        break
                    low_n = _normalize_text(nxt)
                    low_n_ns = low_n.replace(" ", "").replace(";", "")
                    if _is_nu_header_line(nxt, low_n_ns):
                        break
                    if any(h in low_n for h in NU_CONT_HINTS):
                        j += 1
                        continue
                    j += 1
                if consumed_idx >= 0:
                    lines[consumed_idx] = ""
            if amount_str is not None:
                desc = _clean_description(line, "", amount_str)
                tx = _make_tx(amount_str, section, desc, current_date)
                _credit_rec(section_rec, tx.amount)
                last_tx = tx
            else:
                page_slots.append({"kind": "tx", "rec": section_rec,
                                   "section": section, "date": current_date,
                                   "desc": line})
                last_tx = None
            continue
        if last_tx is not None and d is None and any(h in low for h in NU_CONT_HINTS):
            if len(last_tx.description) < 250:
                last_tx.description = f"{last_tx.description} {line}"
            continue
    _flush_page()
    if pending:
        skip = summary_labels + total_lines
        available = values_pool[skip:]
        if len(available) == len(pending):
            for item, val in zip(pending, available):
                tx = _make_tx(val, item["section"], item["desc"], item["date"])
                _credit_rec(item.get("rec"), tx.amount)
        else:
            for item in pending:
                _fix_k(item)
    for rec in section_records:
        if rec["expected"] is not None and rec["count"] > 0:
            if abs(rec["sum"] - rec["expected"]) > Decimal('0.01'):
                logger.warning("Nubank: inconsistência de seção em %s", source_file)
    txs.sort(key=lambda t: t.date)
    return txs

# ---------------------------------------------------------------------------
# Parser C6 Bank (preservado)
# ---------------------------------------------------------------------------
def parse_c6(text: str, bank: str = "c6", source_file: str = "") -> List[Transaction]:
    transactions: List[Transaction] = []
    lines = [ln.strip() for ln in (text or "").splitlines()]
    context_year: Optional[int] = None
    i, n = 0, len(lines)
    month_header_re = re.compile(r'([A-Za-zçãáéíóú]+)\s+(\d{4})')
    balance_line_re = re.compile(r'Saldo do dia\s+\d{1,2}/\d{1,2}/\d{2,4}')
    date_re = re.compile(r'^(\d{1,2}/\d{1,2})')
    money_re = re.compile(r'(-?R$\s*\d{1,3}(?:\.\d{3})*,\d{2})')
    while i < n:
        line = lines[i]
        i += 1
        if not line:
            continue
        month_match = month_header_re.search(line)
        if month_match and '(' in line and ')' in line:
            context_year = int(month_match.group(2))
            continue
        if balance_line_re.search(line):
            continue
        if line.upper().startswith(('DATA', 'TIPO', 'DESCRIÇÃO', 'VALOR')):
            continue
        date_match = date_re.match(line)
        if not date_match:
            continue
        date_str = date_match.group(1)
        money_matches = money_re.findall(line)
        if not money_matches:
            continue
        amount_str = money_matches[-1]
        is_credit = None
        if 'Entrada' in line:
            is_credit = True
        elif 'Saida' in line or 'Saída' in line:
            is_credit = False
        description = line
        description = re.sub(date_re, '', description)
        description = re.sub(r'\d{1,2}/\d{1,2}', '', description, count=1)
        description = re.sub(r'(Entrada|Saida|Saída)\s*\w*', '', description)
        description = re.sub(money_re, '', description)
        description = description.strip(' -|•')
        if context_year is None:
            context_year = date.today().year
        try:
            day, month = map(int, date_str.split('/'))
            parsed_date = date(context_year, month, day)
        except (ValueError, IndexError):
            continue
        amount = parse_money_value(amount_str)
        if not description:
            description = "Lançamento não identificado"
        transactions.append(Transaction(
            date=parsed_date, description=description, amount=amount,
            is_credit=is_credit, bank=bank, source_file=source_file,
            needs_review=(is_credit is None),
        ))
    return transactions

# ---------------------------------------------------------------------------
# Parser Banco Inter (preservado)
# ---------------------------------------------------------------------------
def parse_inter(text: str, bank: str = "inter", source_file: str = "") -> List[Transaction]:
    transactions: List[Transaction] = []
    lines = [ln.strip() for ln in (text or "").splitlines()]
    context_year: Optional[int] = None
    i, n = 0, len(lines)
    date_extenso_re = re.compile(r'(\d{1,2})\s+de\s+([A-Za-zçãáéíóú]+)\s+de\s+(\d{4})')
    balance_line_re = re.compile(r'Saldo do dia:\sR$')
    money_re = re.compile(r'(-?R$\s\d{1,3}(?:\.\d{3})*,\d{2})')
    meses_pt = {
        'janeiro': 1, 'fevereiro': 2, 'março': 3, 'marco': 3,
        'abril': 4, 'maio': 5, 'junho': 6, 'julho': 7,
        'agosto': 8, 'setembro': 9, 'outubro': 10,
        'novembro': 11, 'dezembro': 12
    }
    last_date: Optional[date] = None
    while i < n:
        line = lines[i]
        i += 1
        if not line:
            continue
        date_match = date_extenso_re.search(line)
        if date_match:
            day = int(date_match.group(1))
            month_name = date_match.group(2).lower()
            year = int(date_match.group(3))
            month = meses_pt.get(month_name)
            if month is None:
                continue
            context_year = year
            try:
                last_date = date(year, month, day)
            except ValueError:
                pass
            continue
        if balance_line_re.search(line):
            continue
        if line.upper().startswith(('VALOR', 'SALDO POR TRANSAÇÃO', 'CPF/CNPJ', 'PERÍODO')):
            continue
        money_matches = money_re.findall(line)
        if not money_matches:
            continue
        amount_str = money_matches[0]
        description = line.split(amount_str)[0].strip().strip(' -|•')
        is_credit = None
        if amount_str.startswith('-'):
            is_credit = False
            amount = -parse_money_value(amount_str)
        else:
            is_credit = True
            amount = parse_money_value(amount_str)
        if not description:
            description = "Lançamento não identificado"
        parsed_date = last_date
        if parsed_date is None:
            if context_year is None:
                context_year = date.today().year
            parsed_date = date(context_year, 1, 1)
        transactions.append(Transaction(
            date=parsed_date, description=description, amount=amount,
            is_credit=is_credit, bank=bank, source_file=source_file,
            needs_review=False,
        ))
    return transactions

# ---------------------------------------------------------------------------
# Parser Itaú (melhorado para OCR real) — CORREÇÕES OCR
# ---------------------------------------------------------------------------
# Layout observado nos debug logs (OCR):
# - "24/08/2026 PIX QRS Oig Gaming 23/08 -20,00"
# - Data DD/MM/YYYY no início
# - Tipo: PIX QRS/ORS/QORS, PIXTRANSF, RSCSS/RSCCS/RSHOP, SAQUE, FATURA, REND
# - Contraparte (nome) após o tipo
# - Valor com sinal explícito: -20,00 | +1.280,00 | 280,00 (sem sinal = crédito)
# - "SALDO DO DIA" linhas de saldo (ignorar)
# - Linhas de data soltas (continuação de transações multi-linha)
# CORREÇÕES RODADA 9:
# - Usa _is_balance_line() para filtrar saldos
# - Usa _extract_money_and_indicator() para capturar valor + sufixo C/D sujo
# - Usa _semantic_classify_credit_debit() para classificação semântica prioritária
def parse_itau(text: str, bank: str = "itau", source_file: str = "") -> List[Transaction]:
    transactions: List[Transaction] = []
    lines = [ln.strip() for ln in (text or "").splitlines()]
    context_year = None
    
    # Detecta ano no cabeçalho
    for line in lines[:20]:
        year_match = re.search(r'(\d{4})', line)
        if year_match:
            year = int(year_match.group(1))
            if 2020 <= year <= 2030:
                context_year = year
                break
    
    if context_year is None:
        context_year = date.today().year
    
    # Regex para data no início da linha
    DATE_RE = re.compile(r'^(\d{2}/\d{2}/\d{4})')
    # Tipos de transação Itaú para classificar crédito/débito (fallback)
    CRED_TYPES = ('PIXTRANSF', 'PIX TRANSF', 'REND PAGO', 'RENDIMENTO', 'DEPOSITO', 'CREDITO', 'SALARIO', 'APORTE')
    DEB_TYPES = ('PIX QRS', 'PIX ORS', 'PIX QORS', 'PIXQRS', 'PIXORS', 'RSCSS', 'RSCCS', 'RSHOP', 
                 'SAQUE', 'FATURA', 'PAGAMENTO', 'COMPRA', 'TARIFA', 'DEBITO', 'TRANSFERENCIA ENVIADA')
    
    i = 0
    n = len(lines)
    pending_desc_parts = []
    
    while i < n:
        line = lines[i]
        i += 1
        if not line:
            continue
        
        # PULA LINHAS DE SALDO (não são movimentação)
        if _is_balance_line(line):
            continue
        
        # Pula cabeçalhos conhecidos
        upper_line = line.upper()
        if upper_line.startswith(('DATA', 'HISTÓRICO', 'HISTORICO', 'VALOR', 'SALDO', 'PERÍODO', 'PERIODO', 'LANÇAMENTO', 'LANCAMENTO')):
            continue
        if 'SALDO DO DIA' in upper_line:
            continue
        if 'LIMITE DA CONTA' in upper_line or 'TOTAL CONTRATADO' in upper_line or 'EXTRATO CONTA' in upper_line:
            continue
        if 'ITÁU' in upper_line or 'ITAU' == upper_line or 'UNIBANCO' in upper_line:
            continue
        if 'AVISO' in upper_line or 'CONSULTA' in upper_line or 'RECLAMAÇÃO' in upper_line or 'OUVIDORIA' in upper_line:
            continue
        if 'WWW.ITAU.COM.BR' in upper_line or 'SAC' in upper_line or 'DEFICIENTE' in upper_line:
            continue
        
        # Procura data no início (nova transação)
        date_match = DATE_RE.match(line)
        if date_match:
            # Se tínhamos descrição pendente sem valor, descarta (linha de data solta)
            pending_desc_parts = []
            
            date_str = date_match.group(1)
            try:
                parsed_date = date_parser.parse(date_str, dayfirst=True).date()
            except ValueError:
                continue
            
            # Usa novo extrator de valor + indicador C/D (mesmo com ruído OCR)
            amount_str, suffix = _extract_money_and_indicator(line)
            if not amount_str:
                continue
            
            amount = parse_money_value(amount_str)
            
            # PRIORIDADE 1: Classificação semântica baseada no histórico (prioridade máxima)
            is_credit = _semantic_classify_credit_debit(line)
            
            # PRIORIDADE 2: Sufixo C/D explícito (mesmo colado: "9,00D")
            if is_credit is None and suffix:
                is_credit = suffix == 'C'
            
            # PRIORIDADE 3: Sinal explícito no valor (+/-)
            if is_credit is None:
                if amount_str.startswith('+'):
                    is_credit = True
                    amount = abs(amount)
                elif amount_str.startswith('-'):
                    is_credit = False
                    amount = -abs(amount)
            
            # PRIORIDADE 4: Tipo de transação (fallback)
            if is_credit is None:
                upper_line = line.upper()
                if any(t in upper_line for t in CRED_TYPES):
                    is_credit = True
                    amount = abs(amount)
                elif any(t in upper_line for t in DEB_TYPES):
                    is_credit = False
                    amount = -abs(amount)
                # Se ainda indeterminado, assume débito por segurança
                else:
                    is_credit = False
                    amount = -abs(amount)
            
            # Extrai descrição: tudo entre data e valor
            val_idx = line.rfind(amount_str.replace('+', '').replace('-', ''))
            if val_idx < 0:
                val_idx = line.find(amount_str)
            desc_text = line[len(date_str):val_idx].strip() if val_idx > len(date_str) else ""
            
            # Limpa descrição
            desc_text = re.sub(r'\s+', ' ', desc_text).strip(" -–|*")
            
            # Adiciona partes pendentes (ex: linhas de data solta anteriores)
            if pending_desc_parts:
                desc_text = " ".join(pending_desc_parts) + " " + desc_text
                pending_desc_parts = []
            
            if not desc_text:
                desc_text = "Lançamento não identificado"
            
            # Ajusta sinal conforme classificação
            if is_credit is True and amount < 0:
                amount = -amount
            elif is_credit is False and amount > 0:
                amount = -amount
            
            transactions.append(Transaction(
                date=parsed_date, description=desc_text, amount=amount,
                is_credit=is_credit, bank=bank, source_file=source_file,
                needs_review=(is_credit is None),
            ))
        else:
            # Linha sem data no início - pode ser continuação de descrição
            # Só acumula se parecer descrição válida (letras, não só números)
            if re.search(r'[A-Za-zÀ-ÿ]{3,}', line) and not DATE_RE.match(line):
                # Evita acumular lixo
                if len(line) > 2 and not line.isdigit() and not _is_balance_line(line):
                    pending_desc_parts.append(line)
                    # Limita acúmulo
                    if len(pending_desc_parts) > 3:
                        pending_desc_parts = pending_desc_parts[-3:]
    
    return transactions

# ---------------------------------------------------------------------------
# Parser Bradesco (preservado)
# ---------------------------------------------------------------------------
def parse_bradesco(text: str, bank: str = "bradesco", source_file: str = "") -> List[Transaction]:
    return _parse_generic_lines(text, bank, source_file, use_suffix=True)

# ===========================================================================
# ====================== PARSER SANTANDER (REESCRITO) =======================
# ===========================================================================
def extract_santander_holder(text: str) -> Optional[str]:
    """
    Extrai o nome do titular do extrato Santander.
    Prioriza o cabeçalho 'Nome <NOME>' que precede 'Agência'/'Conta'.
    """
    m = re.search(
        r'\bNome\s+([A-ZÀ-Ü][A-ZÀ-Ü\s.]{5,80}?)\s+(?:Ag[êe]ncia|Conta|Movimenta[çc][ãa]o)',
        text, re.IGNORECASE
    )
    if m:
        name = re.sub(r'\s+', ' ', m.group(1)).strip()
        name = re.sub(r'\s+\d{2,}.*$', '', name)
        return name
    
    m2 = re.search(r'Prezad[ao]\s+([A-ZÀ-Ü][a-zà-ü]+(?:\s+[A-ZÀ-Ü][a-zà-ü]+){1,4})', text)
    if m2:
        return m2.group(1).strip()
    return None

_SANTANDER_CC_START_RE = re.compile(
    r'Conta\s+Corrente[\s\S]{0,200}?Movimenta[çc][ãa]o',
    re.IGNORECASE
)

_SANTANDER_SECTION_END_MARKERS = (
    "Saldos por Período", "Saldos por Periodo",
    "Lançamentos Pendentes e Futuros", "Lancamentos Pendentes e Futuros",
    "Compras com Cartão de Débito", "Compras com Cartao de Debito",
    "Comprovantes de Pagamento",
    "Renda Fixa", "CDB / RDB", "CDB/RDB",
    "Índices Econômicos", "Indices Economicos", "Índices Econômicos / Financeiros",
    "Pacote de Serviços", "Pacote de Servicos",
    "Fale Conosco", "Ouvidoria",
)

def _extract_santander_block(text: str) -> str:
    """
    Extrai APENAS o texto do bloco Conta Corrente → Movimentação.
    Retorna "" se não encontrar — o chamador decide o que fazer.
    """
    m = _SANTANDER_CC_START_RE.search(text or "")
    if not m:
        return ""
    start = m.end()
    end = len(text)
    for marker in _SANTANDER_SECTION_END_MARKERS:
        idx = text.find(marker, start)
        if idx != -1 and idx < end:
            end = idx
    return text[start:end]

def _tokenize_santander_block(block: str) -> List[str]:
    """
    Recebe o bloco Conta Corrente → Movimentação (texto bruto, possivelmente
    com tabelas colapsadas em uma única linha) e devolve uma lista de linhas
    onde cada linha contém idealmente UMA transação.
    """
    if not block:
        return []
    
    # 1. Preservar <br/> como quebra de linha real
    s = re.sub(r"<br\s*/?>", "\n", block, flags=re.IGNORECASE)
    
    # Remover tags de tabela
    s = re.sub(r"</?table>", " ", s, flags=re.IGNORECASE)
    
    # 2. Remover cabeçalho colapsado
    s = re.sub(
        r"Data\s+Descri[çc][ãa]o\s+N[º°]?\s+Documento\s+Movimento\s*\(R\$\)\s+Saldo\s*\(R\$\)",
        "\n", s, flags=re.IGNORECASE
    )
    
    # 3. Inserir quebra entre valor e data seguinte (ex: -0,2625/11 -> -0,26\n25/11)
    s = re.sub(r"(,\d{2})(\d{2}/\d{2})", r"\1\n\2", s)
    
    # 4. Inserir quebra entre data e descrição em MAIÚSCULA (ex: 03/11PIX -> 03/11\nPIX)
    s = re.sub(r"(\d{2}/\d{2})(?=[A-ZÀ-Ü])", r"\n\1", s)
    
    # 5. Inserir quebra entre dígito e starter de transação (ex: 0,00PAGAMENTO -> 0,00\nPAGAMENTO)
    starters_re = r'(?:PIX RECEBIDO|PIX ENVIADO|PAGAMENTO DE BOLETO|PAGAMENTO CARTAO|DEBITO VISA|APLICACAO CDB|RESGATE CDB|SALDO EM|ADM CARTAO|DEPOSITO|TRANSFERENCIA)'
    s = re.sub(r"(\d)(?=" + starters_re + r")", r"\1\n", s, flags=re.IGNORECASE)
    
    # 5b. Inserir quebra entre valor e starter (mesmo com espaço) (ex: -55,00 APLICACAO -> -55,00\nAPLICACAO)
    s = re.sub(r"(,\d{2})\s*(" + starters_re + r")", r"\1\n\2", s, flags=re.IGNORECASE)
    
    # 5c. Inserir quebra entre hífen e starter (ex: -12,00-PIX ENVIADO -> -12,00\n-PIX ENVIADO)
    s = re.sub(r"(,\d{2})-(?=" + starters_re + r")", r"\1\n-", s, flags=re.IGNORECASE)
    
    # 6. Inserir quebra entre letra e starter de transação (ex: SILVEIPAGAMENTO -> SILVEI\nPAGAMENTO)
    s = re.sub(r"([A-Za-zÀ-ÿ])(?=" + starters_re + r")", r"\1\n", s, flags=re.IGNORECASE)
    
    # 7. Inserir espaço entre documento (5-8 dígitos) e valor (ex: 192012169,08 -> 192012 169,08)
    s = re.sub(r"(\d{5,8})(\d{1,3}(?:\.\d{3})*,\d{2})", r"\1 \2", s)
    
    # 8. Inserir espaço entre valor e valor (movimento e saldo) (ex: 169,08-0,00 -> 169,08 -0,00)
    s = re.sub(r"(,\d{2})(-?\d{1,3}(?:\.\d{3})*,\d{2})", r"\1 \2", s)
    
    # 9. Inserir espaço entre letra e valor positivo (ex: SILVEIRA169,08 -> SILVEIRA 169,08)
    s = re.sub(r"([A-Za-zÀ-ÿ])(\d{1,3}(?:\.\d{3})*,\d{2})", r"\1 \2", s)
    
    # 10. Inserir espaço entre letra e valor negativo (ex: costa-200,00 -> costa -200,00)
    s = re.sub(r"([A-Za-zÀ-ÿ])(-\d{1,3}(?:\.\d{3})*,\d{2})", r"\1 \2", s)
    
    # Split e limpeza
    return [ln.strip() for ln in s.split('\n') if ln.strip()]

_SANTANDER_IGNORE_DESC_NORM = tuple(_normalize_text(k) for k in (
    "saldo em", "saldo anterior", "saldo atual", "valor principal",
    "valor bruto", "valor ir/iof", "valor liquido", "rendimento bruto",
    "% indexador", "data de vencimento", "data da aplicacao",
))

def _santander_desc_from_line(line: str, date_str: str, money_list: List[str]) -> str:
    """Extrai descrição removendo data, valores e ruído."""
    desc = line
    if date_str:
        desc = desc.replace(date_str, " ", 1)
    for m in money_list:
        desc = desc.replace(m, " ", 1)
    
    # Remove números de documento longos que sobraram
    desc = re.sub(r'\b\d{5,}\b', '', desc)
    
    # Remove padrões "12/09 19:20 CARTAO VISA" (data/hora decorativa)
    desc = re.sub(r'\b\d{2}/\d{2}\s+\d{2}:\d{2}\s+CARTAO VISA\b', '', desc, flags=re.IGNORECASE)
    
    # Remove "CARTAO VISA" solto no final
    desc = re.sub(r'\bCARTAO VISA\b', '', desc, flags=re.IGNORECASE)
    
    # Limpeza final de resíduos
    desc = re.sub(r'\s+', ' ', desc).strip(" -–|*·•=:")
    return desc

def _santander_infer_credit(line: str, money_first: str) -> Optional[bool]:
    """Determina crédito/débito olhando o sinal explícito e o texto."""
    # Sinal explícito à esquerda
    idx = line.find(money_first)
    if idx > 0 and line[idx - 1] == '-':
        return False
    if idx > 0 and line[idx - 1] == '+':
        return True
    
    # Sinal explícito à direita (Santander ocasionalmente termina com "-")
    if money_first.endswith('-'):
        return False
    
    # Heurística semântica
    low = _normalize_text(line)
    credit_hints = ("credito", "recebido", "recebida", "entrada", "deposito", "salario", "estorno")
    debit_hints = ("debito", "enviada", "enviado", "saida", "pagamento", "resgate", "compra")
    
    if any(w in low for w in credit_hints):
        return True
    if any(w in low for w in debit_hints):
        return False
    
    return None

def _parse_santander(text: str, bank: str = "santander", source_file: str = "") -> List[Transaction]:
    """
    Parser robusto para extratos Santander.
    Fluxo:
       1. Extrai o bloco "Conta Corrente → Movimentação" por markers.
       2. Tokeniza o bloco (desfaz colapso do OCR).
       3. Para cada linha: extrai data, valor(es), descrição, sinal.
       4. Data é herdada quando ausente (transações do mesmo dia).
    """
    transactions: List[Transaction] = []
    
    # Ano de contexto (preferência: "Resumo - <mes>/<ano>")
    context_year: Optional[int] = None
    head = (text or "")[:4000]
    ym = re.search(r'resumo\s*-?\s*\w+\s*/\s*(\d{4})', head, re.IGNORECASE)
    if ym:
        y = int(ym.group(1))
        if 2020 <= y <= 2030:
            context_year = y
            
    if context_year is None:
        for m in re.finditer(r'\d{2}/\d{2}/(\d{4})', head):
            y = int(m.group(1))
            if 2020 <= y <= 2030:
                context_year = y
                break
                
    if context_year is None:
        context_year = 2025

    # 1. Extrai o bloco
    block = _extract_santander_block(text or "")
    if not block:
        logger.info("Santander: bloco 'Conta Corrente → Movimentação' não encontrado em %s", source_file or "PDF")
        return transactions

    # 2. Tokeniza
    lines = _tokenize_santander_block(block)
    current_date: Optional[date] = None
    
    for line in lines:
        if not line:
            continue
        
        # PULA LINHAS DE SALDO (não são movimentação)
        if _is_balance_line(line):
            continue
        
        low_norm = _normalize_text(line)
        
        # Ignora linhas que são claramente cabeçalho/rodapé de tabela
        if low_norm.startswith(("data descricao", "data lancamento", "n documento")):
            continue
            
        # "SALDO EM <data> <valor>" -> é o saldo inicial ou final, NÃO transação
        if re.match(r'saldo em\s+\d{2}/\d{2}', low_norm):
            continue
            
        # Ignora descrições que claramente são de outras tabelas
        if any(kw in low_norm for kw in _SANTANDER_IGNORE_DESC_NORM):
            continue
            
        # 3. Extrai data (com memória)
        date_str = ""
        parsed_date: Optional[date] = None
        m_full = re.search(r'(\d{2}/\d{2}/\d{4})', line)
        if m_full:
            date_str = m_full.group(1)
            try:
                parsed_date = date_parser.parse(date_str, dayfirst=True).date()
            except ValueError:
                parsed_date = None
        else:
            m_short = re.match(r'^(\d{2}/\d{2})\b', line)
            if m_short:
                date_str = m_short.group(1)
                try:
                    parsed_date = date_parser.parse(f"{date_str}/{context_year}", dayfirst=True).date()
                except ValueError:
                    parsed_date = None
                    
        if parsed_date is not None and parsed_date.year < 2030:
            current_date = parsed_date
        elif current_date is not None:
            parsed_date = current_date
        else:
            # sem data nenhuma ainda, não dá para registrar
            continue
            
        # 4. Extrai valores monetários da linha
        money_list = re.findall(r'(-?\d{1,3}(?:\.\d{3})*,\d{2}-?)', line)
        if not money_list:
            continue
            
        # O primeiro valor é o movimento (o segundo, quando existe, é saldo)
        movement_str = money_list[0]
        
        # Normaliza string (remove '-' final, move para esquerda)
        raw_movement = movement_str
        if raw_movement.endswith('-') and not raw_movement.startswith('-'):
            raw_movement = '-' + raw_movement[:-1]
            
        amount = parse_money_value(raw_movement)
        
        # 5. Determina crédito/débito
        is_credit = _santander_infer_credit(line, movement_str)
        if is_credit is True:
            amount = abs(amount)
        elif is_credit is False:
            amount = -abs(amount)
            
        # 6. Descrição
        description = _santander_desc_from_line(line, date_str, money_list)
        if not description or len(description) < 3:
            description = "Lançamento não identificado"
            
        transactions.append(Transaction(
            date=parsed_date,
            description=description,
            amount=amount,
            is_credit=is_credit,
            bank=bank,
            source_file=source_file,
            needs_review=(is_credit is None),
        ))
        
    logger.info("Santander: %d transações extraídas de %s", len(transactions), source_file or "PDF")
    return transactions

def parse_santander(text: str, bank: str = "santander", source_file: str = "") -> List[Transaction]:
    """Wrapper público — mantém compatibilidade."""
    return _parse_santander(text, bank, source_file)

# ---------------------------------------------------------------------------
# Parser Caixa Econômica Federal (melhorado para OCR real)
# ---------------------------------------------------------------------------
# Layouts observados nos debug logs (OCR):
# - Linhas com data: "20/08/2026 - 00:00:00" ou "20/08/2026"
# - Tipos de transação inline: "CRED PIX CHAVE", "DEB PIX QR COD DIN", "DEB PIX CHAVE"
# - Favorecido (contraparte) em linha separada ou mesma linha
# - Valores com sufixo C/D: "10,00 D", "20,00C", "1200 D", "0,72C", "1.621,00 C"
# - Saldo: "SALDO DIA", "SALDO ANTERIOR" com valores
# - CPF/CNPJ mascarados em linhas separadas
def parse_caixa(text: str, bank: str = "caixa", source_file: str = "") -> List[Transaction]:
    """
    Parser para extratos Caixa.
    Suporta dois formatos:
    1. Formato legado (pré-processado por _preprocess_caixa_ocr): linhas únicas com todas as colunas
    2. Formato estruturado (do extrator PDF posicional): linhas separadas para CPF/CNPJ e Saldo
    """
    # PRÉ-PROCESSAMENTO: Reconstrói linhas de OCR com tabelas colapsadas (apenas para formato legado)
    text = _preprocess_caixa_ocr(text)
    
    # DETECTA FORMATO ESTRUTURADO NOVO (linhas "CPF/CNPJ:" e "Saldo:" separadas)
    lines = [ln.strip() for ln in (text or "").splitlines()]
    is_structured_format = any("CPF/CNPJ:" in line for line in lines) or any("Saldo:" in line for line in lines)
    
    transactions: List[Transaction] = []
    lines = [ln.strip() for ln in (text or "").splitlines()]
    context_year = None
    
    # Detecta ano no cabeçalho (primeiras 20 linhas)
    for line in lines[:20]:
        year_match = re.search(r'(\d{4})', line)
        if year_match:
            year = int(year_match.group(1))
            if 2020 <= year <= 2030:
                context_year = year
                break
    
    if context_year is None:
        context_year = date.today().year
    
    i = 0
    n = len(lines)
    pending_favorecido = None
    pending_cpf_cnpj = None
    
    # Regex para valores Caixa (com/sem separador de milhar, com/sem decimais, sufixo C/D opcional)
    # Captura: 10,00 | 1.234,56 | 700.00 | 1.234.567,89 | 8000C | 100,00C  + opcional espaço + C/D
    # Suporta vírgula OU ponto como separador decimal (OCR pode extrair com ponto)
    # NÃO captura inteiros soltos sem sufixo C/D (evita pegar dia/mês da data como "20" de "20/08/2026")
    CAIXA_MONEY_RE = re.compile(r'(\d{1,3}(?:\.\d{3})+[.,]\d{2}|\d+[.,]\d{2}|\d+[CD])\s*([CD])?', re.IGNORECASE)
    # Regex para data no início da linha
    DATE_RE = re.compile(r'^(\d{2}/\d{2}/\d{4})')
    # Tipos de transação Caixa (para inferir crédito/débito)
    CRED_TYPES = ('CRED PIX', 'CREDITO JUROS', 'CORRECAO MONETARIA', 'CRCONVSAQ', 'SALARIO', 'DEPOSITO')
    DEB_TYPES = ('DEB PIX', 'DEBITO PAGAMENTO', 'SAQUE', 'COMPRA CARTAO', 'TARIFA', 'PAGAMENTO')
    
    while i < n:
        line = lines[i]
        i += 1
        if not line:
            continue
        
        low = line.lower()
        
        # PULA LINHAS DE SALDO (não são movimentação)
        if _is_balance_line(line):
            continue
        
        # Pula cabeçalhos e rodapés conhecidos
        if line.upper().startswith(('DATA', 'LANÇAMENTO', 'VALOR', 'SALDO', 'PERÍODO', 'HISTÓRICO', 'COMPLEMENTO', 'FAVORECIDO', 'CPF/CNPJ', 'NR.', 'DOC', 'MÊS', 'CLIENTE', 'CONTA', 'AGÊNCIA', 'HPESSOAL')):
            continue
        if 'saldo' in low and ('inicial' in low or 'final' in low or 'anterior' in low or 'dia' in low):
            continue
        if 'extrato' in low and ('período' in low or 'cliente' in low):
            continue
        if 'caixa' == low or 'caixa econômica' in low or 'cef' == low:
            continue
        if low.startswith(('pagina', 'página', 'alô caixa', 'sac caixa', 'ouvidoria', 'pessoas com deficiência')):
            continue
        
        # Pula cabeçalhos de período Caixa (ex: "Fevereiro até 28/02/2026", "Agosto | até 21/08/2026")
        if re.match(r'^\s*\w+\s+(at[ée]\s*|\|\s*at[ée]\s*)\d{1,2}/\d{1,2}/\d{2,4}', line, re.IGNORECASE):
            continue
        
        # Pula linhas "Saldo:" e "CPF/CNPJ:" no formato estruturado (são processadas junto com a transação)
        if is_structured_format and (line.startswith("Saldo:") or line.startswith("CPF/CNPJ:")):
            continue
        
        # Captura favorecido (contraparte) - aparece em linha separada após a transação
        if pending_favorecido is None and not DATE_RE.match(line) and not CAIXA_MONEY_RE.search(line):
            # Linha que parece nome de favorecido (letras, sem data/valor no início)
            if re.search(r'[A-Za-zÀ-ÿ]{3,}', line) and not line.isdigit():
                # Evita capturar lixo OCR
                if len(line) > 3 and not re.match(r'^[\d\s\.,\-\+CD]+$', line):
                    pending_favorecido = line
            continue
        
        # Captura CPF/CNPJ mascarado (formato legado: linha só com **xxx.xxx/0**)
        if pending_cpf_cnpj is None and re.search(r'\*\d{3}[\./]\d{3}[\./]', line):
            pending_cpf_cnpj = line
            continue
        
        # Procura data no início da linha (início de transação)
        date_match = DATE_RE.match(line)
        if not date_match:
            # Se temos favorecido pendente mas não achamos data, descarta
            if pending_favorecido:
                pending_favorecido = None
                pending_cpf_cnpj = None
            continue
        
        date_str = date_match.group(1)
        
        # CORREÇÃO CRÍTICA: Usa validate_and_fix_date para saneamento conservador de OCR
        # (ex: O->0, I/l->1) e fallback de contexto. Se ainda inválido, preserva com sentinela.
        parsed_date, date_warning = validate_and_fix_date(date_str, is_short=False, context_year=context_year)
        date_pending_review = False
        if parsed_date is None:
            parsed_date = date(1900, 1, 1)  # Sentinela para "data pendente de revisão"
            date_pending_review = True
            logger.warning(f"Data inválida/corrompida '{date_str}' - transação preservada com data pendente de revisão")
        elif date_warning:
            logger.warning(f"Data corrigida na linha: {date_warning}")
        
        # Procura valor na mesma linha ou nas próximas 3 linhas
        amount_str = None
        amount_suffix = None
        money_line_idx = -1
        search_lines = [line] + lines[i:min(i+3, n)]
        
        for offset, search_line in enumerate(search_lines):
            money_match = CAIXA_MONEY_RE.search(search_line)
            if money_match:
                amount_str = money_match.group(1)
                amount_suffix = money_match.group(2)
                money_line_idx = i + offset - 1  # -1 porque já incrementamos i
                if offset > 0:
                    # Consome as linhas usadas
                    for _ in range(offset):
                        if i < n:
                            lines[i] = ""  # Marca como consumida
                            i += 1
                break
        
        if not amount_str:
            pending_favorecido = None
            pending_cpf_cnpj = None
            continue
        
        # Normaliza valor monetário
        amount = parse_money_value(amount_str)
        
        # Extrai sufixo C/D do valor se não veio no grupo 2 (ex: "8000C" -> suffix="C")
        if not amount_suffix and amount_str:
            if amount_str.upper().endswith('C'):
                amount_suffix = 'C'
            elif amount_str.upper().endswith('D'):
                amount_suffix = 'D'
        
        # Determina crédito/débito
        is_credit = None
        if amount_suffix:
            is_credit = amount_suffix.upper() == 'C'
        else:
            # Infere pelo tipo de transação na linha
            search_text = " ".join(search_lines).upper()
            if any(t in search_text for t in CRED_TYPES):
                is_credit = True
            elif any(t in search_text for t in DEB_TYPES):
                is_credit = False
            # Se ainda indeterminado, usa heurística do valor (positivo/negativo no original)
            # Mas OCR do Caixa não costuma por sinal no valor, só sufixo C/D
        
        # Constrói descrição
        desc_parts = []
        
        # Tipo de transação (ex: "CRED PIX CHAVE")
        type_match = re.search(r'\b(CRED|DEB)\s+(PIX\s+\w+(?:\s+\w+)?|PAGAMENTO\s+\w+|SAQUE|COMPRA\s+CARTAO|TARIFA|DEPOSITO|CREDITO\s+JUROS|CORRECAO\s+MONETARIA|CRCONVSAQ)', line, re.IGNORECASE)
        if type_match:
            desc_parts.append(type_match.group(0))
        
        # Adiciona favorecido se disponível
        if pending_favorecido:
            desc_parts.append(pending_favorecido)
            pending_favorecido = None
        
        # Adiciona CPF/CNPJ se disponível
        if pending_cpf_cnpj:
            desc_parts.append(f"CPF/CNPJ: {pending_cpf_cnpj}")
            pending_cpf_cnpj = None
        
        # Remove a data e o valor da linha original para pegar resto da descrição
        remaining = line[len(date_str):]
        if money_line_idx == i - 1:  # valor na mesma linha
            val_idx = remaining.find(amount_str)
            if val_idx >= 0:
                remaining = remaining[:val_idx]
        
        remaining = remaining.strip(" -–|*")
        if remaining and remaining not in desc_parts:
            desc_parts.append(remaining)
        
        description = " | ".join([p for p in desc_parts if p]) if desc_parts else "Lançamento não identificado"
        
        # Adiciona marcador de data pendente na descrição se aplicável
        if date_pending_review:
            description = f"[DATA PENDENTE DE REVISÃO] {description}"
        
        # Ajusta sinal do amount conforme is_credit
        if is_credit is True and amount < 0:
            amount = -amount
        elif is_credit is False and amount > 0:
            amount = -amount
        
        transactions.append(Transaction(
            date=parsed_date, description=description, amount=amount,
            is_credit=is_credit, bank=bank, source_file=source_file,
            needs_review=(is_credit is None or date_pending_review),
            date_pending_review=date_pending_review,
        ))
    
    return transactions

# ---------------------------------------------------------------------------
# Parser PicPay (preservado)
# ---------------------------------------------------------------------------
def parse_picpay(text: str, bank: str = "picpay", source_file: str = "") -> List[Transaction]:
    transactions: List[Transaction] = []
    lines = [ln.strip() for ln in (text or "").splitlines()]
    context_year = None
    for line in lines[:20]:
        year_match = re.search(r'(\d{4})', line)
        if year_match:
            year = int(year_match.group(1))
            if 2020 <= year <= 2030:
                context_year = year
                break
    credit_keywords = ('recebido', 'recebida', 'entrada', 'deposito', 'recarga')
    debit_keywords = ('enviado', 'enviada', 'saida', 'pagamento', 'compra', 'transferencia enviada')
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if not line:
            continue
        if line.upper().startswith(('DATA', 'DESCRIÇÃO', 'VALOR', 'PERÍODO')):
            continue
        if 'picpay' in line.lower() and 'serviços' in line.lower():
            continue
        date_match = re.match(r'(\d{2}/\d{2}/\d{4})', line)
        if not date_match:
            continue
        date_str = date_match.group(1)
        try:
            parsed_date = date_parser.parse(date_str, dayfirst=True).date()
        except ValueError:
            continue
        money_matches = re.findall(r'([-+]?\d{1,3}(?:\.\d{3})*,\d{2})', line)
        if not money_matches:
            continue
        amount_str = money_matches[0]
        amount = parse_money_value(amount_str)
        is_credit = None
        if amount_str.startswith('+'): is_credit = True
        elif amount_str.startswith('-'): is_credit = False
        else:
            low = line.lower()
            if any(kw in low for kw in credit_keywords): is_credit = True
            elif any(kw in low for kw in debit_keywords): is_credit = False
        idx = line.find(amount_str)
        description = line[len(date_str):idx].strip() if idx > 0 else "Lançamento não identificado"
        if not description:
            description = "Lançamento não identificado"
        if is_credit is True and amount < 0:
            amount = -amount
        transactions.append(Transaction(
            date=parsed_date, description=description, amount=amount,
            is_credit=is_credit, bank=bank, source_file=source_file,
            needs_review=(is_credit is None),
        ))
    return transactions

# ---------------------------------------------------------------------------
# Parser Banco do Brasil (preservado)
# ---------------------------------------------------------------------------
def parse_bb(text: str, bank: str = "bb", source_file: str = "") -> List[Transaction]:
    return _parse_generic_lines(text, bank, source_file, use_suffix=True)

# ---------------------------------------------------------------------------
# Dispatcher + compatibilidade
# ---------------------------------------------------------------------------
_PARSERS = {
    "nubank": parse_nubank,
    "c6": parse_c6,
    "inter": parse_inter,
    "itau": parse_itau,
    "bradesco": parse_bradesco,
    "santander": parse_santander,
    "caixa": parse_caixa,
    "bb": parse_bb,
    "picpay": parse_picpay,
}

def parse_statement(text: str, bank: str = "generic", source_file: str = "") -> List[Transaction]:
    """Escolhe o parser do banco; se ele não produzir nada, usa o genérico."""
    parser_fn = _PARSERS.get(bank, parse_generic)
    txs = parser_fn(text, bank=bank, source_file=source_file)
    if not txs and parser_fn is not parse_generic:
        logger.info("Parser '%s' vazio para %s — aplicando fallback genérico.", bank, source_file or "PDF")
        txs = parse_generic(text, bank=bank, source_file=source_file)
    return txs

def parse_statement_with_holder(
    text: str, bank: str = "generic", source_file: str = ""
) -> Tuple[List[Transaction], Optional[str]]:
    """
    Retorna (transactions, holder_name).
    holder_name pode ser None se não for encontrado.
    Mantém compatibilidade com parse_statement.
    """
    txs = parse_statement(text, bank=bank, source_file=source_file)
    holder = None
    if bank == "santander":
        holder = extract_santander_holder(text)
    return txs, holder

def parse_pdf_pages(pages_text: List[str]) -> List[Transaction]:
    """Compatibilidade retroativa: parse genérico de todas as páginas."""
    all_txs: List[Transaction] = []
    for page_text in pages_text or []:
        if page_text and page_text.strip():
            all_txs.extend(parse_generic(page_text))
    all_txs.sort(key=lambda t: t.date)
    return all_txs

# ---------------------------------------------------------------------------
# Deduplicação de transações
# ---------------------------------------------------------------------------
def _transaction_hash(tx: Transaction) -> str:
    norm_desc = _normalize_text(tx.description)
    norm_desc = re.sub(r'\s+', ' ', norm_desc).strip()
    amount_str = str(tx.amount.quantize(Decimal('0.01')))
    date_str = tx.date.isoformat()
    hash_input = f"{date_str}|{amount_str}|{norm_desc}"
    return hashlib.sha256(hash_input.encode('utf-8')).hexdigest()

def deduplicate_transactions(transactions: List[Transaction]) -> Tuple[List[Transaction], int]:
    seen_hashes: Set[str] = set()
    unique_transactions: List[Transaction] = []
    duplicates_count = 0
    for tx in transactions:
        tx_hash = _transaction_hash(tx)
        if tx_hash not in seen_hashes:
            seen_hashes.add(tx_hash)
            unique_transactions.append(tx)
        else:
            duplicates_count += 1
            logger.debug("Transação duplicada removida: %s | %s | %s (%s)",
                         tx.date, tx.description, tx.amount, tx.source_file or "PDF")
    if duplicates_count > 0:
        logger.info("Deduplicação: %d transação(ões) duplicada(s) removida(s) de %d total.",
                    duplicates_count, len(transactions))
    unique_transactions.sort(key=lambda t: t.date)
    return unique_transactions, duplicates_count