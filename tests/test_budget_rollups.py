"""Integration tests for Budget rollups, dynamic rollovers, Internal Transfer exclusion, and Flag semantics."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import psycopg

from finance_bot.budget import (
    compute_budget_rollup,
    compute_monthly_rollup,
    load_budget,
)
from finance_bot.db.migrations import apply_migrations
from tests.conftest import IsolatedDatabase

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_VAULT = REPO_ROOT / "examples" / "vault"


def _seed_accounts(conn: psycopg.Connection) -> None:
    conn.execute(
        """
        INSERT INTO plaid_items (item_id, institution_name)
        VALUES ('item_1', 'Example Bank')
        ON CONFLICT (item_id) DO NOTHING
        """
    )
    for acc_id, mask in (("acc_checking", "1111"), ("acc_savings", "2222"), ("acc_card", "3333")):
        conn.execute(
            """
            INSERT INTO linked_accounts (linked_account_id, item_id, name, mask, type, subtype)
            VALUES (%s, 'item_1', %s, %s, 'depository', 'checking')
            ON CONFLICT (linked_account_id) DO NOTHING
            """,
            (acc_id, f"Account {acc_id}", mask),
        )


def _insert_entry(
    conn: psycopg.Connection,
    *,
    plaid_tx_id: str,
    account_id: str = "acc_checking",
    status: str = "posted",
    amount: Decimal,
    tx_date: date,
    category: str | None = None,
    merchant_display: str | None = None,
) -> str:
    row = conn.execute(
        """
        INSERT INTO ledger_entries (
            plaid_transaction_id, linked_account_id, status, amount, date,
            original_description, plaid_name, merchant_name,
            category, merchant_display, classified_by
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'user')
        RETURNING entry_id
        """,
        (
            plaid_tx_id,
            account_id,
            status,
            amount,
            tx_date,
            merchant_display or plaid_tx_id,
            merchant_display or plaid_tx_id,
            merchant_display or plaid_tx_id,
            category,
            merchant_display or plaid_tx_id,
        ),
    ).fetchone()
    return str(row[0])


def test_top_down_rollup_excludes_transfers_and_non_posted_and_computes_dynamic_rollover(
    isolated_pg_db: IsolatedDatabase,
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    budget = load_budget(EXAMPLE_VAULT)

    with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
        with conn.transaction():
            _seed_accounts(conn)

            # Jan & Feb spending in rollover category savings/car-maintenance ($100/mo budget)
            e_car_jan = _insert_entry(
                conn,
                plaid_tx_id="tx_car_jan",
                amount=Decimal("60.00"),
                tx_date=date(2026, 1, 20),
                category="savings/car-maintenance",
                merchant_display="Oil Change",
            )
            # March entries:
            # Income (-$5200.00 in Plaid sign convention)
            _insert_entry(
                conn,
                plaid_tx_id="tx_payroll_mar",
                amount=Decimal("-5200.00"),
                tx_date=date(2026, 3, 1),
                category=None,
                merchant_display="Example Employer Payroll",
            )
            # Fixed: Rent + Internet
            _insert_entry(
                conn,
                plaid_tx_id="tx_rent_mar",
                amount=Decimal("1650.00"),
                tx_date=date(2026, 3, 1),
                category="housing/rent",
                merchant_display="Landlord",
            )
            _insert_entry(
                conn,
                plaid_tx_id="tx_net_mar",
                amount=Decimal("65.00"),
                tx_date=date(2026, 3, 5),
                category="utilities/internet",
                merchant_display="ISP",
            )
            # Variable: Groceries
            _insert_entry(
                conn,
                plaid_tx_id="tx_groc_mar",
                amount=Decimal("400.00"),
                tx_date=date(2026, 3, 10),
                category="food/groceries",
                merchant_display="Market",
            )
            # Goal (rollover): Car maintenance $90 in March
            _insert_entry(
                conn,
                plaid_tx_id="tx_car_mar",
                amount=Decimal("90.00"),
                tx_date=date(2026, 3, 12),
                category="savings/car-maintenance",
                merchant_display="Tires",
            )
            # Debt payoff: Student loan
            _insert_entry(
                conn,
                plaid_tx_id="tx_loan_mar",
                amount=Decimal("320.00"),
                tx_date=date(2026, 3, 15),
                category="debt/student-loan",
                merchant_display="Loan Servicer",
            )

            # Excluded: auto_matched Internal Transfer ($500 out, -$500 in)
            e_auto_out = _insert_entry(
                conn,
                plaid_tx_id="tx_auto_out",
                account_id="acc_checking",
                amount=Decimal("500.00"),
                tx_date=date(2026, 3, 16),
                category="savings/emergency-fund",
            )
            e_auto_in = _insert_entry(
                conn,
                plaid_tx_id="tx_auto_in",
                account_id="acc_savings",
                amount=Decimal("-500.00"),
                tx_date=date(2026, 3, 16),
                category=None,
            )
            conn.execute(
                """
                INSERT INTO internal_transfers (out_entry_id, in_entry_id, match_method, status)
                VALUES (%s, %s, 'mask_and_auth', 'auto_matched')
                """,
                (e_auto_out, e_auto_in),
            )

            # Excluded: confirmed Internal Transfer ($200 out, -$200 in)
            e_conf_out = _insert_entry(
                conn,
                plaid_tx_id="tx_conf_out",
                account_id="acc_checking",
                amount=Decimal("200.00"),
                tx_date=date(2026, 3, 17),
                category="food/dining",
            )
            e_conf_in = _insert_entry(
                conn,
                plaid_tx_id="tx_conf_in",
                account_id="acc_card",
                amount=Decimal("-200.00"),
                tx_date=date(2026, 3, 17),
                category=None,
            )
            conn.execute(
                """
                INSERT INTO internal_transfers (out_entry_id, in_entry_id, match_method, status)
                VALUES (%s, %s, 'manual', 'confirmed')
                """,
                (e_conf_out, e_conf_in),
            )

            # Included: rejected Internal Transfer ($30 dining) MUST NOT be excluded
            e_rej_out = _insert_entry(
                conn,
                plaid_tx_id="tx_rej_out",
                account_id="acc_checking",
                amount=Decimal("30.00"),
                tx_date=date(2026, 3, 18),
                category="food/dining",
            )
            e_rej_in = _insert_entry(
                conn,
                plaid_tx_id="tx_rej_in",
                account_id="acc_savings",
                amount=Decimal("-30.00"),
                tx_date=date(2026, 3, 18),
                category=None,
            )
            conn.execute(
                """
                INSERT INTO internal_transfers (out_entry_id, in_entry_id, match_method, status)
                VALUES (%s, %s, 'fuzzy_window', 'rejected')
                """,
                (e_rej_out, e_rej_in),
            )

            # Excluded: pending, superseded, removed entries
            _insert_entry(
                conn,
                plaid_tx_id="tx_pending",
                status="pending",
                amount=Decimal("99.00"),
                tx_date=date(2026, 3, 20),
                category="food/dining",
            )
            _insert_entry(
                conn,
                plaid_tx_id="tx_superseded",
                status="superseded",
                amount=Decimal("88.00"),
                tx_date=date(2026, 3, 20),
                category="food/dining",
            )
            _insert_entry(
                conn,
                plaid_tx_id="tx_removed",
                status="removed",
                amount=Decimal("77.00"),
                tx_date=date(2026, 3, 20),
                category="food/dining",
            )

    rollup = compute_monthly_rollup(isolated_pg_db.admin_dsn, budget, 2026, 3)

    # Income: 5200 payroll + 30 rejected-transfer inflow = 5230.00 (auto/confirmed transfer inflows excluded)
    assert rollup.expected_income == Decimal("5200.00")
    assert rollup.actual_income == Decimal("5230.00")

    # Fixed: target = 1650 + 65 + 9.99 = 1724.99; actual = 1650 + 65 = 1715.00
    assert rollup.fixed_target == Decimal("1724.99")
    assert rollup.fixed_core_actual == Decimal("1715.00")
    assert rollup.fixed_total_actual == Decimal("1715.00")
    assert rollup.expected_net_income == Decimal("3475.01")
    assert rollup.actual_net_income_core == Decimal("3515.00")

    # Total spending in March = 1650 + 65 + 400 + 90 + 320 + 30 = 2555.00
    assert rollup.core_budget_spend == Decimal("2555.00")
    assert rollup.actual_total_cashflow_spend == Decimal("2555.00")
    assert rollup.actual_total_cashflow_net == Decimal("5230.00") - Decimal("2555.00")

    # Surplus allocation targets from expected_net_income (3475.01):
    # goal_pct=25% -> 868.75, debt_payoff_pct=15% -> 521.25, variable_pct=60% -> 2085.01
    assert rollup.allocations["goal"].target_from_expected_net == Decimal("868.75")
    assert rollup.allocations["debt_payoff"].target_from_expected_net == Decimal("521.25")
    assert rollup.allocations["variable"].target_from_expected_net == Decimal("2085.01")

    # Dynamic rollover for savings/car-maintenance from 2026-01-01 through 2026-03-31 (3 months):
    # Budgeted = 3 * $100 = $300; Spent = $60 (Jan) + $90 (Mar) = $150 -> Balance = $150.00
    assert rollup.rollover_balances["savings/car-maintenance"] == Decimal("150.00")
    assert rollup.categories["savings/car-maintenance"].rollover_balance == Decimal("150.00")
    # savings/emergency-fund: 3 * $500 = $1500 budgeted, $0 spent (auto_matched transfer excluded) -> $1500.00
    assert rollup.rollover_balances["savings/emergency-fund"] == Decimal("1500.00")

    # Verify dynamic rollover reacts immediately when historical entry is reclassified (no mutable table!)
    with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
        with conn.transaction():
            conn.execute(
                "UPDATE ledger_entries SET category = 'transport/fuel' WHERE entry_id = %s",
                (e_car_jan,),
            )

    rollup_after = compute_monthly_rollup(isolated_pg_db.admin_dsn, budget, 2026, 3)
    # Now car-maintenance spent is only $90 (Mar) -> Balance = $300 - $90 = $210.00
    assert rollup_after.rollover_balances["savings/car-maintenance"] == Decimal("210.00")


def test_flag_semantics_active_resolved_transitions_and_multi_flag_entries(
    isolated_pg_db: IsolatedDatabase,
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    budget = load_budget(EXAMPLE_VAULT)

    with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
        with conn.transaction():
            _seed_accounts(conn)

            # 1. Routine groceries ($100)
            _insert_entry(
                conn,
                plaid_tx_id="tx_normal",
                amount=Decimal("100.00"),
                tx_date=date(2026, 3, 5),
                category="food/groceries",
                merchant_display="Market",
            )

            # 2. Active dispute ($80) -> excluded from Core Budget, in Actual Total Cashflow & disputed_active
            e_dispute_active = _insert_entry(
                conn,
                plaid_tx_id="tx_dispute_active",
                amount=Decimal("80.00"),
                tx_date=date(2026, 3, 6),
                category="food/dining",
                merchant_display="Bad Charge",
            )
            f_dispute_id = str(
                conn.execute(
                    """
                    INSERT INTO entry_flags (entry_id, flag_type, status, reason)
                    VALUES (%s, 'dispute', 'active', 'Double billed')
                    RETURNING flag_id
                    """,
                    (e_dispute_active,),
                ).fetchone()[0]
            )

            # 3. Active reimbursable ($120) -> excluded from Core Budget, in Actual Total Cashflow & reimbursable_active
            e_reimb_active = _insert_entry(
                conn,
                plaid_tx_id="tx_reimb_active",
                amount=Decimal("120.00"),
                tx_date=date(2026, 3, 7),
                category="food/dining",
                merchant_display="Team Lunch",
            )
            f_reimb_id = str(
                conn.execute(
                    """
                    INSERT INTO entry_flags (entry_id, flag_type, status, reason)
                    VALUES (%s, 'reimbursable', 'active', 'Work expense')
                    RETURNING flag_id
                    """,
                    (e_reimb_active,),
                ).fetchone()[0]
            )

            # 4. Active one-off-anomaly ($300) -> included in Actual & Core Budget, excluded from recurring baseline
            e_anomaly = _insert_entry(
                conn,
                plaid_tx_id="tx_anomaly",
                amount=Decimal("300.00"),
                tx_date=date(2026, 3, 8),
                category="food/groceries",
                merchant_display="Bulk Freezer Stockup",
            )
            conn.execute(
                """
                INSERT INTO entry_flags (entry_id, flag_type, status, reason)
                VALUES (%s, 'one-off-anomaly', 'active', 'Annual bulk purchase')
                """,
                (e_anomaly,),
            )

            # 5. Active cancel-subscription ($15) -> included in totals and surfaced until resolved
            e_cancel = _insert_entry(
                conn,
                plaid_tx_id="tx_cancel",
                amount=Decimal("15.00"),
                tx_date=date(2026, 3, 9),
                category="utilities/cloud-storage",
                merchant_display="Old Cloud Plan",
            )
            f_cancel_id = str(
                conn.execute(
                    """
                    INSERT INTO entry_flags (entry_id, flag_type, status, reason)
                    VALUES (%s, 'cancel-subscription', 'active', 'Cancel before next renewal')
                    RETURNING flag_id
                    """,
                    (e_cancel,),
                ).fetchone()[0]
            )

            # 6. Multi-flag entry: BOTH active dispute AND active cancel-subscription ($50)
            # Must be excluded ONCE from Core Budget, appear in disputed_active AND cancel_subscriptions_active
            e_multi = _insert_entry(
                conn,
                plaid_tx_id="tx_multi",
                amount=Decimal("50.00"),
                tx_date=date(2026, 3, 10),
                category="utilities/internet",
                merchant_display="Zombie Gym",
            )
            conn.execute(
                """
                INSERT INTO entry_flags (entry_id, flag_type, status, reason)
                VALUES (%s, 'dispute', 'active', 'Charged after cancellation'),
                       (%s, 'cancel-subscription', 'active', 'Confirm cancellation')
                """,
                (e_multi, e_multi),
            )

    # Initial state (all flags active)
    r1 = compute_budget_rollup(isolated_pg_db.admin_dsn, budget, date(2026, 3, 1), date(2026, 3, 31))
    # Actual total cashflow spend = 100 + 80 + 120 + 300 + 15 + 50 = 665.00
    assert r1.actual_total_cashflow_spend == Decimal("665.00")
    # Core budget spend excludes dispute(80), reimbursable(120), multi-dispute(50) -> 100 + 300 + 15 = 415.00
    assert r1.core_budget_spend == Decimal("415.00")
    # Recurring baseline excludes one-off-anomaly(300) from Core -> 100 + 15 = 115.00
    assert r1.recurring_baseline_spend == Decimal("115.00")
    assert r1.recurring_monthly_average == Decimal("115.00")

    assert r1.flags.disputed_active_total == Decimal("130.00")  # 80 + 50
    assert {e.entry_id for e in r1.flags.disputed_active_entries} == {e_dispute_active, e_multi}
    assert r1.flags.reimbursable_active_total == Decimal("120.00")
    assert {e.entry_id for e in r1.flags.reimbursable_active_entries} == {e_reimb_active}
    assert r1.flags.one_off_anomaly_total == Decimal("300.00")
    assert {e.entry_id for e in r1.flags.cancel_subscriptions_active} == {e_cancel, e_multi}

    # Transition 1:
    # - dispute resolved as 'refunded' -> stays excluded from Core Budget, leaves disputed_active
    # - reimbursable resolved as 'written_off' -> RETURNS to Core Budget Spend, leaves reimbursable_active
    # - cancel-subscription resolved -> leaves cancel_subscriptions_active
    with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
        with conn.transaction():
            conn.execute(
                "UPDATE entry_flags SET status = 'resolved', resolution = 'refunded', resolved_at = now() WHERE flag_id = %s",
                (f_dispute_id,),
            )
            conn.execute(
                "UPDATE entry_flags SET status = 'resolved', resolution = 'written_off', resolved_at = now() WHERE flag_id = %s",
                (f_reimb_id,),
            )
            conn.execute(
                "UPDATE entry_flags SET status = 'resolved', resolution = 'cancelled', resolved_at = now() WHERE flag_id = %s",
                (f_cancel_id,),
            )

    r2 = compute_monthly_rollup(isolated_pg_db.admin_dsn, budget, 2026, 3)
    # Core budget spend now includes written_off reimbursable(120): 415 + 120 = 535.00
    assert r2.core_budget_spend == Decimal("535.00")
    assert r2.actual_total_cashflow_spend == Decimal("665.00")
    assert r2.flags.disputed_active_total == Decimal("50.00")  # only e_multi remains active
    assert r2.flags.reimbursable_active_total == Decimal("0.00")
    assert {e.entry_id for e in r2.flags.cancel_subscriptions_active} == {e_multi}

    # Transition 2:
    # - dispute resolved as 'accepted' (changed from refunded) -> RETURNS to Core Budget Spend
    # - reimbursable resolved as 'reimbursed' (changed from written_off) -> STAYS EXCLUDED from Core Budget Spend
    with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
        with conn.transaction():
            conn.execute(
                "UPDATE entry_flags SET resolution = 'accepted' WHERE flag_id = %s",
                (f_dispute_id,),
            )
            conn.execute(
                "UPDATE entry_flags SET resolution = 'reimbursed' WHERE flag_id = %s",
                (f_reimb_id,),
            )

    r3 = compute_monthly_rollup(isolated_pg_db.admin_dsn, budget, 2026, 3)
    # Core budget spend = 100 + 80 (accepted dispute) + 300 (anomaly) + 15 (cancel) = 495.00
    assert r3.core_budget_spend == Decimal("495.00")
    assert r3.recurring_baseline_spend == Decimal("195.00")


def test_multi_month_recurring_average_and_double_exclusion_multi_flag(
    isolated_pg_db: IsolatedDatabase,
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    budget = load_budget(EXAMPLE_VAULT)

    with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
        with conn.transaction():
            _seed_accounts(conn)
            # $300/mo groceries across Jan, Feb, Mar -> $900 recurring baseline ($300/mo avg)
            for month in (1, 2, 3):
                _insert_entry(
                    conn,
                    plaid_tx_id=f"tx_groc_m{month}",
                    amount=Decimal("300.00"),
                    tx_date=date(2026, month, 10),
                    category="food/groceries",
                )
            # $600 one-off-anomaly in Feb -> included in Core ($1500) & Actual, excluded from recurring avg ($300/mo)
            e_anom = _insert_entry(
                conn,
                plaid_tx_id="tx_feb_anom",
                amount=Decimal("600.00"),
                tx_date=date(2026, 2, 15),
                category="food/dining",
            )
            conn.execute(
                "INSERT INTO entry_flags (entry_id, flag_type, status) VALUES (%s, 'one-off-anomaly', 'active')",
                (e_anom,),
            )
            # $75 entry with BOTH active dispute AND active reimbursable -> excluded ONCE from Core
            e_both = _insert_entry(
                conn,
                plaid_tx_id="tx_both_excl",
                amount=Decimal("75.00"),
                tx_date=date(2026, 3, 20),
                category="food/dining",
            )
            conn.execute(
                """
                INSERT INTO entry_flags (entry_id, flag_type, status)
                VALUES (%s, 'dispute', 'active'), (%s, 'reimbursable', 'active')
                """,
                (e_both, e_both),
            )

    q1 = compute_budget_rollup(
        isolated_pg_db.admin_dsn, budget, date(2026, 1, 1), date(2026, 3, 31)
    )
    assert q1.months_in_period == 3
    assert q1.actual_total_cashflow_spend == Decimal("1575.00")
    assert q1.core_budget_spend == Decimal("1500.00")
    assert q1.recurring_baseline_spend == Decimal("900.00")
    assert q1.recurring_monthly_average == Decimal("300.00")
    assert q1.flags.disputed_active_total == Decimal("75.00")
    assert q1.flags.reimbursable_active_total == Decimal("75.00")

