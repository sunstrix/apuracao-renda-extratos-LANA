import sys
sys.path.insert(0, '.')
from src.transaction_parser import parse_caixa, _preprocess_caixa_ocr
import re

text = """20/08/2026 CRED PIX CHAVE Favorecido 100,00 C
20/08/2026 DEB PIX QR COD DIN Favorecido 50,00 D
20/08/2026 DEB PIX CHAVE Favorecido 20,00 D"""

print("=== Original text ===")
print(repr(text))

# Test preprocessing
processed = _preprocess_caixa_ocr(text)
print("\n=== After preprocessing ===")
print(repr(processed))

# Test line splitting
lines = [ln.strip() for ln in (text or "").splitlines()]
print("\n=== Lines ===")
for i, line in enumerate(lines):
    print(f"  {i}: {repr(line)}")
    date_match = re.compile(r'^(\d{2}/\d{2}/\d{4})').match(line)
    print(f"    DATE_RE.match: {date_match}")
    if date_match:
        money_match = re.compile(
            r'(?<![\d*./])(\d{1,3}(?:\.\d{3})+[.,]\d{2}|\d+[.,]\d{2}|\d+[CD])(?![\d/])\s*([CD])?'
        ).search(line)
        print(f"    CAIXA_MONEY_RE.match: {money_match}")