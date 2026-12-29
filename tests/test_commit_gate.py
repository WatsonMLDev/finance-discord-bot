"""Concurrency and integration tests for the three-tier Vault commit gate."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import subprocess

import psycopg
from psycopg.rows import dict_row

from finance_bot.db.migrations import apply_migrations
from finance_bot.uds.intents import validate_and_build_intent
from finance_bot.vault.commit_gate import (
    CommitOutcome,
    VaultCommitGate,
    run_turn_with_stale_retry,
)
from finance_bot.workspace import StagedWorkspace, WorkspaceAssembler
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_VAULT = REPO_ROOT / "examples" / "vault"
METHOD_DIR = REPO_ROOT / "method"


def _seed_ledger_entry(admin_dsn: str) -> str:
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
        row = conn.execute(
            """
            INSERT INTO ledger_entries (
                plaid_transaction_id, linked_account_id, status, amount, date,
                original_description, plaid_name, merchant_name, category, classified_by
            )
            VALUES (
                'plaid_tx_1', 'acc_1', 'posted', 12.50, '2026-03-01',
                'CORNER BAKERY #42', 'Corner Bakery', 'Corner Bakery', NULL, NULL
            )
            RETURNING entry_id
            """
        ).fetchone()
        assert row is not None
        return str(row["entry_id"])


def _copy_vault(tmp_path: Path, *, git_init: bool = False) -> Path:
    vault_dir = tmp_path / "vault"
    shutil.copytree(EXAMPLE_VAULT, vault_dir)
    if git_init:
        subprocess.run(["git", "init"], cwd=vault_dir, check=True, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=vault_dir,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Test User"],
            cwd=vault_dir,
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "add", "."], cwd=vault_dir, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "initial vault"],
            cwd=vault_dir,
            check=True,
            capture_output=True,
        )
    return vault_dir


def test_tier1_concurrent_disjoint_commits_bump_rev_apply_write_intents_and_git_commit(
    isolated_pg_db, tmp_path: Path
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    entry_id = _seed_ledger_entry(isolated_pg_db.admin_dsn)
    vault_dir = _copy_vault(tmp_path, git_init=True)

    assembler = WorkspaceAssembler(
        vault_dir=vault_dir,
        method_dir=METHOD_DIR,
        admin_dsn=isolated_pg_db.admin_dsn,
        staging_root=tmp_path / "staging",
    )
    gate = VaultCommitGate(
        vault_dir=vault_dir,
        admin_dsn=isolated_pg_db.admin_dsn,
        auto_git_commit=True,
    )

    # Both turns stage concurrently from the exact same base_rev=0
    s1 = assembler.stage(run_id="run-disjoint-1", stage="inquiry")
    s2 = assembler.stage(run_id="run-disjoint-2", stage="reconcile")
    assert s1.base_rev == 0 and s2.base_rev == 0

    try:
        (s1.staged_dir / "patterns" / "corner-bakery.md").write_text(
            "---\nid: corner-bakery\ncategory: food/dining\nmerchant_display: Corner Bakery\n"
            "priority: 5\nstatus: active\nmatch:\n  original_description:\n    contains: 'CORNER BAKERY'\n---\n"
            "Bakery rule.\n",
            encoding="utf-8",
        )
        (s2.staged_dir / "patterns" / "city-gas.md").write_text(
            "---\nid: city-gas\ncategory: transport/fuel\nmerchant_display: City Gas\n"
            "priority: 5\nstatus: active\nmatch:\n  original_description:\n    contains: 'CITY GAS'\n---\n"
            "Gas rule.\n",
            encoding="utf-8",
        )

        intent1 = validate_and_build_intent(
            "classify",
            {
                "entry_id": entry_id,
                "category": "food/dining",
                "merchant_display": "Corner Bakery",
                "classified_by": "pattern",
                "pattern_ref": "corner-bakery",
                "reason": "apply corner-bakery pattern",
            },
            default_run_id="run-disjoint-1",
        )
        intent2 = validate_and_build_intent(
            "annotate",
            {
                "entry_id": entry_id,
                "body": "Verified bakery receipt",
                "reason": "user confirmed bakery",
            },
            default_run_id="run-disjoint-2",
        )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(gate.commit, s1, write_intents=[intent1])
            f2 = pool.submit(gate.commit, s2, write_intents=[intent2])
            o1: CommitOutcome = f1.result()
            o2: CommitOutcome = f2.result()

        assert o1.committed is True and o1.tier == "tier-1"
        assert o2.committed is True and o2.tier == "tier-1"
        assert {o1.new_rev, o2.new_rev} == {1, 2}
        assert o1.intents_applied == 1
        assert o2.intents_applied == 1
        assert o1.git_commit_sha is not None and o2.git_commit_sha is not None

        # Both disjoint files exist in live Vault
        assert (vault_dir / "patterns" / "corner-bakery.md").is_file()
        assert (vault_dir / "patterns" / "city-gas.md").is_file()

        # Postgres state reflects both rev bump and atomic write-intents
        with psycopg.connect(isolated_pg_db.admin_dsn, row_factory=dict_row) as conn:
            rev = conn.execute("SELECT rev FROM vault_state WHERE id = 1").fetchone()["rev"]
            assert rev == 2
            entry = conn.execute(
                "SELECT category, pattern_ref FROM ledger_entries WHERE entry_id = %s",
                (entry_id,),
            ).fetchone()
            assert entry["category"] == "food/dining"
            assert entry["pattern_ref"] == "corner-bakery"
            ann = conn.execute(
                "SELECT body FROM entry_annotations WHERE entry_id = %s",
                (entry_id,),
            ).fetchone()
            assert ann["body"] == "Verified bakery receipt"

        # No-op turn does not bump rev
        s3 = assembler.stage(run_id="run-noop", stage="chat")
        try:
            o3 = gate.commit(s3)
            assert o3.committed is True
            assert o3.tier == "noop"
            assert o3.new_rev == 2
        finally:
            s3.cleanup()
    finally:
        s1.cleanup()
        s2.cleanup()


def test_tier2_same_file_additive_yaml_and_markdown_merge_logs_audit(
    isolated_pg_db, tmp_path: Path
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    vault_dir = _copy_vault(tmp_path)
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

    s1 = assembler.stage(run_id="run-t2-a", stage="chat")
    s2 = assembler.stage(run_id="run-t2-b", stage="chat")
    try:
        # Both add disjoint categories to budget/budget.yaml and append distinct lines to README.md
        b1 = yaml.safe_load((s1.staged_dir / "budget" / "budget.yaml").read_text(encoding="utf-8"))
        b1["categories"]["hobbies/books"] = {"bucket": "variable", "monthly": 40.0}
        (s1.staged_dir / "budget" / "budget.yaml").write_text(
            yaml.safe_dump(b1, sort_keys=False), encoding="utf-8"
        )
        readme1 = (s1.staged_dir / "budget" / "README.md").read_text(encoding="utf-8")
        (s1.staged_dir / "budget" / "README.md").write_text(
            readme1 + "\n- Added books budget line.\n", encoding="utf-8"
        )

        b2 = yaml.safe_load((s2.staged_dir / "budget" / "budget.yaml").read_text(encoding="utf-8"))
        b2["categories"]["hobbies/music"] = {"bucket": "variable", "monthly": 25.0}
        (s2.staged_dir / "budget" / "budget.yaml").write_text(
            yaml.safe_dump(b2, sort_keys=False), encoding="utf-8"
        )
        readme2 = (s2.staged_dir / "budget" / "README.md").read_text(encoding="utf-8")
        (s2.staged_dir / "budget" / "README.md").write_text(
            readme2 + "\n- Added music budget line.\n", encoding="utf-8"
        )

        o1 = gate.commit(s1)
        o2 = gate.commit(s2)

        assert o1.committed is True and o1.tier == "tier-1" and o1.new_rev == 1
        assert o2.committed is True and o2.tier == "tier-2" and o2.new_rev == 2
        assert "budget/budget.yaml" in o2.merged_files
        assert "budget/README.md" in o2.merged_files

        live_budget = yaml.safe_load((vault_dir / "budget" / "budget.yaml").read_text(encoding="utf-8"))
        assert "hobbies/books" in live_budget["categories"]
        assert "hobbies/music" in live_budget["categories"]

        live_readme = (vault_dir / "budget" / "README.md").read_text(encoding="utf-8")
        assert "Added books budget line." in live_readme
        assert "Added music budget line." in live_readme

        with psycopg.connect(isolated_pg_db.admin_dsn, row_factory=dict_row) as conn:
            audit_rows = conn.execute(
                "SELECT action, run_id, after_snapshot FROM ledger_audit_log WHERE action = 'vault.merge.tier2'"
            ).fetchall()
            assert len(audit_rows) == 1
            assert audit_rows[0]["run_id"] == "run-t2-b"
            assert "budget/budget.yaml" in audit_rows[0]["after_snapshot"]["merged_files"]
    finally:
        s1.cleanup()
        s2.cleanup()


def test_tier3_semantic_conflict_parks_proposal_and_prevents_db_split_brain(
    isolated_pg_db, tmp_path: Path
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    entry_id = _seed_ledger_entry(isolated_pg_db.admin_dsn)
    vault_dir = _copy_vault(tmp_path)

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

    s1 = assembler.stage(run_id="run-t3-winner", stage="chat")
    s2 = assembler.stage(run_id="run-t3-conflict", stage="chat")
    try:
        b1 = yaml.safe_load((s1.staged_dir / "budget" / "budget.yaml").read_text(encoding="utf-8"))
        b1["categories"]["food/coffee"]["monthly"] = 60.0
        (s1.staged_dir / "budget" / "budget.yaml").write_text(
            yaml.safe_dump(b1, sort_keys=False), encoding="utf-8"
        )

        b2 = yaml.safe_load((s2.staged_dir / "budget" / "budget.yaml").read_text(encoding="utf-8"))
        b2["categories"]["food/coffee"]["monthly"] = 75.0
        (s2.staged_dir / "budget" / "budget.yaml").write_text(
            yaml.safe_dump(b2, sort_keys=False), encoding="utf-8"
        )

        # Turn 2 also stages DB write-intents that MUST NOT commit if Tier 3 triggers
        staged_intents = [
            validate_and_build_intent(
                "bulk-reclassify",
                {
                    "match_text": "CORNER BAKERY",
                    "category": "food/coffee",
                    "reason": "conflicting run bulk reclassify",
                },
                default_run_id="run-t3-conflict",
            ),
            validate_and_build_intent(
                "annotate",
                {
                    "entry_id": entry_id,
                    "body": "Should NOT be committed on Tier 3",
                    "reason": "conflicting run annotation",
                },
                default_run_id="run-t3-conflict",
            ),
        ]

        o1 = gate.commit(s1)
        assert o1.committed is True and o1.tier == "tier-1" and o1.new_rev == 1

        o2 = gate.commit(s2, write_intents=staged_intents)
        assert o2.committed is False
        assert o2.tier == "tier-3"
        assert o2.new_rev == 1
        assert o2.intents_applied == 0
        assert o2.proposal_id is not None
        assert o2.discord_conflict_payload is not None
        assert o2.discord_conflict_payload["actions"] == [
            "Keep Live",
            "Apply Proposed",
            "Edit Manually",
        ]

        # Live Vault was NOT overwritten
        live_budget = yaml.safe_load((vault_dir / "budget" / "budget.yaml").read_text(encoding="utf-8"))
        assert live_budget["categories"]["food/coffee"]["monthly"] == 60.0

        # Postgres: proposal parked AND zero split-brain DB mutations committed
        with psycopg.connect(isolated_pg_db.admin_dsn, row_factory=dict_row) as conn:
            proposal = conn.execute(
                "SELECT * FROM vault_conflict_proposals WHERE proposal_id = %s",
                (o2.proposal_id,),
            ).fetchone()
            assert proposal is not None
            assert proposal["status"] == "open"
            assert proposal["file_path"] == "budget/budget.yaml"
            assert "60.0" in proposal["diff_text"] and "75.0" in proposal["diff_text"]

            entry = conn.execute(
                "SELECT category FROM ledger_entries WHERE entry_id = %s",
                (entry_id,),
            ).fetchone()
            assert entry["category"] is None
            ann_count = conn.execute(
                "SELECT count(*) AS c FROM entry_annotations WHERE entry_id = %s",
                (entry_id,),
            ).fetchone()["c"]
            assert ann_count == 0
    finally:
        s1.cleanup()
        s2.cleanup()


def test_stale_snapshot_cross_file_validation_retries_once_then_succeeds_or_escalates(
    isolated_pg_db, tmp_path: Path
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    entry_id = _seed_ledger_entry(isolated_pg_db.admin_dsn)
    vault_dir = _copy_vault(tmp_path)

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

    # Case A: mid-flight removal of `transport/fuel` causes stale-snapshot check.md failure
    # on attempt 1 (base_rev=0 < live_rev=1), then attempt 2 re-stages from rev=1 and adapts.
    midflight_done = False

    def adaptive_turn(staged: StagedWorkspace):
        nonlocal midflight_done
        budget = yaml.safe_load((staged.staged_dir / "budget" / "budget.yaml").read_text(encoding="utf-8"))
        chosen_cat = "transport/fuel" if "transport/fuel" in budget["categories"] else "food/dining"
        (staged.staged_dir / "patterns" / "commute-stop.md").write_text(
            f"---\nid: commute-stop\ncategory: {chosen_cat}\npriority: 5\nstatus: active\n"
            "match:\n  original_description:\n    contains: 'COMMUTE STOP'\n---\nAuto.\n",
            encoding="utf-8",
        )
        if not midflight_done:
            # Simulate external concurrent edit removing transport/fuel and bumping vault_state.rev
            midflight_done = True
            live_b = yaml.safe_load((vault_dir / "budget" / "budget.yaml").read_text(encoding="utf-8"))
            del live_b["categories"]["transport/fuel"]
            (vault_dir / "budget" / "budget.yaml").write_text(
                yaml.safe_dump(live_b, sort_keys=False), encoding="utf-8"
            )
            with psycopg.connect(isolated_pg_db.admin_dsn, autocommit=True) as conn:
                conn.execute("UPDATE vault_state SET rev = rev + 1 WHERE id = 1")
        return [
            validate_and_build_intent(
                "annotate",
                {
                    "entry_id": entry_id,
                    "body": f"Committed with {chosen_cat}",
                    "reason": "adaptive retry commit",
                },
                default_run_id=staged.run_id,
            )
        ]

    outcome_a, attempts_a = run_turn_with_stale_retry(
        assembler=assembler,
        commit_gate=gate,
        run_id="run-stale-adapt",
        stage="inquiry",
        turn_fn=adaptive_turn,
    )
    assert attempts_a == 2
    assert outcome_a.committed is True
    assert outcome_a.tier == "tier-1"
    assert outcome_a.new_rev == 2
    assert outcome_a.intents_applied == 1
    assert "category: food/dining" in (vault_dir / "patterns" / "commute-stop.md").read_text(
        encoding="utf-8"
    )

    # Case B: stubborn turn fails even after single retry -> escalates to Tier 3 without committing DB intent
    midflight_b_done = False

    def stubborn_turn(staged: StagedWorkspace):
        nonlocal midflight_b_done
        (staged.staged_dir / "patterns" / "broken-pattern.md").write_text(
            "---\nid: broken-pattern\ncategory: transport/fuel\npriority: 5\nstatus: active\n"
            "match:\n  original_description:\n    contains: 'BROKEN'\n---\nBroken.\n",
            encoding="utf-8",
        )
        if not midflight_b_done:
            midflight_b_done = True
            with psycopg.connect(isolated_pg_db.admin_dsn, autocommit=True) as conn:
                conn.execute("UPDATE vault_state SET rev = rev + 1 WHERE id = 1")
        return [
            validate_and_build_intent(
                "annotate",
                {
                    "entry_id": entry_id,
                    "body": "Must NOT commit on Tier 3 escalation",
                    "reason": "stubborn run",
                },
                default_run_id=staged.run_id,
            )
        ]

    outcome_b, attempts_b = run_turn_with_stale_retry(
        assembler=assembler,
        commit_gate=gate,
        run_id="run-stale-stubborn",
        stage="inquiry",
        turn_fn=stubborn_turn,
    )
    assert attempts_b == 2
    assert outcome_b.committed is False
    assert outcome_b.tier == "tier-3"
    assert outcome_b.intents_applied == 0
    assert outcome_b.proposal_id is not None
    assert not (vault_dir / "patterns" / "broken-pattern.md").exists()

    with psycopg.connect(isolated_pg_db.admin_dsn, row_factory=dict_row) as conn:
        anns = conn.execute(
            "SELECT body FROM entry_annotations WHERE entry_id = %s",
            (entry_id,),
        ).fetchall()
        assert [a["body"] for a in anns] == ["Committed with food/dining"]
