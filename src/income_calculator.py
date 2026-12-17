"""
Consolidação das métricas de apuração de renda.

Responsabilidades:
- Classificar cada lançamento via rules_engine.evaluate_transaction();
- Aplicar a camada de revisão manual do operador CCA:
    * manual_exclusions: {índice original: motivo} — exclusão com prioridade máxima;
    * manual_inclusions: {índices originais} — confirmação de lançamentos
      "needs_review" como renda pelo operador;
    * needs_review SEM decisão → excluído por padrão de segurança com motivo
      "Sinal de crédito/débito indeterminado — revisão manual pendente"
      (default "manter segurança" validado com o titular do projeto);
- Agregar totais mensais, Total Geral, Média Mensal Geral e Média de Meses Completos;
- FIX C (rodada 2): produzir a chave "revisao_manual" no retorno, com os
  índices de lançamentos incluídos/excluídos/pendentes da revisão manual.

=============================================================================
⚠️  SALVAGUARDA CRÍTICA DE ARQUITETURA (BUG 4 — NÃO REMOVER)
=============================================================================
A deduplicação de transações é feita EXCLUSIVAMENTE no app.py, ANTES da
revisão manual. Esta função NUNCA deve chamar deduplicate_transactions()
internamente, pois:

1. Os índices da tabela de revisão (ID) correspondem à lista `raw`
   pós-deduplicação do app.py;
2. manual_exclusions e manual_inclusions usam esses mesmos índices;
3. Se deduplicarmos aqui novamente, os índices mudam e as decisões do
   operador recaem sobre transações ERRADAS (silenciosamente).

Contrato desta função: recebe a lista JÁ DEDUPLICADA e JÁ ORDENADA.
Qualquer mudança nesse contrato exige revisão do app.py em conjunto.
=============================================================================

CORREÇÃO DE LÓGICA (Rodada Atual):
- "Média Meses Completos" = Total Geral / meses com >20 dias cobertos.
- "Dias Cobertos" por mês calculado explicitamente no resumo_mensal.

RODADA DECIMAL:
- Migração completa para decimal.Decimal em todos os cálculos financeiros.
- Todos os valores de retorno são Decimal com precisão de 2 casas.

RODADA DEDUPLICAÇÃO (CORREÇÃO DE ARQUITETURA):
- Removida chamada interna a deduplicate_transactions() que causava
  dessincronização de índices com manual_exclusions/manual_inclusions.
- A deduplicação permanece exclusivamente no app.py (ponto único de verdade).
"""
import logging
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any, Dict, List, Optional, Set, Tuple

from src.transaction_parser import Transaction
from src.rules_engine import evaluate_transaction

logger = logging.getLogger(__name__)

MOTIVO_REVISAO_PENDENTE = (
    "Sinal de crédito/débito indeterminado — revisão manual pendente"
)

# Categorias de rastreabilidade da revisão manual (FIX C, rodada 2).
# Usadas para compor a chave "revisao_manual" do retorno.
CAT_INCLUIDA_MANUAL = "incluida_manual"
CAT_EXCLUIDA_MANUAL = "excluida_manual"
CAT_PENDENTE = "pendente"


def is_month_complete(first_day: date, last_day: date) -> bool:
    """
    Verifica se o período entre a primeira e a última transação do mês
    cobre mais de 20 dias, indicando um extrato de mês completo.
    """
    if not first_day or not last_day:
        return False
    return (last_day - first_day).days + 1 > 20


def _classify_transaction(
    idx: int,
    t: Transaction,
    holder_name: Optional[str],
    manual_exclusions: Optional[Dict[int, str]],
    manual_inclusions: Optional[Set[int]],
) -> Tuple[bool, str, Optional[str]]:
    """
    Decide (is_excluded, reason, review_category) para um lançamento,
    respeitando a revisão manual do operador.

    Prioridade:
      1. Exclusão manual explícita (motivo propagado pelo rules_engine);
      2. Inclusão manual explícita (força crédito; regras automáticas de
         compliance — mesma titularidade/apostas — continuam ativas);
      3. Padrão de segurança para needs_review sem decisão ("manter segurança":
         exclui e audita — nunca incluir renda por presunção em laudo).

    FIX C (rodada 2): retorna também review_category para o cálculo da chave
    "revisao_manual" sem duplicar a árvore de decisão no loop principal:
      - "incluida_manual": needs_review confirmada como renda pelo operador
        (e não barrada por regra de compliance);
      - "excluida_manual": decisão explícita de exclusão do operador (ou
        inclusão manual barrada por regra de compliance);
      - "pendente": needs_review sem decisão do operador (excluída por
        segurança e auditada);
      - None: lançamento com sinal determinado, fluxo automático.

    NOTA: Esta função pode mutar o objeto Transaction (t.is_credit,
    t.manually_confirmed, t.amount) para compatibilidade com
    report_generator e para a normalização B2.
    """
    if t.needs_review:
        if manual_exclusions and idx in manual_exclusions:
            is_excluded, reason = evaluate_transaction(
                t,
                holder_name=holder_name,
                manual_exclusions=manual_exclusions,
                transaction_index=idx,
            )
            return is_excluded, reason, CAT_EXCLUIDA_MANUAL

        if manual_inclusions and idx in manual_inclusions:
            # Operador confirmou como renda: força crédito e marca o
            # lançamento para o asterisco de rastreabilidade no relatório
            # (atributo dinâmico lido via getattr no report_generator).
            t.is_credit = True
            t.manually_confirmed = True
            # FIX B2 (rodada 2): renda confirmada pelo operador JAMAIS entra
            # negativa no total (caso raro de "-" explícito confirmado).
            t.amount = abs(t.amount)
            is_excluded, reason = evaluate_transaction(
                t,
                holder_name=holder_name,
                manual_exclusions=manual_exclusions,
                transaction_index=idx,
            )
            # Inclusão manual barrada por compliance (ex.: aposta/mesma
            # titularidade) conta como exclusão na rastreabilidade.
            category = (
                CAT_EXCLUIDA_MANUAL if is_excluded else CAT_INCLUIDA_MANUAL
            )
            return is_excluded, reason, category

        # Sem decisão do operador: padrão de segurança = exclui e audita
        # (default "manter segurança").
        return True, MOTIVO_REVISAO_PENDENTE, CAT_PENDENTE

    # Lançamento com sinal determinado: fluxo automático normal.
    is_excluded, reason = evaluate_transaction(
        t,
        holder_name=holder_name,
        manual_exclusions=manual_exclusions,
        transaction_index=idx,
    )
    # Crédito automático desmarcado pelo operador chega aqui com o índice em
    # manual_exclusions — rastreia como exclusão manual.
    if manual_exclusions and idx in manual_exclusions:
        return is_excluded, reason, CAT_EXCLUIDA_MANUAL
    return is_excluded, reason, None


def calculate_income_metrics(
    transactions: List[Transaction],
    holder_name: Optional[str] = None,
    manual_exclusions: Optional[Dict[int, str]] = None,
    manual_inclusions: Optional[Set[int]] = None,
) -> Dict[str, Any]:
    """
    Processa todas as transações, aplica regras de negócio + revisão manual
    e calcula as métricas de apuração de renda.

    ⚠️  CONTRATO (SALVAGUARDA BUG 4):
    A lista `transactions` DEVE vir já deduplicada e ordenada pelo app.py.
    Esta função NUNCA deduplica internamente — os índices `idx` usados aqui
    correspondem 1:1 aos índices da tabela de revisão do app.py, e são os
    mesmos usados em manual_exclusions/manual_inclusions.

    Args:
        transactions: Lista bruta JÁ DEDUPLICADA (a posição na lista é o
            índice usado nas estruturas de revisão manual).
        holder_name: Nome do titular (habilita a regra de mesma titularidade
            por contraparte). Opcional.
        manual_exclusions: {índice: motivo} — exclusões do operador. Opcional.
        manual_inclusions: {índices} — confirmações do operador para
            lançamentos needs_review. Opcional.

    Returns:
        Dict com as chaves históricas: total_geral, media_mensal_geral,
        media_meses_completos, resumo_mensal, entradas_validas,
        entradas_excluidas; e a nova chave revisao_manual:
        {"incluidas": [índices], "excluidas": [índices]} (FIX C).
    """
    # =====================================================================
    # ⚠️  SALVAGUARDA BUG 4: NÃO CHAMAR deduplicate_transactions() AQUI.
    # A deduplicação é feita no app.py ANTES da revisão manual.
    # Se chamarmos aqui, os índices de manual_exclusions/manual_inclusions
    # deixam de corresponder às transações reais, causando decisões
    # silenciosamente erradas do operador.
    # =====================================================================

    if not transactions:
        # Retorno rápido para lista vazia (evita processamento desnecessário)
        return {
            "total_geral": Decimal('0.00'),
            "media_mensal_geral": Decimal('0.00'),
            "media_meses_completos": Decimal('0.00'),
            "resumo_mensal": [],
            "entradas_validas": [],
            "entradas_excluidas": [],
            "revisao_manual": {"incluidas": [], "excluidas": []},
        }

    valid_transactions: List[Transaction] = []
    excluded_transactions: List[Dict[str, Any]] = []
    # FIX C (rodada 2): rastreabilidade da revisão manual.
    review_incluidas: List[int] = []
    review_excluidas: List[int] = []

    # Estruturas pré-alocadas para agrupamento em uma única passagem
    monthly_valid_data: Dict[Tuple[int, int], List[Transaction]] = defaultdict(list)
    monthly_all_dates: Dict[Tuple[int, int], List[date]] = defaultdict(list)

    # 1. Classificação + Agrupamento em UMA ÚNICA PASSAGEM
    # IMPORTANTE: iteramos sobre `transactions` (já deduplicada pelo app.py).
    # O índice `idx` aqui é o MESMO índice da tabela de revisão do app.py.
    for idx, t in enumerate(transactions):
        is_excluded, reason, review_category = _classify_transaction(
            idx, t, holder_name, manual_exclusions, manual_inclusions
        )
        if review_category == CAT_INCLUIDA_MANUAL:
            review_incluidas.append(idx)
        elif review_category in (CAT_EXCLUIDA_MANUAL, CAT_PENDENTE):
            review_excluidas.append(idx)

        # CORREÇÃO: Transações com data pendente de revisão (sentinela 1900-01-01)
        # não entram no agrupamento mensal, pois o mês real é desconhecido.
        # Elas ainda aparecem na revisão/exclusão mas não afetam médias mensais.
        date_pending = getattr(t, 'date_pending_review', False)
        if not date_pending:
            month_key = (t.date.year, t.date.month)
            monthly_all_dates[month_key].append(t.date)
        else:
            # Para transações com data pendente, usa chave especial que não conta para meses
            month_key = None

        if is_excluded:
            excluded_transactions.append({
                "date": t.date,
                "description": t.description,
                "reason": reason,
                "amount": t.amount,
            })
        else:
            valid_transactions.append(t)
            if month_key is not None:
                monthly_valid_data[month_key].append(t)

    # 2. Cálculos agregados (usando Decimal para precisão monetária)
    total_geral = sum((t.amount for t in valid_transactions), Decimal('0.00'))

    # União de todos os meses que apareceram (válidos ou excluídos)
    all_months = set(monthly_valid_data.keys()) | set(monthly_all_dates.keys())
    num_months_total = len(all_months)

    # Média Mensal Geral = Total Geral / número de meses com pelo menos 1 lançamento
    media_mensal_geral = (
        total_geral / num_months_total if num_months_total > 0 else Decimal('0.00')
    )

    # CORREÇÃO CRÍTICA: Média de Meses Completos
    # Regra: Soma dos totais APENAS dos meses completos (> 20 dias) / número de meses completos
    complete_months_totals = []
    for month_key, dates in monthly_all_dates.items():
        if not dates:
            continue
        # Calcula dias cobertos (ex: dia 1 ao dia 31 = 31 dias)
        dias = (max(dates) - min(dates)).days + 1
        if dias > 20:
            # Mês completo: soma o total válido deste mês
            valid_txs = monthly_valid_data.get(month_key, [])
            total_mes = sum((t.amount for t in valid_txs), Decimal('0.00'))
            complete_months_totals.append(total_mes)

    count_complete_months = len(complete_months_totals)
    total_meses_completos = sum(complete_months_totals, Decimal('0.00'))
    
    media_meses_completos = (
        total_meses_completos / count_complete_months
        if count_complete_months > 0
        else Decimal('0.00')
    )

    # 3. Resumo mensal ordenado para interface/relatório
    monthly_summary: List[Dict[str, Any]] = []
    sorted_keys = sorted(monthly_valid_data.keys(), key=lambda x: (x[0], x[1]))
    for key in sorted_keys:
        year, month = key
        valid_txs = monthly_valid_data[key]
        total_valido = sum((t.amount for t in valid_txs), Decimal('0.00'))
        # CORREÇÃO: Calcular dias cobertos para este mês
        all_dates_for_month = monthly_all_dates[key]
        if all_dates_for_month:
            dias_cobertos = (max(all_dates_for_month) - min(all_dates_for_month)).days + 1
        else:
            dias_cobertos = 0
        monthly_summary.append({
            "month_label": f"{month:02d}/{year}",
            "dias_cobertos": dias_cobertos,
            "qtd_entradas_validas": len(valid_txs),
            "total_valido": total_valido,
        })

    return {
        "total_geral": total_geral,
        "media_mensal_geral": media_mensal_geral,
        "media_meses_completos": media_meses_completos,
        "resumo_mensal": monthly_summary,
        "entradas_validas": valid_transactions,
        "entradas_excluidas": excluded_transactions,
        "revisao_manual": {
            "incluidas": review_incluidas,
            "excluidas": review_excluidas,
        },
    }