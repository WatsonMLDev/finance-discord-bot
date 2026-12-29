"""Integration tests for host Plaid sync, hold reconciliation, and transfer pairing."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import threading
from typing import Any

import psycopg
import pytest

from finance_bot.db.migrations import apply_migrations
from finance_bot.plaid.client import FakePlaidClient, HttpPlaidClient, PlaidApiError
from finance_bot.plaid.sync import sync_plaid_item


def _make_account(
    account_id: str,
    *,
    name: str = "Virtual Wallet Checking",
    official_name: str | None = "PNC Virtual Wallet Spend",
    mask: str | None = "1234",
    acc_type: str = "depository",
    subtype: str | None = "checking",
    current: float = 2500.00,
    available: float | None = 2450.00,
    currency: str = "USD",
) -> dict[str, Any]:
    return {
        "account_id": account_id,
        "name": name,
        "official_name": official_name,
        "mask": mask,
        "type": acc_type,
        "subtype": subtype,
        "balances": {
            "current": current,
            "available": available,
            "iso_currency_code": currency,
        },
    }


def _make_tx(
    tx_id: str,
    *,
    account_id: str = "acc_checking",
    amount: float = 42.50,
    pending: bool = False,
    tx_date: str = "2026-03-10",
    authorized_date: str | None = "2026-03-09",
    authorized_datetime: str | None = None,
    tx_datetime: str | None = None,
    name: str = "Trader Joe's",
    original_description: str | None = "TRADER JOE S #123 PITTSBURGH PA",
    merchant_name: str | None = "Trader Joe's",
    pending_transaction_id: str | None = None,
    pfc_primary: str = "FOOD_AND_DRINK",
    pfc_detailed: str = "FOOD_AND_DRINK_GROCERIES",
    pfc_confidence: str = "VERY_HIGH",
    payment_channel: str = "in store",
    transaction_code: str | None = "purchase",
    counterparties: list[dict[str, Any]] | None = None,
    currency: str = "USD",
) -> dict[str, Any]:
    return {
        "transaction_id": tx_id,
        "account_id": account_id,
        "amount": amount,
        "iso_currency_code": currency,
        "pending": pending,
        "pending_transaction_id": pending_transaction_id,
        "date": tx_date,
        "authorized_date": authorized_date,
        "authorized_datetime": authorized_datetime,
        "datetime": tx_datetime,
        "name": name,
        "original_description": original_description,
        "merchant_name": merchant_name,
        "personal_finance_category": {
            "primary": pfc_primary,
            "detailed": pfc_detailed,
            "confidence_level": pfc_confidence,
        },
        "payment_channel": payment_channel,
        "transaction_code": transaction_code,
        "counterparties": counterparties,
    }


def test_sync_upserts_all_accounts_first_and_commits_single_batch_atomically(
    isolated_pg_db,
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )

    consent_exp = "2027-01-15T00:00:00Z"
    client = FakePlaidClient(
        accounts_response={
            "accounts": [
                _make_account("acc_checking", name="Checking", mask="1234", current=1500.25),
                _make_account(
                    "acc_savings",
                    name="Emergency Savings",
                    mask="5678",
                    subtype="savings",
                    current=10000.00,
                    available=10000.00,
                ),
            ],
            "item": {
                "item_id": "item_pnc_1",
                "institution_id": "ins_109508",
                "consent_expiration_time": consent_exp,
            },
        },
        sync_pages=[
            {
                "added": [
                    _make_tx(
                        "tx_groceries_1",
                        account_id="acc_checking",
                        amount=64.12,
                        name="Trader Joes",
                        original_description="POS DEBIT TRADER JOES #123",
                        merchant_name="Trader Joe's",
                        counterparties=[{"name": "Trader Joe's", "type": "merchant"}],
                    )
                ],
                "modified": [],
                "removed": [],
                "next_cursor": "cursor_page_1",
                "has_more": False,
            }
        ],
    )

    result = sync_plaid_item(
        isolated_pg_db.admin_dsn,
        client,
        item_id="item_pnc_1",
        access_token="access-sandbox-fake-token",
        institution_name="PNC Bank",
    )

    assert result.accounts_synced == 2
    assert result.batches_committed == 1
    assert result.total_added == 1
    assert result.final_cursor == "cursor_page_1"

    # Verify Plaid client call order and options
    assert client.call_order == ["accounts_get", "transactions_sync"]
    assert len(client.transactions_sync_calls) == 1
    sync_call = client.transactions_sync_calls[0]
    assert sync_call["cursor"] is None
    assert sync_call["count"] == 500
    assert sync_call["include_original_description"] is True

    with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
        # Both accounts exist, including zero-transaction savings account
        accounts = conn.execute(
            """
            SELECT linked_account_id, name, mask, subtype, current_balance, available_balance
            FROM linked_accounts
            ORDER BY linked_account_id
            """
        ).fetchall()
        assert accounts == [
            ("acc_checking", "Checking", "1234", "checking", Decimal("1500.25"), Decimal("2450.00")),
            ("acc_savings", "Emergency Savings", "5678", "savings", Decimal("10000.00"), Decimal("10000.00")),
        ]

        # plaid_items cursor, institution, and consent metadata updated
        item_row = conn.execute(
            """
            SELECT item_id, institution_id, institution_name, cursor,
                   consent_expiration_time, last_successful_update
            FROM plaid_items
            WHERE item_id = 'item_pnc_1'
            """
        ).fetchone()
        assert item_row[0] == "item_pnc_1"
        assert item_row[1] == "ins_109508"
        assert item_row[2] == "PNC Bank"
        assert item_row[3] == "cursor_page_1"
        assert item_row[4] == datetime(2027, 1, 15, 0, 0, tzinfo=timezone.utc)
        assert item_row[5] is not None

        # sync_runs row recorded
        run_rows = conn.execute(
            "SELECT item_id, status, added_count, modified_count, removed_count FROM sync_runs"
        ).fetchall()
        assert run_rows == [("item_pnc_1", "succeeded", 1, 0, 0)]

        # ledger_entries row preserves immutable Plaid columns
        entry = conn.execute(
            """
            SELECT plaid_transaction_id, linked_account_id, status, amount, date,
                   original_description, plaid_name, merchant_name,
                   personal_finance_category_primary, personal_finance_category_detailed,
                   personal_finance_category_confidence, payment_channel, counterparties
            FROM ledger_entries
            WHERE plaid_transaction_id = 'tx_groceries_1'
            """
        ).fetchone()
        assert entry[0] == "tx_groceries_1"
        assert entry[1] == "acc_checking"
        assert entry[2] == "posted"
        assert entry[3] == Decimal("64.12")
        assert entry[4] == date(2026, 3, 10)
        assert entry[5] == "POS DEBIT TRADER JOES #123"
        assert entry[6] == "Trader Joes"
        assert entry[7] == "Trader Joe's"
        assert entry[8] == "FOOD_AND_DRINK"
        assert entry[9] == "FOOD_AND_DRINK_GROCERIES"
        assert entry[10] == "VERY_HIGH"
        assert entry[11] == "in store"
        assert entry[12] == [{"name": "Trader Joe's", "type": "merchant"}]


def test_sync_paginates_has_more_and_commits_cursor_atomically_per_batch(
    isolated_pg_db,
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )

    # First run: page 1 succeeds, page 2 raises a transient error.
    client_fail = FakePlaidClient(
        accounts_response={
            "accounts": [_make_account("acc_checking", mask="1234")],
            "item": {"item_id": "item_1"},
        },
        sync_pages=[
            {
                "added": [_make_tx("tx_p1", amount=10.00, tx_date="2026-03-01")],
                "modified": [],
                "removed": [],
                "next_cursor": "cursor_1",
                "has_more": True,
            },
            RuntimeError("Plaid transient 500"),
        ],
    )

    with pytest.raises(RuntimeError, match="Plaid transient 500"):
        sync_plaid_item(
            isolated_pg_db.admin_dsn,
            client_fail,
            item_id="item_1",
            access_token="tok_1",
        )

    # Page 1's entry and cursor MUST be committed, and page 2's failure logged
    with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
        assert (
            conn.execute("SELECT cursor FROM plaid_items WHERE item_id = 'item_1'").fetchone()[0]
            == "cursor_1"
        )
        assert (
            conn.execute("SELECT count(*) FROM ledger_entries WHERE plaid_transaction_id = 'tx_p1'").fetchone()[0]
            == 1
        )
        runs = conn.execute(
            "SELECT status, added_count, error_detail FROM sync_runs ORDER BY started_at"
        ).fetchall()
        assert len(runs) == 2
        assert runs[0] == ("succeeded", 1, None)
        assert runs[1][0] == "failed"
        assert "Plaid transient 500" in runs[1][2]

    # Resume sync: starts from persisted cursor_1 and completes page 2
    client_resume = FakePlaidClient(
        accounts_response={
            "accounts": [_make_account("acc_checking", mask="1234")],
            "item": {"item_id": "item_1"},
        },
        sync_pages=[
            {
                "added": [_make_tx("tx_p2", amount=20.00, tx_date="2026-03-02")],
                "modified": [],
                "removed": [],
                "next_cursor": "cursor_2",
                "has_more": False,
            }
        ],
    )

    res = sync_plaid_item(
        isolated_pg_db.admin_dsn,
        client_resume,
        item_id="item_1",
        access_token="tok_1",
    )
    assert client_resume.transactions_sync_calls[0]["cursor"] == "cursor_1"
    assert res.final_cursor == "cursor_2"
    assert res.batches_committed == 1

    with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
        assert (
            conn.execute("SELECT cursor FROM plaid_items WHERE item_id = 'item_1'").fetchone()[0]
            == "cursor_2"
        )
        ids = {
            r[0]
            for r in conn.execute("SELECT plaid_transaction_id FROM ledger_entries").fetchall()
        }
        assert ids == {"tx_p1", "tx_p2"}


def test_deterministic_hold_reconciliation_supersedes_and_reparents_context(
    isolated_pg_db,
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )

    accounts_resp = {
        "accounts": [_make_account("acc_checking", mask="1234")],
        "item": {"item_id": "item_1"},
    }

    # Batch 1: Pending Hold arrives
    client1 = FakePlaidClient(
        accounts_response=accounts_resp,
        sync_pages=[
            {
                "added": [
                    _make_tx(
                        "tx_hold_1",
                        pending=True,
                        amount=50.00,
                        tx_date="2026-03-10",
                        authorized_date="2026-03-10",
                        name="Bistro Verde",
                        original_description="TST* BISTRO VERDE PITTSBURGH",
                        merchant_name="Bistro Verde",
                    )
                ],
                "modified": [],
                "removed": [],
                "next_cursor": "c1",
                "has_more": False,
            }
        ],
    )
    sync_plaid_item(isolated_pg_db.admin_dsn, client1, item_id="item_1", access_token="tok")

    # Attach an Annotation, a Flag, and an Inquiry to the Pending Hold
    with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
        hold_entry_id = conn.execute(
            "SELECT entry_id FROM ledger_entries WHERE plaid_transaction_id = 'tx_hold_1'"
        ).fetchone()[0]
        ann_id = conn.execute(
            """
            INSERT INTO entry_annotations (entry_id, body, created_by)
            VALUES (%s, 'Team dinner, split later', 'user')
            RETURNING annotation_id
            """,
            (hold_entry_id,),
        ).fetchone()[0]
        flag_id = conn.execute(
            """
            INSERT INTO entry_flags (entry_id, flag_type, status, reason)
            VALUES (%s, 'reimbursable', 'active', 'Work dinner')
            RETURNING flag_id
            """,
            (hold_entry_id,),
        ).fetchone()[0]
        inq_id = conn.execute(
            """
            INSERT INTO inquiries (entry_id, kind, reason, status)
            VALUES (%s, 'large_pending_hold', 'Check if work expense', 'open')
            RETURNING inquiry_id
            """,
            (hold_entry_id,),
        ).fetchone()[0]
        conn.commit()

    # Batch 2: Posted Transaction arrives with pending_transaction_id = 'tx_hold_1',
    # AND Plaid simultaneously reports 'tx_hold_1' in removed.
    client2 = FakePlaidClient(
        accounts_response=accounts_resp,
        sync_pages=[
            {
                "added": [
                    _make_tx(
                        "tx_posted_1",
                        pending=False,
                        pending_transaction_id="tx_hold_1",
                        amount=60.00,
                        tx_date="2026-03-12",
                        authorized_date="2026-03-10",
                        name="Bistro Verde",
                        original_description="TST* BISTRO VERDE PITTSBURGH PA",
                        merchant_name="Bistro Verde",
                    )
                ],
                "modified": [],
                "removed": [{"transaction_id": "tx_hold_1"}],
                "next_cursor": "c2",
                "has_more": False,
            }
        ],
    )
    sync_plaid_item(isolated_pg_db.admin_dsn, client2, item_id="item_1", access_token="tok")

    with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
        posted_entry_id = conn.execute(
            "SELECT entry_id FROM ledger_entries WHERE plaid_transaction_id = 'tx_posted_1'"
        ).fetchone()[0]

        # Hold must be superseded (NOT overwritten to 'removed') and point to posted_entry_id
        hold_row = conn.execute(
            """
            SELECT status, superseded_by_entry_id, removed_at
            FROM ledger_entries
            WHERE entry_id = %s
            """,
            (hold_entry_id,),
        ).fetchone()
        assert hold_row == ("superseded", posted_entry_id, None)

        # Annotation, Flag, and Inquiry must all be re-parented to posted_entry_id
        assert (
            conn.execute(
                "SELECT entry_id FROM entry_annotations WHERE annotation_id = %s",
                (ann_id,),
            ).fetchone()[0]
            == posted_entry_id
        )
        assert (
            conn.execute(
                "SELECT entry_id FROM entry_flags WHERE flag_id = %s",
                (flag_id,),
            ).fetchone()[0]
            == posted_entry_id
        )
        assert (
            conn.execute(
                "SELECT entry_id FROM inquiries WHERE inquiry_id = %s",
                (inq_id,),
            ).fetchone()[0]
            == posted_entry_id
        )

        # No spurious 'removed_hold_with_context' inquiry opened
        inq_count = conn.execute("SELECT count(*) FROM inquiries").fetchone()[0]
        assert inq_count == 1

        # ledger_audit_log recorded the link_hold action
        audit_row = conn.execute(
            """
            SELECT entry_id, action, reason, before_snapshot, after_snapshot
            FROM ledger_audit_log
            WHERE action = 'link_hold'
            """
        ).fetchone()
        assert audit_row is not None
        assert audit_row[0] == posted_entry_id
        assert "pending_transaction_id" in audit_row[2]
        assert audit_row[3]["hold_entry_id"] == str(hold_entry_id)
        assert audit_row[4]["posted_entry_id"] == str(posted_entry_id)
        assert str(ann_id) in audit_row[4]["reparented_annotations"]
        assert str(flag_id) in audit_row[4]["reparented_flags"]
        assert str(inq_id) in audit_row[4]["reparented_inquiries"]


def test_fuzzy_hold_reconciliation_handles_tip_and_gas_drift_within_tolerance(
    isolated_pg_db,
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )

    accounts_resp = {
        "accounts": [_make_account("acc_checking", mask="1234")],
        "item": {"item_id": "item_1"},
    }

    # Batch 1: restaurant hold ($40) and gas station pre-auth hold ($100)
    client1 = FakePlaidClient(
        accounts_response=accounts_resp,
        sync_pages=[
            {
                "added": [
                    _make_tx(
                        "tx_tip_hold",
                        pending=True,
                        amount=40.00,
                        tx_date="2026-03-10",
                        authorized_date="2026-03-10",
                        name="Cafe Luna",
                        original_description="TST* CAFE LUNA PITTSBURGH",
                        merchant_name="Cafe Luna",
                        pfc_primary="FOOD_AND_DRINK",
                        pfc_detailed="FOOD_AND_DRINK_RESTAURANT",
                    ),
                    _make_tx(
                        "tx_gas_hold",
                        pending=True,
                        amount=100.00,
                        tx_date="2026-03-10",
                        authorized_date="2026-03-10",
                        name="Shell Oil",
                        original_description="SHELL OIL 574441234 PITTSBURGH",
                        merchant_name="Shell",
                        pfc_primary="TRANSPORTATION",
                        pfc_detailed="TRANSPORTATION_GAS",
                    ),
                ],
                "modified": [],
                "removed": [],
                "next_cursor": "c1",
                "has_more": False,
            }
        ],
    )
    sync_plaid_item(isolated_pg_db.admin_dsn, client1, item_id="item_1", access_token="tok")

    with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
        tip_hold_id = conn.execute(
            "SELECT entry_id FROM ledger_entries WHERE plaid_transaction_id = 'tx_tip_hold'"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO entry_annotations (entry_id, body) VALUES (%s, 'Lunch with Alex')",
            (tip_hold_id,),
        )
        conn.commit()

    # Batch 2: Posted transactions arrive with pending_transaction_id = None
    client2 = FakePlaidClient(
        accounts_response=accounts_resp,
        sync_pages=[
            {
                "added": [
                    _make_tx(
                        "tx_tip_posted",
                        pending=False,
                        pending_transaction_id=None,
                        amount=48.00,  # +20% tip (within +/-25%)
                        tx_date="2026-03-12",
                        authorized_date="2026-03-10",
                        name="Cafe Luna",
                        original_description="TST* CAFE LUNA PITTSBURGH PA",
                        merchant_name="Cafe Luna",
                        pfc_primary="FOOD_AND_DRINK",
                        pfc_detailed="FOOD_AND_DRINK_RESTAURANT",
                    ),
                    _make_tx(
                        "tx_gas_posted",
                        pending=False,
                        pending_transaction_id=None,
                        amount=46.25,  # $53.75 diff (within $150 gas tolerance)
                        tx_date="2026-03-12",
                        authorized_date="2026-03-10",
                        name="Shell Oil",
                        original_description="SHELL OIL 574441234",
                        merchant_name="Shell",
                        pfc_primary="TRANSPORTATION",
                        pfc_detailed="TRANSPORTATION_GAS",
                    ),
                ],
                "modified": [],
                "removed": [],
                "next_cursor": "c2",
                "has_more": False,
            }
        ],
    )
    sync_plaid_item(isolated_pg_db.admin_dsn, client2, item_id="item_1", access_token="tok")

    with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
        tip_posted_id = conn.execute(
            "SELECT entry_id FROM ledger_entries WHERE plaid_transaction_id = 'tx_tip_posted'"
        ).fetchone()[0]
        gas_posted_id = conn.execute(
            "SELECT entry_id FROM ledger_entries WHERE plaid_transaction_id = 'tx_gas_posted'"
        ).fetchone()[0]

        tip_hold = conn.execute(
            "SELECT status, superseded_by_entry_id FROM ledger_entries WHERE plaid_transaction_id = 'tx_tip_hold'"
        ).fetchone()
        gas_hold = conn.execute(
            "SELECT status, superseded_by_entry_id FROM ledger_entries WHERE plaid_transaction_id = 'tx_gas_hold'"
        ).fetchone()
        assert tip_hold == ("superseded", tip_posted_id)
        assert gas_hold == ("superseded", gas_posted_id)

        # Annotation on tip hold was re-parented to tip_posted_id
        ann_entry_id = conn.execute(
            "SELECT entry_id FROM entry_annotations WHERE body = 'Lunch with Alex'"
        ).fetchone()[0]
        assert ann_entry_id == tip_posted_id

        # No inquiries opened for clean fuzzy matches
        assert conn.execute("SELECT count(*) FROM inquiries").fetchone()[0] == 0


def test_fuzzy_hold_out_of_tolerance_and_ambiguous_candidates_open_inquiries(
    isolated_pg_db,
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )

    accounts_resp = {
        "accounts": [_make_account("acc_checking", mask="1234")],
        "item": {"item_id": "item_1"},
    }

    # Batch 1:
    # - One hold that will have out-of-tolerance drift ($20 -> $80 at non-gas merchant)
    # - Two identical holds at the same coffee shop (ambiguous candidates)
    client1 = FakePlaidClient(
        accounts_response=accounts_resp,
        sync_pages=[
            {
                "added": [
                    _make_tx(
                        "tx_drift_hold",
                        pending=True,
                        amount=20.00,
                        tx_date="2026-03-10",
                        authorized_date="2026-03-10",
                        name="Corner Market",
                        original_description="CORNER MARKET #4",
                        merchant_name="Corner Market",
                        pfc_primary="FOOD_AND_DRINK",
                        pfc_detailed="FOOD_AND_DRINK_GROCERIES",
                    ),
                    _make_tx(
                        "tx_ambig_hold_a",
                        pending=True,
                        amount=15.00,
                        tx_date="2026-03-10",
                        authorized_date="2026-03-10",
                        name="Blue Bottle Coffee",
                        original_description="SQ *BLUE BOTTLE COFFEE",
                        merchant_name="Blue Bottle Coffee",
                    ),
                    _make_tx(
                        "tx_ambig_hold_b",
                        pending=True,
                        amount=15.00,
                        tx_date="2026-03-10",
                        authorized_date="2026-03-10",
                        name="Blue Bottle Coffee",
                        original_description="SQ *BLUE BOTTLE COFFEE",
                        merchant_name="Blue Bottle Coffee",
                    ),
                ],
                "modified": [],
                "removed": [],
                "next_cursor": "c1",
                "has_more": False,
            }
        ],
    )
    sync_plaid_item(isolated_pg_db.admin_dsn, client1, item_id="item_1", access_token="tok")

    # Batch 2: Posted transactions with pending_transaction_id = None
    client2 = FakePlaidClient(
        accounts_response=accounts_resp,
        sync_pages=[
            {
                "added": [
                    _make_tx(
                        "tx_drift_posted",
                        pending=False,
                        pending_transaction_id=None,
                        amount=80.00,  # +300% drift (out of +/-25% tolerance)
                        tx_date="2026-03-11",
                        authorized_date="2026-03-10",
                        name="Corner Market",
                        original_description="CORNER MARKET #4 PITTSBURGH",
                        merchant_name="Corner Market",
                        pfc_primary="FOOD_AND_DRINK",
                        pfc_detailed="FOOD_AND_DRINK_GROCERIES",
                    ),
                    _make_tx(
                        "tx_ambig_posted",
                        pending=False,
                        pending_transaction_id=None,
                        amount=15.00,
                        tx_date="2026-03-11",
                        authorized_date="2026-03-10",
                        name="Blue Bottle Coffee",
                        original_description="SQ *BLUE BOTTLE COFFEE",
                        merchant_name="Blue Bottle Coffee",
                    ),
                ],
                "modified": [],
                "removed": [],
                "next_cursor": "c2",
                "has_more": False,
            }
        ],
    )
    sync_plaid_item(isolated_pg_db.admin_dsn, client2, item_id="item_1", access_token="tok")

    with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
        # All three holds MUST remain pending (not superseded)
        statuses = dict(
            conn.execute(
                """
                SELECT plaid_transaction_id, status
                FROM ledger_entries
                WHERE plaid_transaction_id IN ('tx_drift_hold', 'tx_ambig_hold_a', 'tx_ambig_hold_b')
                """
            ).fetchall()
        )
        assert statuses == {
            "tx_drift_hold": "pending",
            "tx_ambig_hold_a": "pending",
            "tx_ambig_hold_b": "pending",
        }

        # Two open inquiries: one for out-of-tolerance drift, one for ambiguous candidates
        drift_posted_id = conn.execute(
            "SELECT entry_id FROM ledger_entries WHERE plaid_transaction_id = 'tx_drift_posted'"
        ).fetchone()[0]
        ambig_posted_id = conn.execute(
            "SELECT entry_id FROM ledger_entries WHERE plaid_transaction_id = 'tx_ambig_posted'"
        ).fetchone()[0]

        inquiries = conn.execute(
            "SELECT entry_id, kind, status FROM inquiries ORDER BY created_at"
        ).fetchall()
        inq_by_entry = {row[0]: (row[1], row[2]) for row in inquiries}
        assert inq_by_entry[drift_posted_id] == ("hold_drift_out_of_tolerance", "open")
        assert inq_by_entry[ambig_posted_id] == ("hold_reconciliation_ambiguous", "open")


def test_removed_pending_holds_silent_when_bare_and_inquire_when_carrying_context(
    isolated_pg_db,
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )

    accounts_resp = {
        "accounts": [_make_account("acc_checking", mask="1234")],
        "item": {"item_id": "item_1"},
    }

    # Batch 1: 4 Pending Holds arrive
    client1 = FakePlaidClient(
        accounts_response=accounts_resp,
        sync_pages=[
            {
                "added": [
                    _make_tx("tx_bare_hold", pending=True, amount=1.00, name="Gas Auth"),
                    _make_tx("tx_annotated_hold", pending=True, amount=75.00, name="Hotel Auth"),
                    _make_tx("tx_flagged_hold", pending=True, amount=120.00, name="Rental Car"),
                    _make_tx("tx_inquired_hold", pending=True, amount=300.00, name="Airline Hold"),
                ],
                "modified": [],
                "removed": [],
                "next_cursor": "c1",
                "has_more": False,
            }
        ],
    )
    sync_plaid_item(isolated_pg_db.admin_dsn, client1, item_id="item_1", access_token="tok")

    with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
        ids = dict(
            conn.execute(
                "SELECT plaid_transaction_id, entry_id FROM ledger_entries"
            ).fetchall()
        )
        conn.execute(
            "INSERT INTO entry_annotations (entry_id, body) VALUES (%s, 'Deposit for weekend')",
            (ids["tx_annotated_hold"],),
        )
        conn.execute(
            "INSERT INTO entry_flags (entry_id, flag_type, status) VALUES (%s, 'dispute', 'active')",
            (ids["tx_flagged_hold"],),
        )
        existing_inq_id = conn.execute(
            """
            INSERT INTO inquiries (entry_id, kind, reason, status)
            VALUES (%s, 'large_pending_hold', 'Large hold > $250', 'open')
            RETURNING inquiry_id
            """,
            (ids["tx_inquired_hold"],),
        ).fetchone()[0]
        conn.commit()

    # Batch 2: All 4 holds disappear via Plaid removed without settling
    client2 = FakePlaidClient(
        accounts_response=accounts_resp,
        sync_pages=[
            {
                "added": [],
                "modified": [],
                "removed": [
                    {"transaction_id": "tx_bare_hold"},
                    {"transaction_id": "tx_annotated_hold"},
                    {"transaction_id": "tx_flagged_hold"},
                    {"transaction_id": "tx_inquired_hold"},
                ],
                "next_cursor": "c2",
                "has_more": False,
            }
        ],
    )
    sync_plaid_item(isolated_pg_db.admin_dsn, client2, item_id="item_1", access_token="tok")

    with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
        rows = conn.execute(
            "SELECT plaid_transaction_id, status, removed_at FROM ledger_entries"
        ).fetchall()
        for plaid_id, status, removed_at in rows:
            assert status == "removed", f"{plaid_id} should be removed"
            assert removed_at is not None, f"{plaid_id} should have removed_at set"

        # Bare hold has NO inquiry
        assert (
            conn.execute(
                "SELECT count(*) FROM inquiries WHERE entry_id = %s",
                (ids["tx_bare_hold"],),
            ).fetchone()[0]
            == 0
        )

        # Annotated and flagged holds each opened an inquiry
        for tx_key in ("tx_annotated_hold", "tx_flagged_hold"):
            inq = conn.execute(
                "SELECT kind, status FROM inquiries WHERE entry_id = %s",
                (ids[tx_key],),
            ).fetchone()
            assert inq == ("removed_hold_with_context", "open")

        # Hold with existing open inquiry keeps it open
        kept = conn.execute(
            "SELECT inquiry_id, status FROM inquiries WHERE entry_id = %s AND status = 'open'",
            (ids["tx_inquired_hold"],),
        ).fetchall()
        assert any(r[0] == existing_inq_id and r[1] == "open" for r in kept)


def test_internal_transfer_auto_pairing_strong_signals_and_weak_candidate_inquiry(
    isolated_pg_db,
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )

    accounts_resp = {
        "accounts": [
            _make_account("acc_checking", name="Checking", mask="1234", subtype="checking"),
            _make_account("acc_savings", name="Savings", mask="5678", subtype="savings"),
            _make_account(
                "acc_credit",
                name="Sapphire",
                mask="9012",
                acc_type="credit",
                subtype="credit card",
            ),
        ],
        "item": {"item_id": "item_1"},
    }

    client = FakePlaidClient(
        accounts_response=accounts_resp,
        sync_pages=[
            {
                "added": [
                    # Pair 1: mask_and_auth (checking -> savings, $500, same auth_dt + XXXXX5678)
                    _make_tx(
                        "tx_t1_out",
                        account_id="acc_checking",
                        amount=500.00,
                        tx_date="2026-03-10",
                        authorized_datetime="2026-03-10T14:30:00Z",
                        name="Online Transfer To XXXXX5678",
                        original_description="ONLINE TRANSFER TO XXXXX5678",
                        merchant_name=None,
                    ),
                    _make_tx(
                        "tx_t1_in",
                        account_id="acc_savings",
                        amount=-500.00,
                        tx_date="2026-03-10",
                        authorized_datetime="2026-03-10T14:30:00Z",
                        name="Online Transfer From XXXXX1234",
                        original_description="ONLINE TRANSFER FROM XXXXX1234",
                        merchant_name=None,
                    ),
                    # Pair 2: mask_only (checking -> credit card, $250, 2 days apart, XXXXX9012)
                    _make_tx(
                        "tx_t2_out",
                        account_id="acc_checking",
                        amount=250.00,
                        tx_date="2026-03-10",
                        authorized_datetime=None,
                        name="Card Payment XXXXX9012",
                        original_description="AUTOPAY CREDIT CARD XXXXX9012",
                        merchant_name=None,
                    ),
                    _make_tx(
                        "tx_t2_in",
                        account_id="acc_credit",
                        amount=-250.00,
                        tx_date="2026-03-12",
                        authorized_datetime=None,
                        name="Payment Thank You",
                        original_description="PAYMENT THANK YOU - WEB",
                        merchant_name=None,
                    ),
                    # Pair 3: auth_datetime only (savings -> checking, $125, exact auth_dt, no mask)
                    _make_tx(
                        "tx_t3_out",
                        account_id="acc_savings",
                        amount=125.00,
                        tx_date="2026-03-14",
                        authorized_datetime="2026-03-14T09:15:00Z",
                        name="Transfer Out",
                        original_description="ACH TRANSFER OUT",
                        merchant_name=None,
                    ),
                    _make_tx(
                        "tx_t3_in",
                        account_id="acc_checking",
                        amount=-125.00,
                        tx_date="2026-03-14",
                        authorized_datetime="2026-03-14T09:15:00Z",
                        name="Transfer In",
                        original_description="ACH TRANSFER IN",
                        merchant_name=None,
                    ),
                    # Pair 4: weak candidate (opposite sign, 1 day apart, distinct accounts, no mask/auth_dt)
                    _make_tx(
                        "tx_weak_out",
                        account_id="acc_checking",
                        amount=333.33,
                        tx_date="2026-03-15",
                        authorized_datetime=None,
                        name="External Transfer",
                        original_description="ACH DEBIT TRANSFER",
                        merchant_name=None,
                    ),
                    _make_tx(
                        "tx_weak_in",
                        account_id="acc_savings",
                        amount=-333.33,
                        tx_date="2026-03-16",
                        authorized_datetime=None,
                        name="Deposit",
                        original_description="ACH CREDIT DEPOSIT",
                        merchant_name=None,
                    ),
                    # Non-match: > 3 days apart (5 days)
                    _make_tx(
                        "tx_far_out",
                        account_id="acc_checking",
                        amount=77.77,
                        tx_date="2026-03-01",
                        name="Transfer XXXXX5678",
                        original_description="TRANSFER XXXXX5678",
                        merchant_name=None,
                    ),
                    _make_tx(
                        "tx_far_in",
                        account_id="acc_savings",
                        amount=-77.77,
                        tx_date="2026-03-06",
                        name="Transfer XXXXX1234",
                        original_description="TRANSFER XXXXX1234",
                        merchant_name=None,
                    ),
                    # Non-match: same account refund
                    _make_tx(
                        "tx_same_acc_out",
                        account_id="acc_checking",
                        amount=45.00,
                        tx_date="2026-03-18",
                        authorized_datetime="2026-03-18T12:00:00Z",
                        name="Store Purchase",
                        original_description="STORE PURCHASE",
                    ),
                    _make_tx(
                        "tx_same_acc_in",
                        account_id="acc_checking",
                        amount=-45.00,
                        tx_date="2026-03-18",
                        authorized_datetime="2026-03-18T12:00:00Z",
                        name="Store Refund",
                        original_description="STORE REFUND",
                    ),
                ],
                "modified": [],
                "removed": [],
                "next_cursor": "c1",
                "has_more": False,
            }
        ],
    )

    sync_plaid_item(isolated_pg_db.admin_dsn, client, item_id="item_1", access_token="tok")

    with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
        ids = dict(
            conn.execute(
                "SELECT plaid_transaction_id, entry_id FROM ledger_entries"
            ).fetchall()
        )

        transfers = conn.execute(
            """
            SELECT out_entry_id, in_entry_id, match_method, status
            FROM internal_transfers
            """
        ).fetchall()
        transfer_map = {(r[0], r[1]): (r[2], r[3]) for r in transfers}

        # Exactly 3 strong pairs auto-matched
        assert len(transfers) == 3
        assert transfer_map[(ids["tx_t1_out"], ids["tx_t1_in"])] == ("mask_and_auth", "auto_matched")
        assert transfer_map[(ids["tx_t2_out"], ids["tx_t2_in"])] == ("mask_only", "auto_matched")
        assert transfer_map[(ids["tx_t3_out"], ids["tx_t3_in"])] == ("auth_datetime", "auto_matched")

        # Weak candidate MUST NOT be auto-matched in internal_transfers
        assert (ids["tx_weak_out"], ids["tx_weak_in"]) not in transfer_map

        # Weak candidate MUST open an Inquiry instead
        inquiries = conn.execute(
            "SELECT entry_id, kind, status FROM inquiries"
        ).fetchall()
        assert inquiries == [(ids["tx_weak_out"], "transfer_candidate", "open")]

        # Audit log recorded the 3 auto-paired transfers
        audit_count = conn.execute(
            "SELECT count(*) FROM ledger_audit_log WHERE action = 'pair_transfer'"
        ).fetchone()[0]
        assert audit_count == 3


def test_http_plaid_client_sends_expected_paths_and_options() -> None:
    recorded_requests: list[tuple[str, dict[str, Any]]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            recorded_requests.append((self.path, payload))

            if self.path == "/accounts/get":
                body = {"accounts": [], "item": {"item_id": "item_http"}}
                status = 200
            elif self.path == "/transactions/sync":
                body = {
                    "added": [],
                    "modified": [],
                    "removed": [],
                    "next_cursor": "cur_next",
                    "has_more": False,
                }
                status = 200
            else:
                body = {"error_code": "INVALID_REQUEST"}
                status = 400

            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        client = HttpPlaidClient(
            client_id="cid_test",
            secret="sec_test",
            base_url=f"http://127.0.0.1:{port}",
        )
        acc_resp = client.accounts_get("tok_abc")
        assert acc_resp["item"]["item_id"] == "item_http"

        sync_resp = client.transactions_sync(
            "tok_abc",
            cursor="cur_prev",
            count=500,
            include_original_description=True,
        )
        assert sync_resp["next_cursor"] == "cur_next"

        assert recorded_requests[0] == (
            "/accounts/get",
            {"client_id": "cid_test", "secret": "sec_test", "access_token": "tok_abc"},
        )
        assert recorded_requests[1] == (
            "/transactions/sync",
            {
                "client_id": "cid_test",
                "secret": "sec_test",
                "access_token": "tok_abc",
                "cursor": "cur_prev",
                "count": 500,
                "options": {"include_original_description": True},
            },
        )

        with pytest.raises(PlaidApiError) as exc_info:
            client._post("/unknown", {})
        assert exc_info.value.status_code == 400
    finally:
        server.shutdown()
        server.server_close()






