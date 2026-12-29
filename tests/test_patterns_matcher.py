"""Tests for Recognition Pattern parsing, matching, precedence, and ledger application."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import shutil

import psycopg
from psycopg.rows import dict_row
import pytest

from finance_bot.db.migrations import apply_migrations
from finance_bot.patterns import (
    PatternMatchSpec,
    RecognitionPattern,
    TextPredicate,
    apply_patterns_to_ledger,
    load_pattern_file,
    load_patterns,
    match_entry,
    render_pattern_markdown,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_VAULT = REPO_ROOT / "examples" / "vault"


def _seed_accounts(admin_dsn: str) -> None:
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(
            """
            INSERT INTO plaid_items (item_id, institution_name)
            VALUES ('item_1', 'Example Bank')
            ON CONFLICT DO NOTHING
            """
        )
        conn.execute(
            """
            INSERT INTO linked_accounts (linked_account_id, item_id, name, mask, type, subtype)
            VALUES
                ('acc_chk', 'item_1', 'Checking', '1234', 'depository', 'checking'),
                ('acc_cc', 'item_1', 'Credit Card', '5678', 'credit', 'credit card')
            ON CONFLICT DO NOTHING
            """
        )


def _insert_entry(
    admin_dsn: str,
    *,
    plaid_tx_id: str,
    account_id: str = "acc_cc",
    status: str = "posted",
    amount: str = "12.50",
    entry_date: str = "2026-03-10",
    original_description: str | None = None,
    plaid_name: str | None = None,
    merchant_name: str | None = None,
    payment_channel: str | None = "in store",
    pfc_primary: str | None = "FOOD_AND_DRINK",
    pfc_detailed: str | None = "FOOD_AND_DRINK_COFFEE",
    category: str | None = None,
    classified_by: str | None = None,
    pattern_ref: str | None = None,
) -> str:
    with psycopg.connect(admin_dsn, autocommit=True, row_factory=dict_row) as conn:
        row = conn.execute(
            """
            INSERT INTO ledger_entries (
                plaid_transaction_id, linked_account_id, status, amount, date,
                original_description, plaid_name, merchant_name, payment_channel,
                personal_finance_category_primary, personal_finance_category_detailed,
                category, classified_by, pattern_ref
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING entry_id
            """,
            (
                plaid_tx_id,
                account_id,
                status,
                Decimal(amount),
                entry_date,
                original_description,
                plaid_name,
                merchant_name,
                payment_channel,
                pfc_primary,
                pfc_detailed,
                category,
                classified_by,
                pattern_ref,
            ),
        ).fetchone()
        assert row is not None
        return str(row["entry_id"])


def test_parse_and_roundtrip_example_vault_patterns(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    shutil.copytree(EXAMPLE_VAULT, vault)

    patterns = load_patterns(vault)
    by_id = {p.id: p for p in patterns}
    assert set(by_id.keys()) == {"acme-coffee-roasters", "monthly-cloud-storage"}

    coffee = by_id["acme-coffee-roasters"]
    assert coffee.category == "food/coffee"
    assert coffee.merchant_display == "Acme Coffee Roasters"
    assert coffee.priority == 10
    assert coffee.status == "active"
    assert coffee.match.original_description == TextPredicate(contains="ACME COFFEE")
    assert coffee.match.amount_max == Decimal("35.00")
    assert coffee.match.specificity == 2
    assert "neighborhood coffee shop" in coffee.rationale

    cloud = by_id["monthly-cloud-storage"]
    assert cloud.match.merchant_name == TextPredicate(regex="^Example Cloud (Drive|Backup)$")
    assert cloud.match.payment_channel == "online"
    assert cloud.match.amount_min == Decimal("5.00")
    assert cloud.match.amount_max == Decimal("20.00")
    assert cloud.match.specificity == 4

    # Round-trip render -> parse preserves all fields and rationale
    rendered = render_pattern_markdown(cloud)
    roundtrip_path = vault / "patterns" / "roundtrip.md"
    roundtrip_path.write_text(rendered, encoding="utf-8")
    reloaded = load_pattern_file(roundtrip_path, vault_root=vault)
    assert reloaded.id == cloud.id
    assert reloaded.category == cloud.category
    assert reloaded.merchant_display == cloud.merchant_display
    assert reloaded.priority == cloud.priority
    assert reloaded.status == cloud.status
    assert reloaded.match == cloud.match
    assert reloaded.rationale == cloud.rationale


def test_matcher_evaluates_anded_predicates_case_insensitively() -> None:
    pattern = RecognitionPattern(
        id="cloud-backup",
        category="utilities/cloud-storage",
        merchant_display="Example Cloud Drive",
        priority=10,
        status="active",
        match=PatternMatchSpec(
            original_description=TextPredicate(contains="CLOUD BACKUP"),
            merchant_name=TextPredicate(regex=r"^example cloud (drive|backup)$"),
            payment_channel="online",
            account_mask="5678",
            amount_min=Decimal("5.00"),
            amount_max=Decimal("20.00"),
        ),
    )

    matching_entry = {
        "original_description": "ach debit example cloud backup #991",
        "plaid_name": "Example Cloud",
        "merchant_name": "Example Cloud Backup",
        "payment_channel": "ONLINE",
        "linked_account_id": "acc_cc",
        "account_mask": "5678",
        "amount": Decimal("14.99"),
    }
    outcome = match_entry(matching_entry, [pattern])
    assert outcome.status == "matched"
    assert outcome.winner == pattern

    # Fails if any single ANDed predicate fails
    assert match_entry({**matching_entry, "amount": Decimal("25.00")}, [pattern]).status == "unmatched"
    assert match_entry({**matching_entry, "account_mask": "1234"}, [pattern]).status == "unmatched"
    assert match_entry({**matching_entry, "payment_channel": "in store"}, [pattern]).status == "unmatched"
    assert match_entry({**matching_entry, "original_description": "OTHER VENDOR"}, [pattern]).status == "unmatched"

    # Disabled patterns are ignored
    disabled = RecognitionPattern(
        id="cloud-backup",
        category="utilities/cloud-storage",
        merchant_display="Example Cloud Drive",
        priority=10,
        status="disabled",
        match=pattern.match,
    )
    assert match_entry(matching_entry, [disabled]).status == "unmatched"


def test_matcher_precedence_priority_then_specificity_then_ambiguity() -> None:
    entry = {
        "original_description": "ACME COFFEE DOWNTOWN #4",
        "plaid_name": "Acme Coffee",
        "merchant_name": "Acme Coffee",
        "payment_channel": "in store",
        "linked_account_id": "acc_cc",
        "account_mask": "5678",
        "amount": Decimal("12.00"),
    }

    low_pri = RecognitionPattern(
        id="acme-generic",
        category="food/dining",
        merchant_display="Acme",
        priority=5,
        match=PatternMatchSpec(
            original_description=TextPredicate(contains="ACME"),
            payment_channel="in store",
            amount_max=Decimal("50.00"),
        ),
    )
    high_pri = RecognitionPattern(
        id="acme-coffee-pri",
        category="food/coffee",
        merchant_display="Acme Coffee",
        priority=20,
        match=PatternMatchSpec(
            original_description=TextPredicate(contains="ACME COFFEE"),
        ),
    )
    # 1. Higher explicit priority wins even with lower specificity
    res1 = match_entry(entry, [low_pri, high_pri])
    assert res1.status == "matched"
    assert res1.winner is not None and res1.winner.id == "acme-coffee-pri"

    # 2. Equal priority: higher specificity wins
    specific = RecognitionPattern(
        id="acme-coffee-specific",
        category="food/coffee",
        merchant_display="Acme Coffee",
        priority=10,
        match=PatternMatchSpec(
            original_description=TextPredicate(contains="ACME COFFEE"),
            amount_max=Decimal("35.00"),
        ),
    )
    broad = RecognitionPattern(
        id="acme-broad",
        category="food/dining",
        merchant_display="Acme",
        priority=10,
        match=PatternMatchSpec(
            original_description=TextPredicate(contains="ACME"),
        ),
    )
    res2 = match_entry(entry, [broad, specific])
    assert res2.status == "matched"
    assert res2.winner is not None and res2.winner.id == "acme-coffee-specific"

    # 3. Equal priority + equal specificity + different category -> ambiguous (do NOT guess)
    competing = RecognitionPattern(
        id="acme-dining-tied",
        category="food/dining",
        merchant_display="Acme Cafe",
        priority=10,
        match=PatternMatchSpec(
            plaid_name=TextPredicate(contains="Acme Coffee"),
            payment_channel="in store",
        ),
    )
    res3 = match_entry(entry, [specific, competing])
    assert res3.status == "ambiguous"
    assert res3.winner is None
    assert {p.id for p in res3.candidates} == {"acme-coffee-specific", "acme-dining-tied"}


def test_apply_patterns_to_ledger_classifies_flags_transfers_and_opens_inquiry_on_ambiguity(
    isolated_pg_db,
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    _seed_accounts(isolated_pg_db.admin_dsn)

    # 1. Routine coffee charge -> matches pattern with default_flag
    e_coffee = _insert_entry(
        isolated_pg_db.admin_dsn,
        plaid_tx_id="tx_coffee",
        amount="8.50",
        original_description="ACME COFFEE #12",
        plaid_name="Acme Coffee",
        merchant_name="Acme Coffee",
    )
    # 2. User-classified entry -> must NOT be overwritten
    e_user = _insert_entry(
        isolated_pg_db.admin_dsn,
        plaid_tx_id="tx_user",
        amount="9.00",
        original_description="ACME COFFEE #13",
        plaid_name="Acme Coffee",
        merchant_name="Acme Coffee",
        category="food/dining",
        classified_by="user",
    )
    # 3. Ambiguous entry -> matches two equal-rank patterns with different categories
    e_ambig = _insert_entry(
        isolated_pg_db.admin_dsn,
        plaid_tx_id="tx_ambig",
        amount="45.00",
        original_description="MYSTERY MART #1",
        plaid_name="Mystery Mart",
        merchant_name="Mystery Mart",
    )
    # 4. Transfer pair where one leg matches a treat_as_transfer pattern
    e_xfer_out = _insert_entry(
        isolated_pg_db.admin_dsn,
        plaid_tx_id="tx_xfer_out",
        account_id="acc_chk",
        amount="250.00",
        entry_date="2026-03-11",
        original_description="AUTOPAY CC XXXXX5678",
        plaid_name="Card Autopay",
    )
    e_xfer_in = _insert_entry(
        isolated_pg_db.admin_dsn,
        plaid_tx_id="tx_xfer_in",
        account_id="acc_cc",
        amount="-250.00",
        entry_date="2026-03-12",
        original_description="PAYMENT THANK YOU",
        plaid_name="Payment",
    )

    patterns = [
        RecognitionPattern(
            id="acme-coffee",
            category="food/coffee",
            merchant_display="Acme Coffee Roasters",
            default_flag="one-off-anomaly",
            priority=10,
            match=PatternMatchSpec(original_description=TextPredicate(contains="ACME COFFEE")),
        ),
        RecognitionPattern(
            id="mystery-a",
            category="food/groceries",
            merchant_display="Mystery Grocer",
            priority=5,
            match=PatternMatchSpec(original_description=TextPredicate(contains="MYSTERY MART")),
        ),
        RecognitionPattern(
            id="mystery-b",
            category="shopping/general",
            merchant_display="Mystery Shop",
            priority=5,
            match=PatternMatchSpec(plaid_name=TextPredicate(contains="Mystery Mart")),
        ),
        RecognitionPattern(
            id="cc-autopay",
            category="transfers/credit-card",
            merchant_display="CC Autopay",
            treat_as_transfer=True,
            priority=15,
            match=PatternMatchSpec(
                original_description=TextPredicate(contains="AUTOPAY CC"),
                account_mask="1234",
            ),
        ),
    ]

    result = apply_patterns_to_ledger(
        isolated_pg_db.admin_dsn,
        patterns,
        run_id="run-pattern-apply",
    )

    classified_ids = {c.entry_id for c in result.classified}
    assert e_coffee in classified_ids
    assert e_xfer_out in classified_ids
    assert e_user not in classified_ids
    assert e_ambig not in classified_ids

    assert len(result.ambiguous) == 1
    assert result.ambiguous[0].entry_id == e_ambig
    assert set(result.ambiguous[0].candidate_ids) == {"mystery-a", "mystery-b"}

    with psycopg.connect(isolated_pg_db.admin_dsn, row_factory=dict_row) as conn:
        # Coffee entry classified + audited + default_flag applied
        coffee_row = conn.execute(
            "SELECT category, merchant_display, classified_by, pattern_ref FROM ledger_entries WHERE entry_id = %s",
            (e_coffee,),
        ).fetchone()
        assert coffee_row == {
            "category": "food/coffee",
            "merchant_display": "Acme Coffee Roasters",
            "classified_by": "pattern",
            "pattern_ref": "acme-coffee",
        }
        flags = conn.execute(
            "SELECT flag_type, status FROM entry_flags WHERE entry_id = %s",
            (e_coffee,),
        ).fetchall()
        assert flags == [{"flag_type": "one-off-anomaly", "status": "active"}]

        audit_rows = conn.execute(
            "SELECT action, pattern_ref, before_snapshot, after_snapshot FROM ledger_audit_log WHERE entry_id = %s",
            (e_coffee,),
        ).fetchall()
        assert any(r["action"] == "pattern_apply" and r["pattern_ref"] == "acme-coffee" for r in audit_rows)

        # User-classified entry untouched
        user_row = conn.execute(
            "SELECT category, classified_by, pattern_ref FROM ledger_entries WHERE entry_id = %s",
            (e_user,),
        ).fetchone()
        assert user_row == {"category": "food/dining", "classified_by": "user", "pattern_ref": None}

        # Ambiguous entry left unclassified and Inquiry opened
        ambig_row = conn.execute(
            "SELECT category, classified_by, pattern_ref FROM ledger_entries WHERE entry_id = %s",
            (e_ambig,),
        ).fetchone()
        assert ambig_row == {"category": None, "classified_by": None, "pattern_ref": None}
        inq = conn.execute(
            "SELECT kind, status, reason FROM inquiries WHERE entry_id = %s",
            (e_ambig,),
        ).fetchone()
        assert inq is not None
        assert inq["kind"] == "ambiguous_pattern_match"
        assert inq["status"] == "open"
        assert "mystery-a" in inq["reason"] and "mystery-b" in inq["reason"]

        # Transfer pattern paired opposite-sign counterpart
        xfer = conn.execute(
            "SELECT out_entry_id::text, in_entry_id::text, status, decided_by FROM internal_transfers",
        ).fetchone()
        assert xfer is not None
        assert xfer["out_entry_id"] == e_xfer_out
        assert xfer["in_entry_id"] == e_xfer_in
        assert xfer["status"] == "confirmed"
        assert xfer["decided_by"] == "pattern:cc-autopay"
