"""Cross-file check.md validation for Vault/patterns/*.md (ADR 0005)."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any

from finance_bot.patterns.models import (
    ALLOWED_MATCH_FIELDS,
    TEXT_PREDICATE_FIELDS,
    VALID_PATTERN_STATUSES,
    PatternMatchSpec,
    RecognitionPattern,
    TextPredicate,
)

if TYPE_CHECKING:
    from finance_bot.vault.validator import ValidationIssue


def _text_predicates_overlap(a: TextPredicate | None, b: TextPredicate | None) -> bool:
    """Return True if two text predicates on the same field could match the same string."""
    if a is None or b is None:
        # One side doesn't constrain this field -> can overlap with anything
        return True
    if a.contains is not None and b.contains is not None:
        ca, cb = a.contains.casefold(), b.contains.casefold()
        return ca in cb or cb in ca
    if a.regex is not None and b.regex is not None:
        return a.regex == b.regex
    if a.contains is not None and b.regex is not None:
        return re.search(b.regex, a.contains, re.IGNORECASE) is not None
    if b.contains is not None and a.regex is not None:
        return re.search(a.regex, b.contains, re.IGNORECASE) is not None
    return False


def _amount_ranges_overlap(
    min_a: Decimal | None,
    max_a: Decimal | None,
    min_b: Decimal | None,
    max_b: Decimal | None,
) -> bool:
    if max_a is not None and min_b is not None and max_a < min_b:
        return False
    if max_b is not None and min_a is not None and max_b < min_a:
        return False
    return True


def _patterns_can_contradict(a: RecognitionPattern, b: RecognitionPattern) -> bool:
    """Return True if two active patterns have equal priority, equal specificity,
    different categories, and overlapping (non-disjoint) predicates.
    """
    if a.priority != b.priority:
        return False
    if a.category == b.category:
        return False
    if a.match.specificity != b.match.specificity:
        return False

    ma, mb = a.match, b.match

    # Exact-equality scalar predicates that differ make the two patterns disjoint
    if (
        ma.payment_channel is not None
        and mb.payment_channel is not None
        and ma.payment_channel.strip().casefold() != mb.payment_channel.strip().casefold()
    ):
        return False
    if (
        ma.linked_account_id is not None
        and mb.linked_account_id is not None
        and ma.linked_account_id != mb.linked_account_id
    ):
        return False
    if (
        ma.account_mask is not None
        and mb.account_mask is not None
        and ma.account_mask != mb.account_mask
    ):
        return False

    # Disjoint numeric ranges make the two patterns mutually exclusive
    if not _amount_ranges_overlap(
        ma.amount_min, ma.amount_max, mb.amount_min, mb.amount_max
    ):
        return False

    # For text predicates: require at least one shared text field where predicates overlap,
    # and no shared text field where they are obviously disjoint.
    shared_text_field = False
    for field_name in TEXT_PREDICATE_FIELDS:
        pa: TextPredicate | None = getattr(ma, field_name)
        pb: TextPredicate | None = getattr(mb, field_name)
        if pa is not None and pb is not None:
            shared_text_field = True
            if not _text_predicates_overlap(pa, pb):
                return False

    return shared_text_field


def validate_patterns_dir(
    vault_root: Path,
    valid_categories: set[str],
) -> list[ValidationIssue]:
    """Validate all Vault/patterns/*.md files against ADR 0005 hard rules."""
    from finance_bot.vault.validator import ValidationIssue, parse_markdown_frontmatter

    issues: list[ValidationIssue] = []
    patterns_dir = vault_root / "patterns"
    if not patterns_dir.is_dir():
        return issues

    seen_ids: dict[str, str] = {}
    parsed_active: list[RecognitionPattern] = []

    for pattern_file in sorted(patterns_dir.glob("*.md")):
        rel_path = pattern_file.relative_to(vault_root).as_posix()
        text = pattern_file.read_text(encoding="utf-8")
        fm, body, err = parse_markdown_frontmatter(text)
        if err is not None or fm is None:
            issues.append(
                ValidationIssue(
                    path=rel_path,
                    code="invalid_frontmatter",
                    message=err or "invalid frontmatter",
                )
            )
            continue

        file_has_error = False

        pattern_id = fm.get("id")
        pid = ""
        if not isinstance(pattern_id, str) or not pattern_id.strip():
            file_has_error = True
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
                file_has_error = True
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
        cat = ""
        if not isinstance(category, str) or not category.strip():
            file_has_error = True
            issues.append(
                ValidationIssue(
                    path=rel_path,
                    code="missing_category",
                    message="pattern frontmatter requires non-empty 'category'",
                )
            )
        else:
            cat = category.strip()
            if valid_categories and cat not in valid_categories:
                file_has_error = True
                issues.append(
                    ValidationIssue(
                        path=rel_path,
                        code="unknown_category",
                        message=f"pattern category '{cat}' does not exist in live budget/budget.yaml",
                    )
                )

        status = fm.get("status", "active")
        if status not in VALID_PATTERN_STATUSES:
            file_has_error = True
            issues.append(
                ValidationIssue(
                    path=rel_path,
                    code="invalid_status",
                    message=f"invalid pattern status '{status}'",
                )
            )

        priority_raw = fm.get("priority", 0)
        if isinstance(priority_raw, bool) or not isinstance(priority_raw, int):
            file_has_error = True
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

        treat_as_transfer = fm.get("treat_as_transfer", False)
        if not isinstance(treat_as_transfer, bool):
            file_has_error = True
            issues.append(
                ValidationIssue(
                    path=rel_path,
                    code="invalid_treat_as_transfer",
                    message="treat_as_transfer must be a boolean",
                )
            )

        default_flag = fm.get("default_flag")
        if default_flag is not None and (not isinstance(default_flag, str) or not default_flag.strip()):
            file_has_error = True
            issues.append(
                ValidationIssue(
                    path=rel_path,
                    code="invalid_default_flag",
                    message="default_flag must be a non-empty string when provided",
                )
            )

        match_cfg = fm.get("match")
        if match_cfg is None:
            file_has_error = True
            issues.append(
                ValidationIssue(
                    path=rel_path,
                    code="missing_match",
                    message="pattern frontmatter requires a 'match' mapping",
                )
            )
            continue
        if not isinstance(match_cfg, dict):
            file_has_error = True
            issues.append(
                ValidationIssue(
                    path=rel_path,
                    code="invalid_match",
                    message="'match' must be a YAML mapping",
                )
            )
            continue

        unknown_fields = set(match_cfg.keys()) - ALLOWED_MATCH_FIELDS
        if unknown_fields:
            file_has_error = True
            issues.append(
                ValidationIssue(
                    path=rel_path,
                    code="invalid_match_field",
                    message=f"unsupported match predicate fields: {sorted(unknown_fields)}",
                )
            )

        parsed_text_preds: dict[str, TextPredicate | None] = {}
        for field_name in TEXT_PREDICATE_FIELDS:
            raw_pred = match_cfg.get(field_name)
            if raw_pred is None:
                parsed_text_preds[field_name] = None
                continue
            if not isinstance(raw_pred, dict):
                file_has_error = True
                issues.append(
                    ValidationIssue(
                        path=rel_path,
                        code="invalid_text_predicate",
                        message=f"match.{field_name} must be a mapping with 'contains' or 'regex'",
                    )
                )
                parsed_text_preds[field_name] = None
                continue

            has_contains = "contains" in raw_pred and raw_pred["contains"] is not None
            has_regex = "regex" in raw_pred and raw_pred["regex"] is not None
            if has_contains == has_regex:
                file_has_error = True
                issues.append(
                    ValidationIssue(
                        path=rel_path,
                        code="invalid_text_predicate",
                        message=f"match.{field_name} requires exactly one of 'contains' or 'regex'",
                    )
                )
                parsed_text_preds[field_name] = None
                continue

            if has_regex:
                regex_val = raw_pred["regex"]
                if not isinstance(regex_val, str) or not regex_val:
                    file_has_error = True
                    issues.append(
                        ValidationIssue(
                            path=rel_path,
                            code="invalid_regex",
                            message=f"{field_name}.regex must be a non-empty string",
                        )
                    )
                    parsed_text_preds[field_name] = None
                    continue
                try:
                    re.compile(regex_val)
                except re.error as exc:
                    file_has_error = True
                    issues.append(
                        ValidationIssue(
                            path=rel_path,
                            code="invalid_regex",
                            message=f"invalid regex in {field_name}: {exc}",
                        )
                    )
                    parsed_text_preds[field_name] = None
                    continue
                parsed_text_preds[field_name] = TextPredicate(regex=regex_val)
            else:
                contains_val = raw_pred["contains"]
                if not isinstance(contains_val, str) or not contains_val:
                    file_has_error = True
                    issues.append(
                        ValidationIssue(
                            path=rel_path,
                            code="invalid_text_predicate",
                            message=f"{field_name}.contains must be a non-empty string",
                        )
                    )
                    parsed_text_preds[field_name] = None
                    continue
                parsed_text_preds[field_name] = TextPredicate(contains=contains_val)

        if not any(parsed_text_preds.values()):
            # Only report missing_text_predicate if we didn't already fail on a malformed text predicate
            has_any_text_key = any(match_cfg.get(f) is not None for f in TEXT_PREDICATE_FIELDS)
            if not has_any_text_key:
                file_has_error = True
                issues.append(
                    ValidationIssue(
                        path=rel_path,
                        code="missing_text_predicate",
                        message=(
                            "pattern match requires at least one text predicate "
                            "(original_description, plaid_name, or merchant_name)"
                        ),
                    )
                )

        def _parse_opt_amount(key: str) -> Decimal | None:
            nonlocal file_has_error
            raw = match_cfg.get(key)
            if raw is None:
                return None
            if isinstance(raw, bool) or not isinstance(raw, (int, float, Decimal, str)):
                file_has_error = True
                issues.append(
                    ValidationIssue(
                        path=rel_path,
                        code="invalid_amount_bound",
                        message=f"match.{key} must be numeric, got {raw!r}",
                    )
                )
                return None
            try:
                return Decimal(str(raw))
            except InvalidOperation:
                file_has_error = True
                issues.append(
                    ValidationIssue(
                        path=rel_path,
                        code="invalid_amount_bound",
                        message=f"match.{key} is not a valid decimal: {raw!r}",
                    )
                )
                return None

        amount_min = _parse_opt_amount("amount_min")
        amount_max = _parse_opt_amount("amount_max")
        if amount_min is not None and amount_max is not None and amount_min > amount_max:
            file_has_error = True
            issues.append(
                ValidationIssue(
                    path=rel_path,
                    code="invalid_amount_range",
                    message=f"match.amount_min ({amount_min}) must be <= match.amount_max ({amount_max})",
                )
            )

        scalar_vals: dict[str, str | None] = {}
        for scalar_key in ("payment_channel", "linked_account_id", "account_mask"):
            raw = match_cfg.get(scalar_key)
            if raw is None:
                scalar_vals[scalar_key] = None
            elif not isinstance(raw, str) or not raw.strip():
                file_has_error = True
                issues.append(
                    ValidationIssue(
                        path=rel_path,
                        code="invalid_match_field",
                        message=f"match.{scalar_key} must be a non-empty string",
                    )
                )
                scalar_vals[scalar_key] = None
            else:
                scalar_vals[scalar_key] = raw.strip()

        if not file_has_error and status == "active":
            spec = PatternMatchSpec(
                original_description=parsed_text_preds["original_description"],
                plaid_name=parsed_text_preds["plaid_name"],
                merchant_name=parsed_text_preds["merchant_name"],
                payment_channel=scalar_vals["payment_channel"],
                linked_account_id=scalar_vals["linked_account_id"],
                account_mask=scalar_vals["account_mask"],
                amount_min=amount_min,
                amount_max=amount_max,
            )
            pat = RecognitionPattern(
                id=pid,
                category=cat,
                merchant_display=fm.get("merchant_display"),
                match=spec,
                priority=priority,
                status="active",
                default_flag=default_flag.strip() if isinstance(default_flag, str) else None,
                treat_as_transfer=treat_as_transfer,
                rationale=body.strip(),
                rel_path=rel_path,
            )
            for prev in parsed_active:
                if _patterns_can_contradict(prev, pat):
                    issues.append(
                        ValidationIssue(
                            path=rel_path,
                            code="contradictory_patterns",
                            message=(
                                f"active pattern '{pat.id}' contradicts '{prev.id}' ({prev.rel_path}) "
                                f"with equal priority={priority}, specificity={spec.specificity}, "
                                f"and overlapping predicates mapping to different categories "
                                f"('{pat.category}' vs '{prev.category}')"
                            ),
                        )
                    )
            parsed_active.append(pat)

    return issues
