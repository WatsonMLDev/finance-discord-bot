"""Integration tests for human-confirmed Recognition Pattern proposal preview & commit."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import shutil

import psycopg
from psycopg.rows import dict_row

from finance_bot.db.migrations import apply_migrations
from finance_bot.patterns import (
    PatternMatchSpec,
    RecognitionPattern,
    TextPredicate,
    commit_pattern_proposal,
    propose_pattern,
)
from finance_bot.vault.commit_gate import VaultCommitGate
from finance_bot.workspace import WorkspaceAssembler

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_VAULT = REPO_ROOT / "examples" / "vault"
METHOD_DIR = REPO_ROOT / "method"


def _seed_entries(admin_dsn: str) -> dict[str, str]:
    with psycopg.connect(admin_dsn, autocommit=True, row_factory=dict_row) as conn:
        conn.execute(
            """
            INSERT INTO plaid_items (item_id, institution_name)
            VALUES ('item_1', 'Test Bank')
            ON CONFLICT DO NOTHING
            """
        )
        conn.execute(
            """
            INSERT INTO linked_accounts (linked_account_id, item_id, name, mask, type, subtype)
            VALUES ('acc_1', 'item_1', 'Checking', '1234', 'depository', 'checking')
            ON CONFLICT DO NOTHING
            """
        )
        ids: dict[str, str] = {}
        rows = [
            ("g1", "tx_gym_1", "49.99", "2026-02-01", "IRON WORKS GYM #01", "Iron Works Gym", None, None),
            ("g2", "tx_gym_2", "49.99", "2026-03-01", "IRON WORKS GYM #01", "Iron Works Gym", "shopping/general", "plaid"),
            ("g_user", "tx_gym_user", "49.99", "2026-01-01", "IRON WORKS GYM #01", "Iron Works Gym", "food/dining", "user"),
            ("oneoff", "tx_oneoff", "88.00", "2026-03-05", "UNIQUE BOUTIQUE", "Unique Boutique", None, None),
        ]
        for key, tx_id, amt, dt, orig, p_name, cat, cls_by in rows:
            r = conn.execute(
                """
                INSERT INTO ledger_entries (
                    plaid_transaction_id, linked_account_id, status, amount, date,
                    original_description, plaid_name, merchant_name, category, classified_by
                )
                VALUES (%s, 'acc_1', 'posted', %s, %s, %s, %s, %s, %s, %s)
                RETURNING entry_id
                """,
                (tx_id, Decimal(amt), dt, orig, p_name, p_name, cat, cls_by),
            ).fetchone()
            assert r is not None
            ids[key] = str(r["entry_id"])
        return ids


def test_propose_pattern_is_read_only_and_detects_proactive_eligibility(
    isolated_pg_db, tmp_path: Path
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    ids = _seed_entries(isolated_pg_db.admin_dsn)
    vault_dir = tmp_path / "vault"
    shutil.copytree(EXAMPLE_VAULT, vault_dir)
    before_files = sorted(p.name for p in (vault_dir / "patterns").glob("*.md"))

    gym_pattern = RecognitionPattern(
        id="iron-works-gym",
        category="health/fitness",
        merchant_display="Iron Works Gym",
        priority=10,
        status="active",
        match=PatternMatchSpec(original_description=TextPredicate(contains="IRON WORKS GYM")),
        rationale="Monthly gym membership.",
    )
    preview = propose_pattern(
        isolated_pg_db.ro_dsn,
        pattern=gym_pattern,
        sample_limit=2,
    )

    assert preview.rel_path == "patterns/iron-works-gym.md"
    assert preview.historical_match_count == 3
    assert set(preview.backfill_entry_ids) == {ids["g1"], ids["g2"]}
    assert preview.user_override_count == 1
    assert len(preview.sample_matches) == 2
    assert preview.proactive_recommended is True
    assert any("historical_matches>=2" in r for r in preview.proactive_reasons)
    assert "id: iron-works-gym" in preview.rendered_markdown

    # Single non-recurring entry without hint -> NOT proactive (still usable on demand)
    oneoff_pattern = RecognitionPattern(
        id="unique-boutique",
        category="shopping/general",
        merchant_display="Unique Boutique",
        match=PatternMatchSpec(original_description=TextPredicate(contains="UNIQUE BOUTIQUE")),
    )
    preview_oneoff = propose_pattern(isolated_pg_db.ro_dsn, pattern=oneoff_pattern)
    assert preview_oneoff.historical_match_count == 1
    assert preview_oneoff.proactive_recommended is False

    # Single entry WITH recurring hint (subscription/utility/loan) -> proactive
    preview_sub = propose_pattern(
        isolated_pg_db.ro_dsn,
        pattern=oneoff_pattern,
        recurring_hint="subscription",
    )
    assert preview_sub.proactive_recommended is True
    assert any("subscription" in r for r in preview_sub.proactive_reasons)

    # Confirm ZERO side effects on Vault or Postgres
    after_files = sorted(p.name for p in (vault_dir / "patterns").glob("*.md"))
    assert after_files == before_files
    with psycopg.connect(isolated_pg_db.admin_dsn, row_factory=dict_row) as conn:
        g1 = conn.execute(
            "SELECT category, classified_by, pattern_ref FROM ledger_entries WHERE entry_id = %s",
            (ids["g1"],),
        ).fetchone()
        assert g1 == {"category": None, "classified_by": None, "pattern_ref": None}


def test_commit_pattern_proposal_writes_vault_and_backfills_non_user_rows_atomically(
    isolated_pg_db, tmp_path: Path
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    ids = _seed_entries(isolated_pg_db.admin_dsn)
    vault_dir = tmp_path / "vault"
    shutil.copytree(EXAMPLE_VAULT, vault_dir)

    # Use an existing budget.yaml category (e.g. utilities/cloud-storage or food/dining)
    gym_pattern = RecognitionPattern(
        id="iron-works-gym",
        category="utilities/cloud-storage",
        merchant_display="Iron Works Gym",
        priority=10,
        status="active",
        match=PatternMatchSpec(original_description=TextPredicate(contains="IRON WORKS GYM")),
        rationale="Confirmed monthly gym membership.",
    )
    preview = propose_pattern(isolated_pg_db.ro_dsn, pattern=gym_pattern)

    assembler = WorkspaceAssembler(
        vault_dir=vault_dir,
        method_dir=METHOD_DIR,
        admin_dsn=isolated_pg_db.admin_dsn,
        staging_root=tmp_path / "staging",
    )
    gate = VaultCommitGate(
        vault_dir=vault_dir,
        admin_dsn=isolated_pg_db.admin_dsn,
        auto_git_commit=False,
    )

    outcome = commit_pattern_proposal(
        assembler=assembler,
        commit_gate=gate,
        proposal=preview,
        run_id="run-confirm-gym",
        reason="User confirmed Iron Works Gym pattern in Discord",
    )

    assert outcome.committed is True
    assert outcome.tier == "tier-1"
    assert outcome.new_rev == 1
    assert "patterns/iron-works-gym.md" in outcome.files_committed
    assert outcome.intents_applied == 1
    assert (vault_dir / "patterns" / "iron-works-gym.md").is_file()

    with psycopg.connect(isolated_pg_db.admin_dsn, row_factory=dict_row) as conn:
        for key in ("g1", "g2"):
            row = conn.execute(
                "SELECT category, merchant_display, classified_by, pattern_ref FROM ledger_entries WHERE entry_id = %s",
                (ids[key],),
            ).fetchone()
            assert row == {
                "category": "utilities/cloud-storage",
                "merchant_display": "Iron Works Gym",
                "classified_by": "pattern",
                "pattern_ref": "iron-works-gym",
            }
        # Manual user override preserved
        user_row = conn.execute(
            "SELECT category, classified_by, pattern_ref FROM ledger_entries WHERE entry_id = %s",
            (ids["g_user"],),
        ).fetchone()
        assert user_row == {
            "category": "food/dining",
            "classified_by": "user",
            "pattern_ref": None,
        }
