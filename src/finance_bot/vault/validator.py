"""Live-tree check.md validator for the private Vault."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any

import yaml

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


def _check_budget_yaml(vault_root: Path) -> tuple[list[ValidationIssue], set[str]]:
    issues: list[ValidationIssue] = []
    valid_categories: set[str] = set()

    budget_dir = vault_root / "budget"
    if budget_dir.is_dir():
        for yaml_file in sorted(budget_dir.glob("*.y*ml")):
            rel_path = yaml_file.relative_to(vault_root).as_posix()
            try:
                yaml.safe_load(yaml_file.read_text(encoding="utf-8"))
            except yaml.YAMLError as exc:
                issues.append(
                    ValidationIssue(
                        path=rel_path,
                        code="invalid_yaml",
                        message=f"YAML parse error: {exc}",
                    )
                )

    budget_path = budget_dir / "budget.yaml"
    if not budget_path.is_file():
        issues.append(
            ValidationIssue(
                path="budget/budget.yaml",
                code="missing_budget_yaml",
                message="budget/budget.yaml is required",
            )
        )
        return issues, valid_categories

    try:
        data = yaml.safe_load(budget_path.read_text(encoding="utf-8"))
    except yaml.YAMLError:
        return issues, valid_categories

    if not isinstance(data, dict):
        issues.append(
            ValidationIssue(
                path="budget/budget.yaml",
                code="invalid_budget_schema",
                message="budget/budget.yaml root must be a YAML mapping",
            )
        )
        return issues, valid_categories

    categories = data.get("categories")
    if not isinstance(categories, dict) or not categories:
        issues.append(
            ValidationIssue(
                path="budget/budget.yaml",
                code="invalid_budget_schema",
                message="budget/budget.yaml must define a non-empty 'categories' mapping",
            )
        )
        return issues, valid_categories

    for slug, cfg in categories.items():
        if not isinstance(slug, str) or not CATEGORY_SLUG_RE.match(slug):
            issues.append(
                ValidationIssue(
                    path="budget/budget.yaml",
                    code="invalid_category_slug",
                    message=f"category '{slug}' must match two-level 'category/subcategory' slug",
                )
            )
        else:
            valid_categories.add(slug)

        if not isinstance(cfg, dict):
            issues.append(
                ValidationIssue(
                    path="budget/budget.yaml",
                    code="invalid_category_config",
                    message=f"category '{slug}' config must be a mapping",
                )
            )
            continue

        bucket = cfg.get("bucket")
        if bucket not in VALID_BUCKETS:
            issues.append(
                ValidationIssue(
                    path="budget/budget.yaml",
                    code="invalid_category_bucket",
                    message=f"category '{slug}' has invalid bucket '{bucket}' (expected one of {sorted(VALID_BUCKETS)})",
                )
            )

    return issues, valid_categories


def _canonical_match_key(match_obj: dict[str, Any]) -> str:
    return json.dumps(match_obj, sort_keys=True, separators=(",", ":"))


def _check_patterns(vault_root: Path, valid_categories: set[str]) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    patterns_dir = vault_root / "patterns"
    if not patterns_dir.is_dir():
        return issues

    seen_ids: dict[str, str] = {}
    # (priority, canonical_match_json) -> (category, rel_path, pattern_id)
    active_predicates: dict[tuple[int, str], tuple[str, str, str]] = {}

    for pattern_file in sorted(patterns_dir.glob("*.md")):
        rel_path = pattern_file.relative_to(vault_root).as_posix()
        text = pattern_file.read_text(encoding="utf-8")
        fm, _, err = parse_markdown_frontmatter(text)
        if err is not None or fm is None:
            issues.append(
                ValidationIssue(
                    path=rel_path,
                    code="invalid_frontmatter",
                    message=err or "invalid frontmatter",
                )
            )
            continue

        pattern_id = fm.get("id")
        if not isinstance(pattern_id, str) or not pattern_id.strip():
            issues.append(
                ValidationIssue(
                    path=rel_path,
                    code="missing_pattern_id",
                    message="pattern frontmatter requires non-empty string 'id'",
                )
            )
        else:
            pid = pattern_id.strip()
            if pid in seen_ids:
                issues.append(
                    ValidationIssue(
                        path=rel_path,
                        code="duplicate_pattern_id",
                        message=f"duplicate pattern id '{pid}' (already defined in {seen_ids[pid]})",
                    )
                )
            else:
                seen_ids[pid] = rel_path

        category = fm.get("category")
        if not isinstance(category, str) or not category.strip():
            issues.append(
                ValidationIssue(
                    path=rel_path,
                    code="missing_category",
                    message="pattern frontmatter requires non-empty 'category'",
                )
            )
        elif valid_categories and category not in valid_categories:
            issues.append(
                ValidationIssue(
                    path=rel_path,
                    code="unknown_category",
                    message=f"pattern category '{category}' does not exist in live budget/budget.yaml",
                )
            )

        status = fm.get("status", "active")
        if status not in VALID_PATTERN_STATUSES:
            issues.append(
                ValidationIssue(
                    path=rel_path,
                    code="invalid_status",
                    message=f"invalid pattern status '{status}'",
                )
            )

        priority_raw = fm.get("priority", 0)
        if isinstance(priority_raw, bool) or not isinstance(priority_raw, int):
            issues.append(
                ValidationIssue(
                    path=rel_path,
                    code="invalid_priority",
                    message=f"pattern priority must be an integer, got {priority_raw!r}",
                )
            )
            priority = 0
        else:
            priority = priority_raw

        match_cfg = fm.get("match")
        if match_cfg is not None:
            if not isinstance(match_cfg, dict):
                issues.append(
                    ValidationIssue(
                        path=rel_path,
                        code="invalid_match",
                        message="'match' must be a YAML mapping",
                    )
                )
                continue

            for field_name in TEXT_PREDICATE_FIELDS:
                pred = match_cfg.get(field_name)
                if isinstance(pred, dict) and "regex" in pred:
                    regex_val = pred["regex"]
                    if not isinstance(regex_val, str):
                        issues.append(
                            ValidationIssue(
                                path=rel_path,
                                code="invalid_regex",
                                message=f"{field_name}.regex must be a string",
                            )
                        )
                    else:
                        try:
                            re.compile(regex_val)
                        except re.error as exc:
                            issues.append(
                                ValidationIssue(
                                    path=rel_path,
                                    code="invalid_regex",
                                    message=f"invalid regex in {field_name}: {exc}",
                                )
                            )

            if status == "active" and isinstance(category, str) and category.strip():
                key = (priority, _canonical_match_key(match_cfg))
                if key in active_predicates:
                    prev_cat, prev_path, prev_id = active_predicates[key]
                    if prev_cat != category:
                        issues.append(
                            ValidationIssue(
                                path=rel_path,
                                code="contradictory_patterns",
                                message=(
                                    f"active pattern contradicts '{prev_id}' ({prev_path}) "
                                    f"with same priority={priority} and match predicates "
                                    f"but different category ('{category}' vs '{prev_cat}')"
                                ),
                            )
                        )
                else:
                    active_predicates[key] = (category, rel_path, str(pattern_id or rel_path))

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
        root = Path(vault_root)
        issues: list[ValidationIssue] = []

        issues.extend(_check_keep_out_hygiene(root))
        budget_issues, valid_categories = _check_budget_yaml(root)
        issues.extend(budget_issues)
        issues.extend(_check_patterns(root, valid_categories))

        for check in self._extra_checks:
            issues.extend(check(root))

        return ValidationResult(ok=len(issues) == 0, issues=tuple(issues))
