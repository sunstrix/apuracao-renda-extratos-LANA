import sys
sys.path.insert(0, '.')
from src.transaction_parser import parse_caixa

text = """20/08/2026 CRED PIX CHAVE Favorecido 100,00 C
20/08/2026 DEB PIX QR COD DIN Favorecido 50,00 D
20/08/2026 DEB PIX CHAVE Favorecido 20,00 D"""

txs = parse_caixa(text, bank="caixa", source_file="caixa.pdf")
print(f"Number of transactions: {len(txs)}")
for i, tx in enumerate(txs):
    print(f"  {i}: {tx.date} | {tx.description} | {tx.amount} | {tx.is_credit}")