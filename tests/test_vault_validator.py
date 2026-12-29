"""Tests for the live-tree check.md VaultValidator."""

from __future__ import annotations

from pathlib import Path
import shutil

from finance_bot.vault.validator import ValidationIssue, VaultValidator

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_VAULT = REPO_ROOT / "examples" / "vault"


def _copy_vault(tmp_path: Path) -> Path:
    dest = tmp_path / "vault"
    shutil.copytree(EXAMPLE_VAULT, dest)
    return dest


def test_validator_passes_clean_example_vault(tmp_path: Path) -> None:
    vault = _copy_vault(tmp_path)
    result = VaultValidator().validate(vault)
    assert result.ok is True
    assert result.issues == ()


def test_validator_catches_keep_out_secret_markers(tmp_path: Path) -> None:
    vault = _copy_vault(tmp_path)
    (vault / "budget" / "README.md").write_text(
        "My key is GEMINI_API_KEY=abc123\n", encoding="utf-8"
    )
    result = VaultValidator().validate(vault)
    assert result.ok is False
    assert any(i.code == "keep_out_violation" and i.path == "budget/README.md" for i in result.issues)


def test_validator_catches_invalid_budget_yaml_and_category_slugs(tmp_path: Path) -> None:
    vault = _copy_vault(tmp_path)
    (vault / "budget" / "budget.yaml").write_text(
        "categories:\n  BadSlug:\n    bucket: bogus\n    monthly: 10\n",
        encoding="utf-8",
    )
    result = VaultValidator().validate(vault)
    assert result.ok is False
    codes = {i.code for i in result.issues}
    assert "invalid_category_slug" in codes
    assert "invalid_category_bucket" in codes

    # Syntax error in rules.yaml
    vault2 = _copy_vault(tmp_path / "v2")
    (vault2 / "budget" / "rules.yaml").write_text("bad: [unclosed\n", encoding="utf-8")
    res2 = VaultValidator().validate(vault2)
    assert res2.ok is False
    assert any(i.code == "invalid_yaml" and i.path == "budget/rules.yaml" for i in res2.issues)


def test_validator_catches_pattern_frontmatter_category_duplicate_id_regex_and_contradictions(
    tmp_path: Path,
) -> None:
    # 1. Unknown category
    vault = _copy_vault(tmp_path / "v1")
    (vault / "patterns" / "bad-cat.md").write_text(
        "---\nid: bad-cat\ncategory: food/does-not-exist\nstatus: active\n"
        "match:\n  original_description:\n    contains: 'FOO'\n---\nNote.\n",
        encoding="utf-8",
    )
    res = VaultValidator().validate(vault)
    assert res.ok is False
    assert any(i.code == "unknown_category" for i in res.issues)

    # 2. Duplicate pattern id
    vault2 = _copy_vault(tmp_path / "v2")
    (vault2 / "patterns" / "dup.md").write_text(
        "---\nid: acme-coffee-roasters\ncategory: food/coffee\nstatus: active\n"
        "match:\n  original_description:\n    contains: 'OTHER'\n---\nDup.\n",
        encoding="utf-8",
    )
    res2 = VaultValidator().validate(vault2)
    assert res2.ok is False
    assert any(i.code == "duplicate_pattern_id" for i in res2.issues)

    # 3. Invalid regex
    vault3 = _copy_vault(tmp_path / "v3")
    (vault3 / "patterns" / "bad-re.md").write_text(
        "---\nid: bad-re\ncategory: food/coffee\nstatus: active\n"
        "match:\n  original_description:\n    regex: '[unclosed'\n---\nBad regex.\n",
        encoding="utf-8",
    )
    res3 = VaultValidator().validate(vault3)
    assert res3.ok is False
    assert any(i.code == "invalid_regex" for i in res3.issues)

    # 4. Equal-priority contradictory active predicates
    vault4 = _copy_vault(tmp_path / "v4")
    (vault4 / "patterns" / "conflict-coffee.md").write_text(
        "---\nid: conflict-coffee\ncategory: food/dining\npriority: 10\nstatus: active\n"
        "match:\n  original_description:\n    contains: 'ACME COFFEE'\n  amount_max: 35.00\n---\nConflict.\n",
        encoding="utf-8",
    )
    res4 = VaultValidator().validate(vault4)
    assert res4.ok is False
    assert any(i.code == "contradictory_patterns" for i in res4.issues)


def test_validator_supports_extensible_custom_checks(tmp_path: Path) -> None:
    vault = _copy_vault(tmp_path)
    validator = VaultValidator()

    def custom_check(root: Path) -> list[ValidationIssue]:
        return [ValidationIssue(path="budget/budget.yaml", code="custom_rule", message="custom fail")]

    validator.register_check(custom_check)
    res = validator.validate(vault)
    assert res.ok is False
    assert len(res.issues) == 1
    assert res.issues[0].code == "custom_rule"
