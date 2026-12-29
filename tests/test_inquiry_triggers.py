"""Integration tests for Inquiry trigger evaluation against real Postgres."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import psycopg

from finance_bot.budget import (
    InquiryThresholds,
    RulesConfig,
    evaluate_inquiry_triggers,
)
from finance_bot.db.migrations import apply_migrations
from tests.conftest import IsolatedDatabase


def _seed_account(conn: psycopg.Connection, account_id: str = "acc_checking") -> None:
    conn.execute(
        """
        INSERT INTO plaid_items (item_id, institution_name)
        VALUES ('item_1', 'Example Bank')
        ON CONFLICT (item_id) DO NOTHING
        """
    )
    conn.execute(
        """
        INSERT INTO linked_accounts (linked_account_id, item_id, name, mask, type, subtype)
        VALUES (%s, 'item_1', %s, '1111', 'depository', 'checking')
        ON CONFLICT (linked_account_id) DO NOTHING
        """,
        (account_id, f"Account {account_id}"),
    )


def _insert_entry(
    conn: psycopg.Connection,
    *,
    plaid_tx_id: str,
    account_id: str = "acc_checking",
    status: str = "posted",
    amount: Decimal = Decimal("25.00"),
    tx_date: date = date(2026, 3, 15),
    confidence: str | None = "HIGH",
    classified_by: str | None = None,
    category: str | None = None,
    pattern_ref: str | None = None,
    merchant_name: str = "Example Merchant",
) -> str:
    row = conn.execute(
        """
        INSERT INTO ledger_entries (
            plaid_transaction_id, linked_account_id, status, amount, date,
            original_description, plaid_name, merchant_name,
            personal_finance_category_confidence,
            classified_by, category, pattern_ref
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING entry_id
        """,
        (
            plaid_tx_id,
            account_id,
            status,
            amount,
            tx_date,
            merchant_name,
            merchant_name,
            merchant_name,
            confidence,
            classified_by,
            category,
            pattern_ref,
        ),
    ).fetchone()
    return str(row[0])


def test_inquiry_triggers_gate_posted_pending_patterns_and_removed_holds(
    isolated_pg_db: IsolatedDatabase,
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )

    with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
        with conn.transaction():
            _seed_account(conn, "acc_checking")
            _seed_account(conn, "acc_savings")

            # 1. Recognition Pattern match -> skipped even if >= $100
            e_pattern = _insert_entry(
                conn,
                plaid_tx_id="tx_pattern",
                status="posted",
                amount=Decimal("250.00"),
                confidence="LOW",
                classified_by="pattern",
                category="housing/rent",
                pattern_ref="rent-pattern",
            )

            # 2. Unmatched posted with HIGH confidence and |amount| < $100 -> skipped silently
            e_silent_high = _insert_entry(
                conn,
                plaid_tx_id="tx_silent_high",
                status="posted",
                amount=Decimal("42.50"),
                confidence="HIGH",
            )

            # 3. Unmatched posted with VERY_HIGH confidence and |amount| < $100 -> skipped silently
            e_silent_vhigh = _insert_entry(
                conn,
                plaid_tx_id="tx_silent_vhigh",
                status="posted",
                amount=Decimal("99.99"),
                confidence="VERY_HIGH",
            )

            # 4. Unmatched posted with HIGH confidence but |amount| >= $100 -> opens Inquiry
            e_large_posted = _insert_entry(
                conn,
                plaid_tx_id="tx_large_posted",
                status="posted",
                amount=Decimal("100.00"),
                confidence="HIGH",
            )

            # 5. Unmatched posted with MEDIUM confidence and small amount -> opens Inquiry
            e_low_conf = _insert_entry(
                conn,
                plaid_tx_id="tx_low_conf",
                status="posted",
                amount=Decimal("18.00"),
                confidence="MEDIUM",
            )

            # 6. Routine Pending Hold < $250 -> waits (skipped)
            e_small_hold = _insert_entry(
                conn,
                plaid_tx_id="tx_small_hold",
                status="pending",
                amount=Decimal("249.99"),
                confidence="LOW",
            )

            # 7. Large Pending Hold >= $250 -> opens Inquiry immediately
            e_large_hold = _insert_entry(
                conn,
                plaid_tx_id="tx_large_hold",
                status="pending",
                amount=Decimal("250.00"),
                confidence="HIGH",
            )

            # 8. Bare removed Pending Hold -> skipped silently
            e_removed_bare = _insert_entry(
                conn,
                plaid_tx_id="tx_removed_bare",
                status="removed",
                amount=Decimal("40.00"),
                confidence="LOW",
            )

            # 9. Removed Pending Hold WITH user Annotation -> opens Inquiry
            e_removed_ctx = _insert_entry(
                conn,
                plaid_tx_id="tx_removed_ctx",
                status="removed",
                amount=Decimal("45.00"),
                confidence="LOW",
            )
            conn.execute(
                "INSERT INTO entry_annotations (entry_id, body) VALUES (%s, %s)",
                (e_removed_ctx, "Waiting on hotel deposit release"),
            )

            # 10. Auto-matched Internal Transfer legs -> skipped even if >= $100 & LOW confidence
            e_xfer_out = _insert_entry(
                conn,
                plaid_tx_id="tx_xfer_out",
                account_id="acc_checking",
                status="posted",
                amount=Decimal("500.00"),
                confidence="LOW",
            )
            e_xfer_in = _insert_entry(
                conn,
                plaid_tx_id="tx_xfer_in",
                account_id="acc_savings",
                status="posted",
                amount=Decimal("-500.00"),
                confidence="LOW",
            )
            conn.execute(
                """
                INSERT INTO internal_transfers (out_entry_id, in_entry_id, match_method, status)
                VALUES (%s, %s, 'mask_and_auth', 'auto_matched')
                """,
                (e_xfer_out, e_xfer_in),
            )

            # 11. Superseded hold -> skipped
            e_superseded = _insert_entry(
                conn,
                plaid_tx_id="tx_superseded",
                status="superseded",
                amount=Decimal("400.00"),
                confidence="LOW",
            )

    rules = RulesConfig()
    result = evaluate_inquiry_triggers(isolated_pg_db.admin_dsn, rules)

    opened_by_entry = {d.entry_id: d.kind for d in result.opened}
    assert opened_by_entry == {
        e_large_posted: "unmatched_posted_transaction",
        e_low_conf: "unmatched_posted_transaction",
        e_large_hold: "large_pending_hold",
        e_removed_ctx: "removed_hold_with_context",
    }

    skipped_ids = {d.entry_id for d in result.skipped}
    assert {
        e_pattern,
        e_silent_high,
        e_silent_vhigh,
        e_small_hold,
        e_removed_bare,
        e_xfer_out,
        e_xfer_in,
        e_superseded,
    }.issubset(skipped_ids)

    # Idempotency: running a second time opens ZERO new inquiries and reports all 4 as existing
    result2 = evaluate_inquiry_triggers(isolated_pg_db.admin_dsn, rules)
    assert result2.opened == ()
    existing_by_entry = {d.entry_id: d.kind for d in result2.existing}
    assert existing_by_entry == opened_by_entry

    with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
        count = conn.execute("SELECT COUNT(*) FROM inquiries WHERE status = 'open'").fetchone()[0]
        assert count == 4


def test_inquiry_triggers_preserve_drift_and_transfer_candidates_and_cap_threads(
    isolated_pg_db: IsolatedDatabase,
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )

    with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
        with conn.transaction():
            _seed_account(conn, "acc_checking")

            # Pattern-matched entry that ALSO has an open ambiguous_hold_match inquiry from sync
            e_drift = _insert_entry(
                conn,
                plaid_tx_id="tx_drift",
                status="posted",
                amount=Decimal("65.00"),
                confidence="HIGH",
                classified_by="pattern",
                category="transport/fuel",
                pattern_ref="shell-gas",
            )
            conn.execute(
                """
                INSERT INTO inquiries (entry_id, kind, reason, status)
                VALUES (%s, 'ambiguous_hold_match', 'Out-of-tolerance hold drift', 'open')
                """,
                (e_drift,),
            )

            # Entry with an open transfer_candidate inquiry from sync
            e_weak_xfer = _insert_entry(
                conn,
                plaid_tx_id="tx_weak_xfer",
                status="posted",
                amount=Decimal("80.00"),
                confidence="HIGH",
            )
            conn.execute(
                """
                INSERT INTO inquiries (entry_id, kind, reason, status)
                VALUES (%s, 'transfer_candidate', 'Weak transfer candidate', 'open')
                """,
                (e_weak_xfer,),
            )

            # 4 new entries that exceed a custom $50 threshold to test max_threads_per_sync=2
            for idx in range(4):
                _insert_entry(
                    conn,
                    plaid_tx_id=f"tx_bulk_{idx}",
                    status="posted",
                    amount=Decimal("60.00"),
                    confidence="HIGH",
                )

    custom_rules = RulesConfig(
        inquiry_thresholds=InquiryThresholds(
            unmatched_posted_amount=Decimal("50.00"),
            large_pending_hold_amount=Decimal("200.00"),
            max_threads_per_sync=2,
        )
    )
    result = evaluate_inquiry_triggers(isolated_pg_db.admin_dsn, custom_rules)

    assert len(result.opened) == 4
    assert len(result.threads_to_post) == 2
    assert result.overflow_count == 2

    # Preserved existing sync inquiries for drift & weak transfer candidate
    existing_pairs = {(d.entry_id, d.kind) for d in result.existing}
    assert (e_drift, "ambiguous_hold_match") in existing_pairs
    assert (e_weak_xfer, "transfer_candidate") in existing_pairs
