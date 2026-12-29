"""Integration tests for Postgres schema migrations, constraints, and RO role."""

from __future__ import annotations

import psycopg
import pytest

from finance_bot.db.migrations import apply_migrations
from tests.conftest import IsolatedDatabase

EXPECTED_TABLES = {
    "schema_migrations",
    "plaid_items",
    "sync_runs",
    "linked_accounts",
    "ledger_entries",
    "ledger_audit_log",
    "entry_annotations",
    "entry_flags",
    "inquiries",
    "internal_transfers",
    "vault_state",
    "vault_conflict_proposals",
    "agent_sessions",
    "agent_turns",
}


def test_apply_migrations_creates_all_tables_and_is_idempotent(
    isolated_pg_db: IsolatedDatabase,
) -> None:
    first = apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    assert len(first) >= 2

    # Re-running migrations is a safe no-op
    second = apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    assert second == []

    with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
        rows = conn.execute(
            """
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema = 'public' AND table_type = 'BASE TABLE'
            """
        ).fetchall()
        actual_tables = {r[0] for r in rows}
        assert EXPECTED_TABLES.issubset(actual_tables)

        # Single-row vault_state initialized at rev 0
        rev = conn.execute("SELECT rev FROM vault_state WHERE id = 1").fetchone()
        assert rev == (0,)


def test_ledger_entries_schema_constraints_and_trigram_indexes(
    isolated_pg_db: IsolatedDatabase,
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )

    with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
        conn.execute(
            "INSERT INTO plaid_items (item_id, cursor) VALUES ('item-1', 'secret-cursor-xyz')"
        )
        conn.execute(
            """
            INSERT INTO linked_accounts (
                linked_account_id, item_id, name, mask, type, subtype,
                current_balance, available_balance, iso_currency_code
            ) VALUES (
                'acct-1', 'item-1', 'Checking', '1234', 'depository', 'checking',
                1500.00, 1450.00, 'USD'
            )
            """
        )

        # Insert Pending Hold with raw Plaid columns including original_description
        hold_id = conn.execute(
            """
            INSERT INTO ledger_entries (
                plaid_transaction_id, linked_account_id, status, amount,
                iso_currency_code, date, original_description, plaid_name,
                merchant_name, personal_finance_category_primary,
                personal_finance_category_detailed, personal_finance_category_confidence,
                payment_channel, transaction_code, counterparties, raw_payload
            ) VALUES (
                'plaid-tx-hold-1', 'acct-1', 'pending', 42.50,
                'USD', '2026-03-01', 'POS DEBIT ACME COFFEE #042', 'Acme Coffee',
                'Acme Coffee Roasters', 'FOOD_AND_DRINK',
                'FOOD_AND_DRINK_COFFEE', 'HIGH',
                'in store', 'purchase', '[{"name": "Acme Coffee"}]'::jsonb,
                '{"transaction_id": "plaid-tx-hold-1"}'::jsonb
            )
            RETURNING entry_id
            """
        ).fetchone()[0]

        # Insert Posted Transaction superseding the hold
        posted_id = conn.execute(
            """
            INSERT INTO ledger_entries (
                plaid_transaction_id, linked_account_id, status, amount,
                iso_currency_code, date, original_description, plaid_name,
                category, merchant_display, classified_by, pattern_ref, classified_at
            ) VALUES (
                'plaid-tx-posted-1', 'acct-1', 'posted', 45.00,
                'USD', '2026-03-02', 'POS DEBIT ACME COFFEE #042', 'Acme Coffee',
                'food/coffee', 'Acme Coffee', 'pattern', 'acme-coffee-roasters', now()
            )
            RETURNING entry_id
            """
        ).fetchone()[0]

        conn.execute(
            """
            UPDATE ledger_entries
            SET status = 'superseded', superseded_by_entry_id = %s
            WHERE entry_id = %s
            """,
            (posted_id, hold_id),
        )
        conn.commit()

        # Unique plaid_transaction_id enforced
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute(
                """
                INSERT INTO ledger_entries (
                    plaid_transaction_id, linked_account_id, status, amount, date
                ) VALUES ('plaid-tx-posted-1', 'acct-1', 'posted', 10.00, '2026-03-02')
                """
            )
        conn.rollback()

        # Invalid status rejected
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                """
                INSERT INTO ledger_entries (
                    plaid_transaction_id, linked_account_id, status, amount, date
                ) VALUES ('plaid-tx-bad-status', 'acct-1', 'cancelled', 10.00, '2026-03-02')
                """
            )
        conn.rollback()

        # Open text flag_type allowed (including custom types)
        conn.execute(
            """
            INSERT INTO entry_flags (entry_id, flag_type, status, reason)
            VALUES (%s, 'custom-tax-review', 'active', 'Check with CPA')
            """,
            (posted_id,),
        )
        conn.commit()

        # Trigram GIN indexes exist on original_description, plaid_name, merchant_name
        index_defs = conn.execute(
            """
            SELECT indexdef
            FROM pg_indexes
            WHERE schemaname = 'public' AND tablename = 'ledger_entries'
            """
        ).fetchall()
        combined = "\n".join(r[0] for r in index_defs)
        assert "gin_trgm_ops" in combined
        assert "original_description" in combined
        assert "plaid_name" in combined
        assert "merchant_name" in combined


def test_readonly_role_permissions_and_non_secret_sync_status_view(
    isolated_pg_db: IsolatedDatabase,
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )

    with psycopg.connect(isolated_pg_db.admin_dsn) as admin_conn:
        admin_conn.execute(
            """
            INSERT INTO plaid_items (item_id, institution_name, cursor, status)
            VALUES ('item-1', 'Example Bank', 'opaque-secret-cursor-123', 'active')
            """
        )
        admin_conn.execute(
            """
            INSERT INTO sync_runs (item_id, status, added_count)
            VALUES ('item-1', 'succeeded', 3)
            """
        )
        admin_conn.execute(
            """
            INSERT INTO linked_accounts (linked_account_id, item_id, name, mask, type)
            VALUES ('acct-1', 'item-1', 'Checking', '4321', 'depository')
            """
        )
        admin_conn.commit()

    with psycopg.connect(isolated_pg_db.ro_dsn) as ro_conn:
        # Allowed SELECTs on ledger tables, sync_runs, and non-secret plaid_sync_status view
        acct = ro_conn.execute("SELECT name, mask FROM linked_accounts").fetchone()
        assert acct == ("Checking", "4321")

        sync_run = ro_conn.execute("SELECT item_id, added_count FROM sync_runs").fetchone()
        assert sync_run == ("item-1", 3)

        status_row = ro_conn.execute(
            "SELECT item_id, institution_name, status FROM plaid_sync_status"
        ).fetchone()
        assert status_row == ("item-1", "Example Bank", "active")

        # View must NOT expose cursor column
        view_cols = {
            r[0]
            for r in ro_conn.execute(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'plaid_sync_status'
                """
            ).fetchall()
        }
        assert "cursor" not in view_cols

        # Direct SELECT on plaid_items (which contains opaque cursor) MUST be denied
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            ro_conn.execute("SELECT cursor FROM plaid_items")
        ro_conn.rollback()

        # Writes MUST be denied
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            ro_conn.execute(
                """
                INSERT INTO linked_accounts (linked_account_id, item_id, name, type)
                VALUES ('acct-2', 'item-1', 'Rogue', 'depository')
                """
            )
        ro_conn.rollback()

        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            ro_conn.execute("DELETE FROM linked_accounts")
        ro_conn.rollback()
