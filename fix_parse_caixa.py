import re

# Read the current file
with open('src/transaction_parser.py', 'r', encoding='utf-8') as f:
    content = f.read()

# The new function content (as a raw string to avoid escape issues)
new_function = r'''def parse_caixa(text: str, bank: str = "caixa", source_file: str = "") -> List[Transaction]:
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
    
    idx = 0
    n = len(lines)
    pending_favorecido = None
    pending_cpf_cnpj = None
    
    # Regex para valores Caixa (com/sem separador de milhar, com/sem decimais, sufixo C/D opcional)
    # Captura: 10,00 | 1.234,56 | 700.00 | 1.234.567,89 | 8000C | 100,00C  + opcional espaço + C/D
    # Suporta vírgula OU ponto como separador decimal (OCR pode extrair com ponto)
    # NÃO captura inteiros soltos sem sufixo C/D (evita pegar dia/mês da data como "20" de "20/08/2026")
    # IMPORTANTE: lookahead/lookbehind estrito para NÃO capturar dentro de CPF/CNPJ (**117.661/0*** -> não pegar 117.66)
    CAIXA_MONEY_RE = re.compile(
        r'(?<![\d*./])'           # Não precedido por dígito, *, . ou /
        r'(\d{1,3}(?:\.\d{3})+[.,]\d{2}|\d+[.,]\d{2}|\d+[CD])'  # valor monetário
        r'(?![\d/])'              # Não seguido por dígito ou / (evita pegar dentro de CPF/CNPJ)
        r'\s*([CD])?', re.IGNORECASE
    )
    # Regex para data no início da linha
    DATE_RE = re.compile(r'^(\d{2}/\d{2}/\d{4})')
    # Tipos de transação Caixa (para inferir crédito/débito)
    CRED_TYPES = ('CRED PIX', 'CREDITO JUROS', 'CORRECAO MONETARIA', 'CRCONVSAQ', 'SALARIO', 'DEPOSITO')
    DEB_TYPES = ('DEB PIX', 'DEBITO PAGAMENTO', 'SAQUE', 'COMPRA CARTAO', 'TARIFA', 'PAGAMENTO')
    
    idx = 0
    while idx < n:
        line = lines[idx]
        idx += 1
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
        
        # Procura data no início da linha (início de transação)
        date_match = DATE_RE.match(line)
        if not date_match:
            # Captura favorecido (contraparte) - aparece em linha separada após a transação
            if pending_favorecido is None and not CAIXA_MONEY_RE.search(line):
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
        
        # Mascara CPF/CNPJ ANTES de buscar valor (evita capturar **117.661/0*** como 117.66)
        search_lines = [line] + lines[idx:min(idx+3, n)]
        masked_search_lines = [mask_cpf_cnpj(sl) for sl in search_lines]
        
        # Procura valor na mesma linha ou nas próximas 3 linhas (usando linhas mascaradas)
        amount_str = None
        amount_suffix = None
        money_line_offset = -1
        
        for offset, search_line in enumerate(masked_search_lines):
            money_match = CAIXA_MONEY_RE.search(search_line)
            if money_match:
                amount_str = money_match.group(1)
                amount_suffix = money_match.group(2)
                money_line_offset = offset
                break
        
        if not amount_str:
            pending_favorecido = None
            pending_cpf_cnpj = None
            continue
        
        # Normaliza valor monetário
        amount = parse_money_value(amount_str)
        
        # Extrai sufixo C/D do valor se não veio no grupo 2 (ex: "8000C" -> suffix="C")
        # Normaliza cirílico С -> C antes de verificar
        if not amount_suffix and amount_str:
            normalized_str = amount_str.replace('С', 'C').replace('с', 'c')
            if normalized_str.upper().endswith('C'):
                amount_suffix = 'C'
            elif normalized_str.upper().endswith('D'):
                amount_suffix = 'D'
        
        # Determina crédito/débito
        is_credit = None
        if amount_suffix:
            # Normaliza cirílico antes de comparar
            norm_suffix = amount_suffix.replace('С', 'C').replace('с', 'c').upper()
            is_credit = norm_suffix == 'C'
        else:
            # Infere pelo tipo de transação na linha (semântica: ENVIADO/RECEBIDO, CRED/DEB, etc.)
            search_text = " ".join(search_lines).upper()
            # Primeiro: palavras-chave semânticas explícitas (ENVIADO/RECEBIDO, CRED/DEB)
            if any(kw in search_text for kw in ('RECEBIDO', 'CREDITO', 'CRED')):
                is_credit = True
            elif any(kw in search_text for kw in ('ENVIADO', 'DEBITO', 'DEB')):
                is_credit = False
            # Segundo: tipos de transação Caixa (CRED PIX, DEB PIX, etc.)
            elif any(t in search_text for t in CRED_TYPES):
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
        
        # Adiciona favorecido se disponível (após processar a transação)
        if pending_favorecido:
            desc_parts.append(pending_favorecido)
            pending_favorecido = None
        
        # Adiciona CPF/CNPJ se disponível
        if pending_cpf_cnpj:
            desc_parts.append(f"CPF/CNPJ: {pending_cpf_cnpj}")
            pending_cpf_cnpj = None
        
        # Remove a data da linha original para pegar resto da descrição
        remaining = line[len(date_match.group(1)):]
        # Remove valor monetário se estiver na mesma linha
        if amount_str:
            val_idx = remaining.find(amount_str)
            if val_idx >= 0:
                remaining = remaining[:val_idx]
        
        remaining = remaining.strip(" -–|*")
        if remaining and remaining not in desc_parts:
            desc_parts.append(remaining)
        
        description = " | ".join([p for p in desc_parts if p]) if desc_parts else "Lançamento não identificado"
        
        # Adiciona marcador de data pendente na descrição se aplicável
        date_pending_review = False
        parsed_date, date_warning = validate_and_fix_date(date_match.group(1), is_short=False, context_year=context_year)
        if parsed_date is None:
            parsed_date = date(1900, 1, 1)
            date_pending_review = True
            logger.warning(f"Data inválida/corrompida - transação preservada com data pendente de revisão")
        elif date_warning:
            logger.warning(f"Data corrigida na linha: {date_warning}")
        
        # Adiciona marcador de data pendente na descrição se aplicável
        if date_pending_review:
            description = f"[DATA PENDENTE DE REVISÃO] {description}"
        
        # Ajusta sinal do amount conforme is_credit
        amount = parse_money_value(amount_str)
        if is_credit is True and amount < 0:
            amount = -amount
        elif is_credit is False and amount > 0:
            amount = -amount
        
        transactions.append(Transaction(
            date=parsed_date, description=description, amount=amount,
            is_credit=is_credit, bank=bank, source_file=source_file,
            needs_review=(is_credit is None),
            date_pending_review=date_pending_review,
        ))
    
    return transactions'''

# Replace the parse_caixa function
pattern = r'def parse_caixa\(text: str, bank: str = "caixa", source_file: str = ""\) -> List\[Transaction\]:.*?return transactions'
new_content = re.sub(pattern, new_function, content, flags=re.DOTALL)

# Write the modified content back
with open('src/transaction_parser.py', 'w', encoding='utf-8') as f:
    f.write(new_content)

print("File updated successfully")