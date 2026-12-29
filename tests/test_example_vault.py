"""Tests validating the public synthetic example Vault fixture."""

from __future__ import annotations

from pathlib import Path

import yaml

from finance_bot.config import repo_root

EXAMPLE_VAULT_DIR = repo_root() / "examples" / "vault"
VALID_BUCKETS = {"fixed", "variable", "goal", "debt_payoff"}
TEXT_PREDICATE_KEYS = {"original_description", "plaid_name", "merchant_name"}


def _parse_frontmatter(path: Path) -> tuple[dict, str]:
    raw = path.read_text(encoding="utf-8")
    assert raw.startswith("---\n"), f"{path} must start with YAML frontmatter"
    _, rest = raw.split("---\n", 1)
    fm_text, body = rest.split("\n---\n", 1)
    return yaml.safe_load(fm_text), body


def test_example_vault_structure_and_valid_yaml() -> None:
    assert EXAMPLE_VAULT_DIR.is_dir()
    assert (EXAMPLE_VAULT_DIR / "_meta" / "keep-out.txt").is_file()
    assert (EXAMPLE_VAULT_DIR / "budget" / "budget.yaml").is_file()
    assert (EXAMPLE_VAULT_DIR / "budget" / "rules.yaml").is_file()
    assert (EXAMPLE_VAULT_DIR / "budget" / "README.md").is_file()
    assert (EXAMPLE_VAULT_DIR / "patterns").is_dir()

    budget = yaml.safe_load(
        (EXAMPLE_VAULT_DIR / "budget" / "budget.yaml").read_text(encoding="utf-8")
    )
    assert isinstance(budget["categories"], dict)
    assert len(budget["categories"]) >= 4
    for slug, cfg in budget["categories"].items():
        assert "/" in slug, f"Category slug must be two-level category/subcategory: {slug}"
        assert cfg["bucket"] in VALID_BUCKETS

    rules = yaml.safe_load(
        (EXAMPLE_VAULT_DIR / "budget" / "rules.yaml").read_text(encoding="utf-8")
    )
    assert rules["inquiry_thresholds"]["unmatched_posted_amount"] > 0


def test_example_vault_patterns_reference_valid_budget_categories() -> None:
    budget = yaml.safe_load(
        (EXAMPLE_VAULT_DIR / "budget" / "budget.yaml").read_text(encoding="utf-8")
    )
    categories = set(budget["categories"].keys())

    pattern_files = sorted((EXAMPLE_VAULT_DIR / "patterns").glob("*.md"))
    assert len(pattern_files) >= 1

    seen_ids: set[str] = set()
    for pfile in pattern_files:
        fm, body = _parse_frontmatter(pfile)
        assert fm["id"] not in seen_ids
        seen_ids.add(fm["id"])
        assert fm["category"] in categories
        assert fm["merchant_display"]
        assert fm["status"] in {"active", "disabled"}
        match = fm.get("match", {})
        assert any(k in match for k in TEXT_PREDICATE_KEYS)
        assert body.strip()


def test_example_vault_contains_no_keep_out_secret_markers() -> None:
    keep_out_path = EXAMPLE_VAULT_DIR / "_meta" / "keep-out.txt"
    markers = [
        line.strip()
        for line in keep_out_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert markers

    for file_path in EXAMPLE_VAULT_DIR.rglob("*"):
        if not file_path.is_file() or file_path == keep_out_path:
            continue
        content = file_path.read_text(encoding="utf-8")
        for marker in markers:
            assert marker not in content, f"Forbidden marker {marker!r} found in {file_path}"
