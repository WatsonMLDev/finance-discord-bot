"""Weekly snapshot and monthly close-out digest generators for #digests (ADR 0004, 0005)."""

from __future__ import annotations

import calendar
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row

from finance_bot.budget.config import load_budget
from finance_bot.budget.rollups import compute_budget_rollup, compute_monthly_rollup
from finance_bot.patterns.health import generate_pattern_health_report


def _fmt_money(amount: Decimal) -> str:
    return f"${amount:,.2f}"


def _fetch_open_inquiries(conn: psycopg.Connection[Any], *, limit: int = 10) -> tuple[int, list[dict[str, Any]]]:
    with conn.cursor(row_factory=dict_row) as cur:
        cnt_row = cur.execute(
            "SELECT COUNT(*) AS cnt FROM inquiries WHERE status = 'open'"
        ).fetchone()
        total = int(cnt_row["cnt"]) if cnt_row is not None else 0
        rows = cur.execute(
            """
            SELECT i.inquiry_id::text AS inquiry_id,
                   i.kind,
                   i.reason,
                   e.amount,
                   COALESCE(e.merchant_display, e.merchant_name, e.plaid_name) AS merchant
            FROM inquiries i
            LEFT JOIN ledger_entries e ON e.entry_id = i.entry_id
            WHERE i.status = 'open'
            ORDER BY i.created_at DESC
            LIMIT %s
            """,
            (limit,),
        ).fetchall()
        return total, list(rows)


def _fetch_plaid_health(conn: psycopg.Connection[Any]) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cur:
        return list(
            cur.execute(
                """
                SELECT s.item_id,
                       COALESCE(s.institution_name, s.item_id) AS institution_name,
                       s.status,
                       s.consent_expiration_time,
                       s.last_successful_update,
                       lr.status AS last_run_status,
                       lr.added_count AS last_run_added,
                       lr.error_detail AS last_run_error,
                       lr.finished_at AS last_run_finished_at
                FROM plaid_sync_status s
                LEFT JOIN LATERAL (
                    SELECT status, added_count, error_detail, finished_at
                    FROM sync_runs r
                    WHERE r.item_id = s.item_id
                    ORDER BY r.started_at DESC
                    LIMIT 1
                ) lr ON TRUE
                ORDER BY institution_name ASC
                """
            ).fetchall()
        )


def generate_weekly_digest(
    dsn: str,
    vault_dir: Path | str,
    *,
    as_of: date | None = None,
) -> str:
    """Generate a weekly #digests snapshot: spending vs. pace, Inquiries, Flags, Plaid health."""
    effective_date = as_of or date.today()
    month_start = date(effective_date.year, effective_date.month, 1)
    days_in_month = calendar.monthrange(effective_date.year, effective_date.month)[1]
    pace_pct = (effective_date.day / days_in_month) * 100.0

    budget = load_budget(vault_dir)

    with psycopg.connect(dsn) as conn:
        rollup = compute_budget_rollup(conn, budget, month_start, effective_date)
        open_inq_count, open_inquiries = _fetch_open_inquiries(conn, limit=5)
        plaid_health = _fetch_plaid_health(conn)

    total_budget_target = sum(
        (b.target for b in rollup.buckets.values()),
        Decimal("0.00"),
    )
    spend_pct = (
        float(rollup.core_budget_spend / total_budget_target * 100)
        if total_budget_target > 0
        else 0.0
    )

    lines: list[str] = [
        f"## Weekly Snapshot — {effective_date.isoformat()}",
        "",
        "### Spending vs. Pace (Month-to-Date)",
        f"- Month progress: Day {effective_date.day}/{days_in_month} ({pace_pct:.0f}%)",
        (
            f"- **Core Budget Spend**: {_fmt_money(rollup.core_budget_spend)} / "
            f"{_fmt_money(total_budget_target)} ({spend_pct:.0f}%)"
        ),
        f"- **Actual Total Cashflow Spend**: {_fmt_money(rollup.actual_total_cashflow_spend)}",
        f"- **Actual Income MTD**: {_fmt_money(rollup.actual_income)}",
    ]

    for bname in ("fixed", "variable", "goal", "debt_payoff"):
        b = rollup.buckets.get(bname)
        if b is not None and (b.target > 0 or b.core_actual > 0):
            lines.append(
                f"  - `{bname}`: {_fmt_money(b.core_actual)} / {_fmt_money(b.target)} "
                f"(variance {_fmt_money(b.variance)})"
            )

    lines.extend(["", f"### Open Inquiries ({open_inq_count})"])
    if not open_inquiries:
        lines.append("- None — all caught up!")
    else:
        for inq in open_inquiries:
            merch = inq.get("merchant") or inq["kind"]
            amt = f" ({_fmt_money(Decimal(str(inq['amount'])))})" if inq.get("amount") is not None else ""
            lines.append(f"- [{inq['kind']}] {merch}{amt}: {inq['reason']}")

    lines.extend(["", "### Active Flags"])
    flags = rollup.flags
    has_flags = False
    if flags.disputed_active_entries:
        has_flags = True
        lines.append(
            f"- **Under Dispute** (`dispute`): {len(flags.disputed_active_entries)} item(s), "
            f"{_fmt_money(flags.disputed_active_total)}"
        )
    if flags.reimbursable_active_entries:
        has_flags = True
        lines.append(
            f"- **Pending Reimbursement** (`reimbursable`): {len(flags.reimbursable_active_entries)} item(s), "
            f"{_fmt_money(flags.reimbursable_active_total)}"
        )
    if flags.one_off_anomaly_entries:
        has_flags = True
        lines.append(
            f"- **One-Off Anomalies** (`one-off-anomaly`): {len(flags.one_off_anomaly_entries)} item(s), "
            f"{_fmt_money(flags.one_off_anomaly_total)}"
        )
    if flags.cancel_subscriptions_active:
        has_flags = True
        lines.append(
            f"- **Action Required (`cancel-subscription`)**: {len(flags.cancel_subscriptions_active)} active"
        )
        for item in flags.cancel_subscriptions_active:
            lines.append(
                f"  - {item.merchant_display} ({_fmt_money(item.amount)}): {item.reason or 'cancel pending'}"
            )
    if not has_flags:
        lines.append("- No active Flags.")

    lines.extend(["", "### Plaid Consent & Sync Health"])
    if not plaid_health:
        lines.append("- No Plaid items connected yet.")
    else:
        now_utc = datetime.now(timezone.utc)
        for item in plaid_health:
            consent = item.get("consent_expiration_time")
            consent_str = consent.date().isoformat() if isinstance(consent, datetime) else "n/a"
            warn = ""
            if item["status"] != "active":
                warn = f" ⚠️ status={item['status']}"
            elif isinstance(consent, datetime) and (consent - now_utc).days <= 30:
                warn = f" ⚠️ consent expires {consent_str}"
            run_status = item.get("last_run_status") or "no_runs"
            lines.append(
                f"- **{item['institution_name']}**: status=`{item['status']}`, "
                f"last_sync=`{run_status}`, consent_exp=`{consent_str}`{warn}"
            )

    return "\n".join(lines)


def generate_monthly_digest(
    dsn: str,
    vault_dir: Path | str,
    *,
    year: int,
    month: int,
    as_of: date | None = None,
) -> str:
    """Generate a monthly #digests close-out: Net Income, allocations, rollovers, pattern health."""
    last_day = calendar.monthrange(year, month)[1]
    effective_as_of = as_of or date(year, month, last_day)
    budget = load_budget(vault_dir)

    with psycopg.connect(dsn) as conn:
        rollup = compute_monthly_rollup(conn, budget, year, month)
        health = generate_pattern_health_report(conn, vault_dir, as_of=effective_as_of)

    lines: list[str] = [
        f"## Monthly Close-Out — {year:04d}-{month:02d}",
        "",
        "### Income - Fixed = Net Income",
        (
            f"- **Expected**: {_fmt_money(rollup.expected_income)} - "
            f"{_fmt_money(rollup.fixed_target)} = **{_fmt_money(rollup.expected_net_income)}**"
        ),
        (
            f"- **Actual (Core)**: {_fmt_money(rollup.actual_income)} - "
            f"{_fmt_money(rollup.fixed_core_actual)} = **{_fmt_money(rollup.actual_net_income_core)}**"
        ),
        "",
        "### Side-by-Side Spend Summary",
        f"- **Core Budget Spend**: {_fmt_money(rollup.core_budget_spend)}",
        f"- **Actual Total Cashflow Spend**: {_fmt_money(rollup.actual_total_cashflow_spend)}",
        f"- **Actual Total Cashflow Net**: {_fmt_money(rollup.actual_total_cashflow_net)}",
        f"- **Recurring Baseline Spend**: {_fmt_money(rollup.recurring_baseline_spend)}",
        "",
        "### Surplus Allocations Progress",
    ]

    for bname, alloc in rollup.allocations.items():
        rule_desc = (
            f"{alloc.rule_pct}%"
            if alloc.rule_pct is not None
            else (_fmt_money(alloc.rule_amount) if alloc.rule_amount is not None else "category targets")
        )
        lines.append(
            f"- `{bname}` ({rule_desc}): actual {_fmt_money(alloc.core_actual)} vs. "
            f"target {_fmt_money(alloc.target_from_expected_net)} "
            f"(variance {_fmt_money(alloc.variance_vs_expected)})"
        )

    lines.extend(["", "### Sinking-Fund Rollover Balances"])
    if not rollup.rollover_balances:
        lines.append("- No rollover categories configured.")
    else:
        for slug, bal in sorted(rollup.rollover_balances.items()):
            lines.append(f"- `{slug}`: {_fmt_money(bal)}")

    lines.extend(["", f"### Recognition Pattern Health ({len(health.all_warnings)} warning(s))"])
    if not health.all_warnings:
        lines.append(
            f"- All {health.active_pattern_count} active Recognition Pattern(s) look healthy."
        )
    else:
        for warning in health.all_warnings:
            lines.append(f"- [{warning.kind}] `{warning.pattern_id}`: {warning.message}")

    return "\n".join(lines)
