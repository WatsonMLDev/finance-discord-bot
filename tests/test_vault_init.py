"""Tests for idempotent Vault bootstrapping from Method templates."""

from __future__ import annotations

from pathlib import Path

import yaml

from finance_bot.cli import main as cli_main
from finance_bot.vault.init import init_vault
from tests.conftest import IsolatedDatabase


def test_init_vault_creates_expected_structure_from_method_templates(tmp_path: Path) -> None:
    vault_dir = tmp_path / "my-private-vault"

    result = init_vault(vault_dir)

    assert (vault_dir / "_meta" / "keep-out.txt").is_file()
    assert (vault_dir / "budget" / "budget.yaml").is_file()
    assert (vault_dir / "budget" / "rules.yaml").is_file()
    assert (vault_dir / "budget" / "README.md").is_file()
    assert (vault_dir / "patterns").is_dir()

    assert len(result.created) >= 4
    assert result.skipped == []

    # Verify keep-out markers include credential prefixes
    keep_out = (vault_dir / "_meta" / "keep-out.txt").read_text(encoding="utf-8")
    for marker in ("PLAID_", "DISCORD_TOKEN", "DATABASE_URL"):
        assert marker in keep_out

    # Verify YAML templates parse cleanly with expected structure
    budget_data = yaml.safe_load((vault_dir / "budget" / "budget.yaml").read_text(encoding="utf-8"))
    assert isinstance(budget_data, dict)
    assert "income" in budget_data
    assert "categories" in budget_data

    rules_data = yaml.safe_load((vault_dir / "budget" / "rules.yaml").read_text(encoding="utf-8"))
    assert isinstance(rules_data, dict)
    assert "inquiry_thresholds" in rules_data


def test_init_vault_is_idempotent_and_never_overwrites_existing_files(tmp_path: Path) -> None:
    vault_dir = tmp_path / "existing-vault"
    init_vault(vault_dir)

    budget_path = vault_dir / "budget" / "budget.yaml"
    custom_budget = "# user customized budget\nincome:\n  monthly_net: 5000\ncategories: {}\n"
    budget_path.write_text(custom_budget, encoding="utf-8")

    custom_pattern = vault_dir / "patterns" / "custom-rule.md"
    custom_pattern.write_text("---\nid: custom-rule\n---\nUser note\n", encoding="utf-8")

    # Delete one file to verify partial backfill still restores missing files
    readme_path = vault_dir / "budget" / "README.md"
    readme_path.unlink()

    second = init_vault(vault_dir)

    # Modified file preserved untouched
    assert budget_path.read_text(encoding="utf-8") == custom_budget
    # User-added pattern untouched
    assert custom_pattern.is_file()
    # Missing template file restored
    assert readme_path.is_file()
    assert Path("budget/README.md") in second.created
    assert Path("budget/budget.yaml") in second.skipped


def test_cli_vault_init_and_db_migrate(
    tmp_path: Path,
    isolated_pg_db: IsolatedDatabase,
) -> None:
    vault_dir = tmp_path / "cli-vault"

    exit_code_vault = cli_main(["vault", "init", "--vault-dir", str(vault_dir)])
    assert exit_code_vault == 0
    assert (vault_dir / "budget" / "budget.yaml").is_file()

    exit_code_db = cli_main(
        [
            "db",
            "migrate",
            "--database-url",
            isolated_pg_db.admin_dsn,
            "--ro-role",
            isolated_pg_db.ro_role,
            "--ro-password",
            isolated_pg_db.ro_password,
        ]
    )
    assert exit_code_db == 0
