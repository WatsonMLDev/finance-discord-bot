"""Integration tests for transactional rollback-pattern (dry-run, UDS CLI, commit gate, audit restore)."""

from __future__ import annotations

from decimal import Decimal
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from finance_bot.db.migrations import apply_migrations
from finance_bot.patterns import (
    PatternMatchSpec,
    RecognitionPattern,
    TextPredicate,
    apply_patterns_to_ledger,
    execute_rollback_pattern,
    load_pattern_file,
    preview_rollback_pattern,
)
from finance_bot.uds.server import HostToolServer
from finance_bot.vault.commit_gate import VaultCommitGate
from finance_bot.workspace import WorkspaceAssembler

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_VAULT = REPO_ROOT / "examples" / "vault"
METHOD_DIR = REPO_ROOT / "method"
LEDGER_MUTATE_CLI = METHOD_DIR / "_tools" / "ledger_mutate.py"


def _seed_account(admin_dsn: str) -> None:
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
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
            VALUES ('acc_1', 'item_1', 'Credit Card', '5678', 'credit', 'credit card')
            ON CONFLICT DO NOTHING
            """
        )


def _insert_entry(
    admin_dsn: str,
    *,
    tx_id: str,
    amount: str,
    dt: str,
    original_description: str,
    plaid_name: str,
    merchant_name: str | None = None,
    pfc_primary: str | None = "FOOD_AND_DRINK",
    pfc_detailed: str | None = "FOOD_AND_DRINK_COFFEE",
    category: str | None = None,
    merchant_display: str | None = None,
    classified_by: str | None = None,
    pattern_ref: str | None = None,
) -> str:
    with psycopg.connect(admin_dsn, autocommit=True, row_factory=dict_row) as conn:
        row = conn.execute(
            """
            INSERT INTO ledger_entries (
                plaid_transaction_id, linked_account_id, status, amount, date,
                original_description, plaid_name, merchant_name,
                personal_finance_category_primary, personal_finance_category_detailed,
                category, merchant_display, classified_by, pattern_ref
            )
            VALUES (%s, 'acc_1', 'posted', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING entry_id
            """,
            (
                tx_id,
                Decimal(amount),
                dt,
                original_description,
                plaid_name,
                merchant_name,
                pfc_primary,
                pfc_detailed,
                category,
                merchant_display,
                classified_by,
                pattern_ref,
            ),
        ).fetchone()
        assert row is not None
        return str(row["entry_id"])


def test_rollback_pattern_preview_and_transactional_execution(
    isolated_pg_db, tmp_path: Path
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    _seed_account(isolated_pg_db.admin_dsn)

    vault_dir = tmp_path / "vault"
    shutil.copytree(EXAMPLE_VAULT, vault_dir)

    # 1. Entry with prior plaid classification before pattern_apply -> should restore from audit before_snapshot
    e_with_snapshot = _insert_entry(
        isolated_pg_db.admin_dsn,
        tx_id="tx_snap",
        amount="7.50",
        dt="2026-03-01",
        original_description="ACME COFFEE #1",
        plaid_name="Acme Coffee",
        merchant_name="Acme Coffee",
        pfc_primary="FOOD_AND_DRINK",
        pfc_detailed="FOOD_AND_DRINK_RESTAURANT",
        category="food/dining",
        merchant_display="Old Name",
        classified_by="plaid",
    )
    # 2. Entry classified by pattern with NO prior snapshot -> should fall back to Plaid's immutable PFC
    e_no_snapshot = _insert_entry(
        isolated_pg_db.admin_dsn,
        tx_id="tx_nosnap",
        amount="5.25",
        dt="2026-03-02",
        original_description="ACME COFFEE #2",
        plaid_name="Acme Coffee",
        merchant_name="Acme Coffee",
        pfc_primary="FOOD_AND_DRINK",
        pfc_detailed="FOOD_AND_DRINK_COFFEE",
        category="food/coffee",
        merchant_display="Acme Coffee Roasters",
        classified_by="pattern",
        pattern_ref="acme-coffee-roasters",
    )
    # 3. Entry applied by pattern then manually overridden by user -> MUST BE PRESERVED
    e_user_override = _insert_entry(
        isolated_pg_db.admin_dsn,
        tx_id="tx_override",
        amount="18.00",
        dt="2026-03-03",
        original_description="ACME COFFEE #3",
        plaid_name="Acme Coffee",
        merchant_name="Acme Coffee",
        category="food/coffee",
        classified_by=None,
    )

    coffee_pattern = load_pattern_file(
        vault_dir / "patterns" / "acme-coffee-roasters.md",
        vault_root=vault_dir,
    )
    apply_patterns_to_ledger(
        isolated_pg_db.admin_dsn,
        [coffee_pattern],
        entry_ids=[e_with_snapshot, e_user_override],
        run_id="run-apply",
    )

    # Simulate user overriding e_user_override manually
    with psycopg.connect(isolated_pg_db.admin_dsn, autocommit=True) as conn:
        conn.execute(
            """
            UPDATE ledger_entries
            SET category = 'food/dining',
                merchant_display = 'Team Lunch at Acme',
                classified_by = 'user',
                pattern_ref = NULL
            WHERE entry_id = %s
            """,
            (e_user_override,),
        )

    # Dry-run preview first
    preview = preview_rollback_pattern(
        isolated_pg_db.ro_dsn,
        pattern_ref="acme-coffee-roasters",
        vault_root=vault_dir,
    )
    assert preview["dry_run"] is True
    assert preview["pattern_ref"] == "acme-coffee-roasters"
    assert preview["pattern_file"] == "patterns/acme-coffee-roasters.md"
    assert preview["will_disable_pattern"] is True
    assert preview["revert_count"] == 2
    assert preview["preserved_user_override_count"] == 1
    assert {r["entry_id"] for r in preview["sample_reverts"]} == {
        e_with_snapshot,
        e_no_snapshot,
    }
    assert {r["entry_id"] for r in preview["preserved_user_overrides"]} == {
        e_user_override
    }

    # Execute transactional rollback under Postgres advisory lock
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
    outcome = execute_rollback_pattern(
        assembler=assembler,
        commit_gate=gate,
        pattern_ref="acme-coffee-roasters",
        reason="Pattern was too broad",
        run_id="run-rollback-1",
    )

    assert outcome.committed is True
    assert outcome.new_rev == 1
    assert "patterns/acme-coffee-roasters.md" in outcome.files_committed
    assert outcome.intents_applied == 1

    # Pattern file is preserved on disk with status: disabled
    reloaded = load_pattern_file(
        vault_dir / "patterns" / "acme-coffee-roasters.md",
        vault_root=vault_dir,
    )
    assert reloaded.status == "disabled"
    assert "neighborhood coffee shop" in reloaded.rationale

    with psycopg.connect(isolated_pg_db.admin_dsn, row_factory=dict_row) as conn:
        # 1. Restored from ledger_audit_log.before_snapshot
        r1 = conn.execute(
            "SELECT category, merchant_display, classified_by, pattern_ref FROM ledger_entries WHERE entry_id = %s",
            (e_with_snapshot,),
        ).fetchone()
        assert r1 == {
            "category": "food/dining",
            "merchant_display": "Old Name",
            "classified_by": "plaid",
            "pattern_ref": None,
        }

        # 2. Restored via fallback to Plaid immutable personal_finance_category_detailed
        r2 = conn.execute(
            "SELECT category, merchant_display, classified_by, pattern_ref FROM ledger_entries WHERE entry_id = %s",
            (e_no_snapshot,),
        ).fetchone()
        assert r2 == {
            "category": "FOOD_AND_DRINK_COFFEE",
            "merchant_display": "Acme Coffee",
            "classified_by": "plaid",
            "pattern_ref": None,
        }

        # 3. Manual user override untouched!
        r3 = conn.execute(
            "SELECT category, merchant_display, classified_by, pattern_ref FROM ledger_entries WHERE entry_id = %s",
            (e_user_override,),
        ).fetchone()
        assert r3 == {
            "category": "food/dining",
            "merchant_display": "Team Lunch at Acme",
            "classified_by": "user",
            "pattern_ref": None,
        }

        # Rollback audit entries recorded
        rb_logs = conn.execute(
            """
            SELECT entry_id::text AS entry_id, action, pattern_ref, reason
            FROM ledger_audit_log
            WHERE action = 'rollback-pattern'
            """
        ).fetchall()
        assert {r["entry_id"] for r in rb_logs} == {e_with_snapshot, e_no_snapshot}
        assert all(r["pattern_ref"] == "acme-coffee-roasters" for r in rb_logs)


def test_ledger_mutate_cli_rollback_pattern_dry_run_and_staged_over_uds(
    isolated_pg_db, tmp_path: Path
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    _seed_account(isolated_pg_db.admin_dsn)

    vault_dir = tmp_path / "vault"
    shutil.copytree(EXAMPLE_VAULT, vault_dir)

    e1 = _insert_entry(
        isolated_pg_db.admin_dsn,
        tx_id="tx_uds_1",
        amount="11.00",
        dt="2026-03-04",
        original_description="ACME COFFEE UDS",
        plaid_name="Acme Coffee",
        merchant_name="Acme Coffee",
        category="food/coffee",
        classified_by="pattern",
        pattern_ref="acme-coffee-roasters",
    )

    sock_path = tmp_path / "sock" / "tool.sock"
    with HostToolServer(
        socket_path=sock_path,
        admin_dsn=isolated_pg_db.admin_dsn,
        ro_dsn=isolated_pg_db.ro_dsn,
        run_id="run-uds-rb",
        vault_dir=vault_dir,
    ) as server:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "FINANCE_UDS_SOCK": str(sock_path),
        }

        # 1. Dry-run via CLI -> returns preview JSON, stages ZERO intents
        dry_proc = subprocess.run(
            [
                sys.executable,
                str(LEDGER_MUTATE_CLI),
                "rollback-pattern",
                "--pattern-ref",
                "acme-coffee-roasters",
                "--dry-run",
                "--reason",
                "Preview rollback",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        dry_data = json.loads(dry_proc.stdout)
        assert dry_data["dry_run"] is True
        assert dry_data["revert_count"] == 1
        assert dry_data["pattern_file"] == "patterns/acme-coffee-roasters.md"
        assert server.staged_intents() == []

        # 2. Confirmed stage via CLI -> buffers rollback-pattern write-intent
        stage_proc = subprocess.run(
            [
                sys.executable,
                str(LEDGER_MUTATE_CLI),
                "rollback-pattern",
                "--pattern-ref",
                "acme-coffee-roasters",
                "--reason",
                "Confirmed rollback via Discord",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        stage_data = json.loads(stage_proc.stdout)
        assert stage_data["staged"] is True
        assert stage_data["action"] == "rollback-pattern"
        intents = server.drain_staged_intents()
        assert len(intents) == 1

        # Commit staged intent through VaultCommitGate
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
        staged = assembler.stage(run_id="run-uds-rb", stage="chat", copy_method_readonly=False)
        try:
            outcome = gate.commit(staged, write_intents=intents)
        finally:
            staged.cleanup()
        assert outcome.committed is True
        assert outcome.intents_applied == 1
        assert outcome.new_rev == 1
        assert "patterns/acme-coffee-roasters.md" in outcome.files_committed

    # Live Vault pattern file MUST be disabled atomically inside the commit gate
    reloaded = load_pattern_file(
        vault_dir / "patterns" / "acme-coffee-roasters.md",
        vault_root=vault_dir,
    )
    assert reloaded.status == "disabled"

    with psycopg.connect(isolated_pg_db.admin_dsn, row_factory=dict_row) as conn:
        rev_row = conn.execute("SELECT rev FROM vault_state WHERE id = 1").fetchone()
        assert rev_row is not None and int(rev_row["rev"]) == 1
        row = conn.execute(
            "SELECT category, classified_by, pattern_ref FROM ledger_entries WHERE entry_id = %s",
            (e1,),
        ).fetchone()
        assert row == {
            "category": "FOOD_AND_DRINK_COFFEE",
            "classified_by": "plaid",
            "pattern_ref": None,
        }


def test_rollback_pattern_by_batch_id_targets_only_that_batch(
    isolated_pg_db, tmp_path: Path
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    _seed_account(isolated_pg_db.admin_dsn)

    vault_dir = tmp_path / "vault"
    shutil.copytree(EXAMPLE_VAULT, vault_dir)

    e_batch1 = _insert_entry(
        isolated_pg_db.admin_dsn,
        tx_id="tx_b1",
        amount="6.50",
        dt="2026-03-01",
        original_description="ACME COFFEE B1",
        plaid_name="Acme Coffee",
        merchant_name="Acme Coffee",
        category="food/dining",
        classified_by="plaid",
    )
    e_batch2 = _insert_entry(
        isolated_pg_db.admin_dsn,
        tx_id="tx_b2",
        amount="7.00",
        dt="2026-03-05",
        original_description="ACME COFFEE B2",
        plaid_name="Acme Coffee",
        merchant_name="Acme Coffee",
        category="food/dining",
        classified_by="plaid",
    )

    coffee_pattern = load_pattern_file(
        vault_dir / "patterns" / "acme-coffee-roasters.md",
        vault_root=vault_dir,
    )
    res1 = apply_patterns_to_ledger(
        isolated_pg_db.admin_dsn,
        [coffee_pattern],
        entry_ids=[e_batch1],
        run_id="run-b1",
    )
    apply_patterns_to_ledger(
        isolated_pg_db.admin_dsn,
        [coffee_pattern],
        entry_ids=[e_batch2],
        run_id="run-b2",
    )

    preview = preview_rollback_pattern(
        isolated_pg_db.ro_dsn,
        batch_id=res1.batch_id,
        vault_root=vault_dir,
    )
    assert preview["pattern_ref"] == "acme-coffee-roasters"
    assert preview["revert_count"] == 1
    assert preview["sample_reverts"][0]["entry_id"] == e_batch1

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
    outcome = execute_rollback_pattern(
        assembler=assembler,
        commit_gate=gate,
        batch_id=res1.batch_id,
        reason="Revert batch 1 only",
        run_id="run-rb-b1",
    )
    assert outcome.committed is True

    with psycopg.connect(isolated_pg_db.admin_dsn, row_factory=dict_row) as conn:
        r1 = conn.execute(
            "SELECT category, classified_by, pattern_ref FROM ledger_entries WHERE entry_id = %s",
            (e_batch1,),
        ).fetchone()
        r2 = conn.execute(
            "SELECT category, classified_by, pattern_ref FROM ledger_entries WHERE entry_id = %s",
            (e_batch2,),
        ).fetchone()
        assert r1 == {"category": "food/dining", "classified_by": "plaid", "pattern_ref": None}
        assert r2 == {
            "category": "food/coffee",
            "classified_by": "pattern",
            "pattern_ref": "acme-coffee-roasters",
        }
