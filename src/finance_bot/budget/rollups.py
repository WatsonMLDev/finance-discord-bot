"""Side-by-side Budget Rollups, Dynamic Rollovers, and Flag Semantics (ADR 0004)."""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

import psycopg
from psycopg.rows import dict_row

from finance_bot.budget.config import BudgetConfig, SharedAccountConfig

TWO_PLACES = Decimal("0.01")
ZERO = Decimal("0.00")

DISPUTE_EXCLUDED_RESOLUTIONS: frozenset[str] = frozenset(
    {"refunded", "removed", "credited", "reversed", "won"}
)
REIMBURSABLE_EXCLUDED_RESOLUTIONS: frozenset[str] = frozenset(
    {"reimbursed", "refunded", "paid", "credited"}
)
BUCKETS_ORDER: tuple[str, ...] = ("fixed", "variable", "goal", "debt_payoff")
SURPLUS_BUCKETS: tuple[str, ...] = ("goal", "debt_payoff", "variable")


@dataclass(frozen=True)
class FlaggedEntryItem:
    entry_id: str
    plaid_transaction_id: str
    date: date
    amount: Decimal
    category: str | None
    merchant_display: str
    flag_type: str
    flag_status: str
    reason: str | None
    resolution: str | None


@dataclass(frozen=True)
class CategoryRollup:
    slug: str
    bucket: str
    target: Decimal
    core_actual: Decimal
    total_actual: Decimal
    recurring_actual: Decimal
    variance: Decimal
    autopay: bool = False
    rollover: bool = False
    rollover_balance: Decimal | None = None
    shared_split: Decimal | dict[str, Any] | None = None


@dataclass(frozen=True)
class BucketRollup:
    bucket: str
    target: Decimal
    core_actual: Decimal
    total_actual: Decimal
    recurring_actual: Decimal
    variance: Decimal


@dataclass(frozen=True)
class AllocationProgress:
    bucket: str
    rule_pct: Decimal | None
    rule_amount: Decimal | None
    target_from_expected_net: Decimal
    target_from_actual_net: Decimal
    core_actual: Decimal
    variance_vs_expected: Decimal


@dataclass(frozen=True)
class FlagSummary:
    disputed_active_total: Decimal
    disputed_active_entries: tuple[FlaggedEntryItem, ...]
    reimbursable_active_total: Decimal
    reimbursable_active_entries: tuple[FlaggedEntryItem, ...]
    one_off_anomaly_total: Decimal
    one_off_anomaly_entries: tuple[FlaggedEntryItem, ...]
    cancel_subscriptions_active: tuple[FlaggedEntryItem, ...]


@dataclass(frozen=True)
class BudgetRollup:
    start_date: date
    end_date: date
    months_in_period: int
    currency: str

    # Top-down cashflow: Income - Fixed = Net Income
    expected_income: Decimal
    actual_income: Decimal
    fixed_target: Decimal
    fixed_core_actual: Decimal
    fixed_total_actual: Decimal
    expected_net_income: Decimal
    actual_net_income_core: Decimal
    actual_net_income_total: Decimal

    # Side-by-side headline totals
    core_budget_spend: Decimal
    actual_total_cashflow_spend: Decimal
    actual_total_cashflow_net: Decimal
    recurring_baseline_spend: Decimal
    recurring_monthly_average: Decimal

    # Breakdowns
    buckets: dict[str, BucketRollup]
    categories: dict[str, CategoryRollup]
    allocations: dict[str, AllocationProgress]
    rollover_balances: dict[str, Decimal]
    flags: FlagSummary
    shared_accounts: dict[str, SharedAccountConfig]


def _q(val: Decimal) -> Decimal:
    return val.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _months_inclusive(start: date, end: date) -> int:
    if end < start:
        return 0
    return (end.year - start.year) * 12 + (end.month - start.month) + 1


def _is_entry_excluded_from_core(flags: list[dict[str, Any]]) -> bool:
    for flg in flags:
        ftype = (flg["flag_type"] or "").strip().lower()
        fstatus = (flg["status"] or "").strip().lower()
        fres = (flg["resolution"] or "").strip().lower()
        if ftype == "dispute":
            if fstatus == "active" or fres in DISPUTE_EXCLUDED_RESOLUTIONS:
                return True
        elif ftype == "reimbursable":
            if fstatus == "active" or fres in REIMBURSABLE_EXCLUDED_RESOLUTIONS:
                return True
    return False


def _fetch_posted_non_transfer_entries(
    conn: psycopg.Connection,
    *,
    start_date: date,
    end_date: date,
    categories: list[str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    with conn.cursor(row_factory=dict_row) as cur:
        if categories is not None:
            if not categories:
                return [], {}
            entries = cur.execute(
                """
                SELECT e.entry_id::text AS entry_id,
                       e.plaid_transaction_id,
                       e.date,
                       e.amount,
                       e.category,
                       COALESCE(e.merchant_display, e.merchant_name, e.plaid_name, e.plaid_transaction_id) AS merchant_display
                FROM ledger_entries e
                WHERE e.status = 'posted'
                  AND e.date >= %s
                  AND e.date <= %s
                  AND e.category = ANY(%s::text[])
                  AND NOT EXISTS (
                      SELECT 1
                      FROM internal_transfers t
                      WHERE t.status IN ('auto_matched', 'confirmed')
                        AND (t.out_entry_id = e.entry_id OR t.in_entry_id = e.entry_id)
                  )
                ORDER BY e.date ASC, e.entry_id ASC
                """,
                (start_date, end_date, categories),
            ).fetchall()
        else:
            entries = cur.execute(
                """
                SELECT e.entry_id::text AS entry_id,
                       e.plaid_transaction_id,
                       e.date,
                       e.amount,
                       e.category,
                       COALESCE(e.merchant_display, e.merchant_name, e.plaid_name, e.plaid_transaction_id) AS merchant_display
                FROM ledger_entries e
                WHERE e.status = 'posted'
                  AND e.date >= %s
                  AND e.date <= %s
                  AND NOT EXISTS (
                      SELECT 1
                      FROM internal_transfers t
                      WHERE t.status IN ('auto_matched', 'confirmed')
                        AND (t.out_entry_id = e.entry_id OR t.in_entry_id = e.entry_id)
                  )
                ORDER BY e.date ASC, e.entry_id ASC
                """,
                (start_date, end_date),
            ).fetchall()

        if not entries:
            return [], {}

        entry_ids = [e["entry_id"] for e in entries]
        flag_rows = cur.execute(
            """
            SELECT entry_id::text AS entry_id,
                   flag_type,
                   status,
                   reason,
                   resolution
            FROM entry_flags
            WHERE entry_id = ANY(%s::uuid[])
            ORDER BY created_at ASC
            """,
            (entry_ids,),
        ).fetchall()

    flags_by_entry: dict[str, list[dict[str, Any]]] = {}
    for flg in flag_rows:
        flags_by_entry.setdefault(flg["entry_id"], []).append(flg)
    return entries, flags_by_entry


def _compute_rollup_on_conn(
    conn: psycopg.Connection,
    budget: BudgetConfig,
    start_date: date,
    end_date: date,
) -> BudgetRollup:
    if end_date < start_date:
        raise ValueError(f"end_date ({end_date}) must be >= start_date ({start_date})")

    months_in_period = _months_inclusive(start_date, end_date)
    months_dec = Decimal(months_in_period)

    entries, flags_by_entry = _fetch_posted_non_transfer_entries(
        conn,
        start_date=start_date,
        end_date=end_date,
    )

    # Category accumulators
    cat_core: dict[str, Decimal] = {slug: ZERO for slug in budget.categories}
    cat_total: dict[str, Decimal] = {slug: ZERO for slug in budget.categories}
    cat_recurring: dict[str, Decimal] = {slug: ZERO for slug in budget.categories}
    extra_categories: set[str] = set()

    actual_income = ZERO
    core_budget_spend = ZERO
    actual_total_cashflow_spend = ZERO
    recurring_baseline_spend = ZERO

    disputed_active_total = ZERO
    disputed_active_entries: list[FlaggedEntryItem] = []
    reimbursable_active_total = ZERO
    reimbursable_active_entries: list[FlaggedEntryItem] = []
    one_off_anomaly_total = ZERO
    one_off_anomaly_entries: list[FlaggedEntryItem] = []
    cancel_subscriptions_active: list[FlaggedEntryItem] = []

    for entry in entries:
        eid: str = entry["entry_id"]
        amount = Decimal(str(entry["amount"]))
        cat_slug: str | None = entry["category"]
        entry_flags = flags_by_entry.get(eid, [])

        # Determine if inflow/income vs spending/budget category entry
        if cat_slug not in budget.categories and amount < ZERO:
            actual_income += -amount
            continue

        target_slug = cat_slug if cat_slug else "uncategorized"
        if target_slug not in budget.categories:
            extra_categories.add(target_slug)
            cat_core.setdefault(target_slug, ZERO)
            cat_total.setdefault(target_slug, ZERO)
            cat_recurring.setdefault(target_slug, ZERO)

        excluded_from_core = _is_entry_excluded_from_core(entry_flags)
        is_one_off_anomaly = False

        for flg in entry_flags:
            ftype = (flg["flag_type"] or "").strip().lower()
            fstatus = (flg["status"] or "").strip().lower()
            item = FlaggedEntryItem(
                entry_id=eid,
                plaid_transaction_id=entry["plaid_transaction_id"],
                date=entry["date"],
                amount=amount,
                category=cat_slug,
                merchant_display=entry["merchant_display"],
                flag_type=flg["flag_type"],
                flag_status=flg["status"],
                reason=flg["reason"],
                resolution=flg["resolution"],
            )
            if ftype == "dispute" and fstatus == "active":
                disputed_active_total += amount
                disputed_active_entries.append(item)
            elif ftype == "reimbursable" and fstatus == "active":
                reimbursable_active_total += amount
                reimbursable_active_entries.append(item)
            elif ftype == "one-off-anomaly" and fstatus == "active":
                is_one_off_anomaly = True
                one_off_anomaly_total += amount
                one_off_anomaly_entries.append(item)
            elif ftype == "cancel-subscription" and fstatus == "active":
                cancel_subscriptions_active.append(item)

        actual_total_cashflow_spend += amount
        cat_total[target_slug] += amount

        if not excluded_from_core:
            core_budget_spend += amount
            cat_core[target_slug] += amount
            if not is_one_off_anomaly:
                recurring_baseline_spend += amount
                cat_recurring[target_slug] += amount

    # Dynamic rollover balances from budget.start_date through end_date
    rollover_slugs = [slug for slug, cfg in budget.categories.items() if cfg.rollover]
    rollover_balances: dict[str, Decimal] = {}
    if rollover_slugs:
        months_since_start = _months_inclusive(budget.start_date, end_date)
        roll_entries, roll_flags = _fetch_posted_non_transfer_entries(
            conn,
            start_date=budget.start_date,
            end_date=end_date,
            categories=rollover_slugs,
        )
        roll_spent: dict[str, Decimal] = {slug: ZERO for slug in rollover_slugs}
        for rentry in roll_entries:
            eflags = roll_flags.get(rentry["entry_id"], [])
            if not _is_entry_excluded_from_core(eflags):
                roll_spent[rentry["category"]] += Decimal(str(rentry["amount"]))

        for slug in rollover_slugs:
            cfg = budget.categories[slug]
            total_budgeted = cfg.monthly * Decimal(months_since_start)
            rollover_balances[slug] = _q(total_budgeted - roll_spent[slug])

    # Build CategoryRollup map
    category_rollups: dict[str, CategoryRollup] = {}
    for slug, cfg in budget.categories.items():
        target = _q(cfg.monthly * months_dec)
        core_val = _q(cat_core[slug])
        total_val = _q(cat_total[slug])
        rec_val = _q(cat_recurring[slug])
        category_rollups[slug] = CategoryRollup(
            slug=slug,
            bucket=cfg.bucket,
            target=target,
            core_actual=core_val,
            total_actual=total_val,
            recurring_actual=rec_val,
            variance=_q(target - core_val),
            autopay=cfg.autopay,
            rollover=cfg.rollover,
            rollover_balance=rollover_balances.get(slug),
            shared_split=cfg.shared_split,
        )

    for slug in sorted(extra_categories):
        core_val = _q(cat_core[slug])
        total_val = _q(cat_total[slug])
        rec_val = _q(cat_recurring[slug])
        category_rollups[slug] = CategoryRollup(
            slug=slug,
            bucket="uncategorized",
            target=ZERO,
            core_actual=core_val,
            total_actual=total_val,
            recurring_actual=rec_val,
            variance=_q(ZERO - core_val),
        )

    # Build BucketRollup map
    bucket_names = list(BUCKETS_ORDER)
    if extra_categories:
        bucket_names.append("uncategorized")
    buckets: dict[str, BucketRollup] = {}
    for bname in bucket_names:
        b_cats = [c for c in category_rollups.values() if c.bucket == bname]
        b_target = _q(sum((c.target for c in b_cats), ZERO))
        b_core = _q(sum((c.core_actual for c in b_cats), ZERO))
        b_total = _q(sum((c.total_actual for c in b_cats), ZERO))
        b_rec = _q(sum((c.recurring_actual for c in b_cats), ZERO))
        buckets[bname] = BucketRollup(
            bucket=bname,
            target=b_target,
            core_actual=b_core,
            total_actual=b_total,
            recurring_actual=b_rec,
            variance=_q(b_target - b_core),
        )

    expected_income = _q(budget.income.monthly_expected * months_dec)
    actual_income_q = _q(actual_income)
    fixed_bucket = buckets["fixed"]
    expected_net_income = _q(expected_income - fixed_bucket.target)
    actual_net_income_core = _q(actual_income_q - fixed_bucket.core_actual)
    actual_net_income_total = _q(actual_income_q - fixed_bucket.total_actual)

    # Build Surplus Allocations progress
    alloc_cfg = budget.allocations
    allocations: dict[str, AllocationProgress] = {}
    for bname in SURPLUS_BUCKETS:
        rule_pct: Decimal | None = getattr(alloc_cfg, f"{bname}_pct")
        rule_amount: Decimal | None = getattr(alloc_cfg, f"{bname}_amount")
        b_rollup = buckets[bname]
        if rule_amount is not None:
            exp_target = _q(rule_amount * months_dec)
            act_target = _q(rule_amount * months_dec)
        elif rule_pct is not None:
            exp_target = _q(expected_net_income * rule_pct / Decimal("100"))
            act_target = _q(actual_net_income_core * rule_pct / Decimal("100"))
        else:
            exp_target = b_rollup.target
            act_target = b_rollup.target

        allocations[bname] = AllocationProgress(
            bucket=bname,
            rule_pct=rule_pct,
            rule_amount=rule_amount,
            target_from_expected_net=exp_target,
            target_from_actual_net=act_target,
            core_actual=b_rollup.core_actual,
            variance_vs_expected=_q(exp_target - b_rollup.core_actual),
        )

    core_spend_q = _q(core_budget_spend)
    actual_spend_q = _q(actual_total_cashflow_spend)
    recurring_spend_q = _q(recurring_baseline_spend)
    recurring_avg_q = (
        _q(recurring_spend_q / months_dec) if months_in_period > 0 else ZERO
    )

    return BudgetRollup(
        start_date=start_date,
        end_date=end_date,
        months_in_period=months_in_period,
        currency=budget.currency,
        expected_income=expected_income,
        actual_income=actual_income_q,
        fixed_target=fixed_bucket.target,
        fixed_core_actual=fixed_bucket.core_actual,
        fixed_total_actual=fixed_bucket.total_actual,
        expected_net_income=expected_net_income,
        actual_net_income_core=actual_net_income_core,
        actual_net_income_total=actual_net_income_total,
        core_budget_spend=core_spend_q,
        actual_total_cashflow_spend=actual_spend_q,
        actual_total_cashflow_net=_q(actual_income_q - actual_spend_q),
        recurring_baseline_spend=recurring_spend_q,
        recurring_monthly_average=recurring_avg_q,
        buckets=buckets,
        categories=category_rollups,
        allocations=allocations,
        rollover_balances=rollover_balances,
        flags=FlagSummary(
            disputed_active_total=_q(disputed_active_total),
            disputed_active_entries=tuple(disputed_active_entries),
            reimbursable_active_total=_q(reimbursable_active_total),
            reimbursable_active_entries=tuple(reimbursable_active_entries),
            one_off_anomaly_total=_q(one_off_anomaly_total),
            one_off_anomaly_entries=tuple(one_off_anomaly_entries),
            cancel_subscriptions_active=tuple(cancel_subscriptions_active),
        ),
        shared_accounts=budget.shared_accounts,
    )


def compute_budget_rollup(
    dsn_or_conn: str | psycopg.Connection,
    budget: BudgetConfig,
    start_date: date,
    end_date: date,
) -> BudgetRollup:
    """Compute side-by-side Core Budget Spend and Actual Total Cashflow rollups for [start_date, end_date]."""
    if isinstance(dsn_or_conn, str):
        with psycopg.connect(dsn_or_conn) as conn:
            return _compute_rollup_on_conn(conn, budget, start_date, end_date)
    return _compute_rollup_on_conn(dsn_or_conn, budget, start_date, end_date)


def compute_monthly_rollup(
    dsn_or_conn: str | psycopg.Connection,
    budget: BudgetConfig,
    year: int,
    month: int,
) -> BudgetRollup:
    """Convenience wrapper computing a single calendar month rollup."""
    last_day = calendar.monthrange(year, month)[1]
    return compute_budget_rollup(
        dsn_or_conn,
        budget,
        date(year, month, 1),
        date(year, month, last_day),
    )
