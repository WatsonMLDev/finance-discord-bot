"""Live-tree check.md validator for the private Vault."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any

import yaml

from finance_bot.budget.config import validate_budget_and_rules
from finance_bot.workspace.assembler import snapshot_vault_tree

CATEGORY_SLUG_RE = re.compile(r"^[a-z0-9-]+/[a-z0-9-]+$")
VALID_BUCKETS: frozenset[str] = frozenset({"fixed", "variable", "goal", "debt_payoff"})
VALID_PATTERN_STATUSES: frozenset[str] = frozenset({"active", "disabled"})
TEXT_PREDICATE_FIELDS: tuple[str, ...] = (
    "original_description",
    "plaid_name",
    "merchant_name",
)


@dataclass(frozen=True)
class ValidationIssue:
    """Single validation failure reported by VaultValidator."""

    path: str
    code: str
    message: str


@dataclass(frozen=True)
class ValidationResult:
    """Aggregated result of validating a Vault tree."""

    ok: bool
    issues: tuple[ValidationIssue, ...]

    def summary(self) -> str:
        if self.ok:
            return "ok"
        return "; ".join(f"{i.path}: [{i.code}] {i.message}" for i in self.issues)


ValidatorCheck = Callable[[Path], Sequence[ValidationIssue]]


def parse_markdown_frontmatter(text: str) -> tuple[dict[str, Any] | None, str, str | None]:
    """Parse YAML frontmatter delimited by `---` lines.

    Returns (frontmatter_dict_or_none, body, error_message_or_none).
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None, text, "missing opening YAML frontmatter delimiter '---'"

    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return None, text, "missing closing YAML frontmatter delimiter '---'"

    raw_yaml = "\n".join(lines[1:end_idx])
    body = "\n".join(lines[end_idx + 1 :])
    try:
        parsed = yaml.safe_load(raw_yaml)
    except yaml.YAMLError as exc:
        return None, body, f"invalid YAML frontmatter: {exc}"

    if not isinstance(parsed, dict):
        return None, body, "YAML frontmatter must be a mapping"
    return parsed, body, None


def _load_keep_out_markers(vault_root: Path) -> list[str]:
    keep_out = vault_root / "_meta" / "keep-out.txt"
    if not keep_out.is_file():
        return []
    markers: list[str] = []
    for line in keep_out.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        markers.append(stripped)
    return markers


def _check_keep_out_hygiene(vault_root: Path) -> list[ValidationIssue]:
    markers = _load_keep_out_markers(vault_root)
    if not markers:
        return []

    issues: list[ValidationIssue] = []
    _, contents = snapshot_vault_tree(vault_root)
    for rel_path, text in contents.items():
        if rel_path == "_meta/keep-out.txt":
            continue
        for marker in markers:
            if marker in text:
                issues.append(
                    ValidationIssue(
                        path=rel_path,
                        code="keep_out_violation",
                        message=f"forbidden secret marker '{marker}' found in {rel_path}",
                    )
                )
    return issues


class VaultValidator:
    """Extensible live-tree check.md validator for the private Vault."""

    def __init__(self, extra_checks: Sequence[ValidatorCheck] = ()) -> None:
        self._extra_checks: list[ValidatorCheck] = list(extra_checks)

    def register_check(self, check: ValidatorCheck) -> None:
        """Register an additional Vault validation check (e.g., from #17 or #18)."""
        self._extra_checks.append(check)

    def validate(self, vault_root: Path | str) -> ValidationResult:
        """Validate the complete Vault tree at vault_root."""
        from finance_bot.patterns.validation import validate_patterns_dir

        root = Path(vault_root)
        issues: list[ValidationIssue] = []

        issues.extend(_check_keep_out_hygiene(root))
        budget_issues, valid_categories = validate_budget_and_rules(root)
        issues.extend(budget_issues)
        issues.extend(validate_patterns_dir(root, valid_categories))

        for check in self._extra_checks:
            issues.extend(check(root))

        return ValidationResult(ok=len(issues) == 0, issues=tuple(issues))
