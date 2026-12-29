"""Tests for the staged ICM workspace assembler."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil

import psycopg
import pytest

from finance_bot.db.migrations import apply_migrations
from finance_bot.workspace import StagedWorkspace, WorkspaceAssembler

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_VAULT = REPO_ROOT / "examples" / "vault"
METHOD_DIR = REPO_ROOT / "method"


def _copy_example_vault(tmp_path: Path) -> Path:
    vault_dir = tmp_path / "private-vault"
    shutil.copytree(EXAMPLE_VAULT, vault_dir)
    return vault_dir


def test_workspace_assembler_stages_snapshot_records_hashes_and_hides_host_paths(
    isolated_pg_db, tmp_path: Path
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    with psycopg.connect(isolated_pg_db.admin_dsn, autocommit=True) as conn:
        conn.execute("UPDATE vault_state SET rev = 7 WHERE id = 1")

    vault_dir = _copy_example_vault(tmp_path)
    assembler = WorkspaceAssembler(
        vault_dir=vault_dir,
        method_dir=METHOD_DIR,
        admin_dsn=isolated_pg_db.admin_dsn,
        staging_root=tmp_path / "staging",
    )

    staged = assembler.stage(
        run_id="run-stage-1",
        stage="inquiry",
        ledger_context={"unexplained_count": 2, "entries": [{"entry_id": "e-1"}]},
    )
    try:
        assert isinstance(staged, StagedWorkspace)
        assert staged.base_rev == 7
        assert staged.run_id == "run-stage-1"
        assert staged.stage == "inquiry"

        # Expected Vault files are copied into staged_dir and hashed accurately
        budget_rel = "budget/budget.yaml"
        assert budget_rel in staged.base_hashes
        expected_hash = hashlib.sha256(
            (vault_dir / budget_rel).read_bytes()
        ).hexdigest()
        assert staged.base_hashes[budget_rel] == expected_hash
        assert "patterns/acme-coffee-roasters.md" in staged.base_hashes
        assert "_meta/keep-out.txt" in staged.base_hashes

        # Method files are present and read-only; NOT tracked in Vault base_hashes
        assert (staged.staged_dir / "method" / "AGENTS.md").is_file()
        assert (staged.staged_dir / "method" / "CONTEXT.md").is_file()
        assert (staged.staged_dir / "method" / "check.md").is_file()
        assert (staged.staged_dir / "method" / "_tools" / "ledger_query.py").is_file()
        assert not any(p.startswith("method/") for p in staged.base_hashes)

        # Attempting to write to staged read-only method file fails
        with pytest.raises(PermissionError):
            (staged.staged_dir / "method" / "AGENTS.md").write_text("tamper", encoding="utf-8")

        # Projected ledger context is present and hides host paths
        ctx_file = staged.staged_dir / "context" / "ledger_context.json"
        assert ctx_file.is_file()
        ctx_raw = ctx_file.read_text(encoding="utf-8")
        assert str(vault_dir) not in ctx_raw
        assert str(METHOD_DIR) not in ctx_raw
        assert str(staged.staged_dir) not in ctx_raw
        ctx_data = json.loads(ctx_raw)
        assert ctx_data["stage"] == "inquiry"
        assert ctx_data["vault_rev"] == 7
        assert ctx_data["ledger"]["unexplained_count"] == 2

        # Snapshot isolation: mutating live Vault after staging does not affect staged snapshot
        (vault_dir / "budget" / "README.md").write_text("Live mid-flight edit\n", encoding="utf-8")
        assert (staged.staged_dir / "budget" / "README.md").read_text(
            encoding="utf-8"
        ) != "Live mid-flight edit\n"

        # Diff detection: add, modify, delete
        assert staged.compute_diff().is_empty
        (staged.staged_dir / "patterns" / "new-rule.md").write_text(
            "---\nid: new-rule\ncategory: food/coffee\n---\nNew\n",
            encoding="utf-8",
        )
        (staged.staged_dir / "budget" / "README.md").write_text(
            "Updated in sandbox\n", encoding="utf-8"
        )
        (staged.staged_dir / "patterns" / "monthly-cloud-storage.md").unlink()

        diff = staged.compute_diff()
        assert not diff.is_empty
        assert "patterns/new-rule.md" in diff.added
        assert "budget/README.md" in diff.modified
        assert "patterns/monthly-cloud-storage.md" in diff.deleted
    finally:
        staged.cleanup()
        assert not staged.staged_dir.exists()
