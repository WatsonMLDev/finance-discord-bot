"""Recognition Pattern data model, Markdown frontmatter parser, and serializer (ADR 0005)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
from typing import Any, Literal

import yaml

from finance_bot.vault.validator import parse_markdown_frontmatter

TEXT_PREDICATE_FIELDS: tuple[str, ...] = (
    "original_description",
    "plaid_name",
    "merchant_name",
)
ALLOWED_MATCH_FIELDS: frozenset[str] = frozenset(
    {
        "original_description",
        "plaid_name",
        "merchant_name",
        "payment_channel",
        "linked_account_id",
        "account_mask",
        "amount_min",
        "amount_max",
    }
)
VALID_PATTERN_STATUSES: frozenset[str] = frozenset({"active", "disabled"})


@dataclass(frozen=True)
class TextPredicate:
    """Case-insensitive substring or regex predicate on a Plaid text column."""

    contains: str | None = None
    regex: str | None = None

    def __post_init__(self) -> None:
        has_contains = self.contains is not None and self.contains != ""
        has_regex = self.regex is not None and self.regex != ""
        if has_contains == has_regex:
            raise ValueError("TextPredicate requires exactly one of 'contains' or 'regex'")
        if self.regex is not None:
            re.compile(self.regex)

    def matches(self, value: str | None) -> bool:
        if value is None:
            return False
        if self.contains is not None:
            return self.contains.casefold() in value.casefold()
        assert self.regex is not None
        return re.search(self.regex, value, re.IGNORECASE) is not None

    def to_dict(self) -> dict[str, str]:
        if self.contains is not None:
            return {"contains": self.contains}
        assert self.regex is not None
        return {"regex": self.regex}


@dataclass(frozen=True)
class PatternMatchSpec:
    """ANDed match predicates for a Recognition Pattern (at least one text predicate required)."""

    original_description: TextPredicate | None = None
    plaid_name: TextPredicate | None = None
    merchant_name: TextPredicate | None = None
    payment_channel: str | None = None
    linked_account_id: str | None = None
    account_mask: str | None = None
    amount_min: Decimal | None = None
    amount_max: Decimal | None = None

    def __post_init__(self) -> None:
        if (
            self.original_description is None
            and self.plaid_name is None
            and self.merchant_name is None
        ):
            raise ValueError(
                "PatternMatchSpec requires at least one text predicate "
                "(original_description, plaid_name, or merchant_name)"
            )
        if (
            self.amount_min is not None
            and self.amount_max is not None
            and self.amount_min > self.amount_max
        ):
            raise ValueError("amount_min must be <= amount_max")

    @property
    def specificity(self) -> int:
        """Count of non-null match predicates (higher = more specific)."""
        fields = (
            self.original_description,
            self.plaid_name,
            self.merchant_name,
            self.payment_channel,
            self.linked_account_id,
            self.account_mask,
            self.amount_min,
            self.amount_max,
        )
        return sum(1 for f in fields if f is not None)

    def matches(self, entry: Mapping[str, Any]) -> bool:
        """Return True iff every non-null predicate matches the ledger entry."""
        if self.original_description is not None:
            if not self.original_description.matches(entry.get("original_description")):
                return False
        if self.plaid_name is not None:
            if not self.plaid_name.matches(entry.get("plaid_name")):
                return False
        if self.merchant_name is not None:
            if not self.merchant_name.matches(entry.get("merchant_name")):
                return False
        if self.payment_channel is not None:
            entry_channel = entry.get("payment_channel")
            if not isinstance(entry_channel, str):
                return False
            if entry_channel.strip().casefold() != self.payment_channel.strip().casefold():
                return False
        if self.linked_account_id is not None:
            if entry.get("linked_account_id") != self.linked_account_id:
                return False
        if self.account_mask is not None:
            entry_mask = entry.get("account_mask")
            if entry_mask is None:
                entry_mask = entry.get("mask")
            if entry_mask != self.account_mask:
                return False
        if self.amount_min is not None or self.amount_max is not None:
            raw_amt = entry.get("amount")
            if raw_amt is None:
                return False
            try:
                amt = Decimal(str(raw_amt))
            except (InvalidOperation, ValueError):
                return False
            if self.amount_min is not None and amt < self.amount_min:
                return False
            if self.amount_max is not None and amt > self.amount_max:
                return False
        return True

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.original_description is not None:
            out["original_description"] = self.original_description.to_dict()
        if self.plaid_name is not None:
            out["plaid_name"] = self.plaid_name.to_dict()
        if self.merchant_name is not None:
            out["merchant_name"] = self.merchant_name.to_dict()
        if self.payment_channel is not None:
            out["payment_channel"] = self.payment_channel
        if self.linked_account_id is not None:
            out["linked_account_id"] = self.linked_account_id
        if self.account_mask is not None:
            out["account_mask"] = self.account_mask
        if self.amount_min is not None:
            out["amount_min"] = float(self.amount_min)
        if self.amount_max is not None:
            out["amount_max"] = float(self.amount_max)
        return out


@dataclass(frozen=True)
class RecognitionPattern:
    """Parsed Recognition Pattern from Vault/patterns/<slug>.md."""

    id: str
    category: str
    match: PatternMatchSpec
    merchant_display: str | None = None
    priority: int = 0
    status: Literal["active", "disabled"] = "active"
    default_flag: str | None = None
    treat_as_transfer: bool = False
    rationale: str = ""
    rel_path: str | None = None

    def to_frontmatter(self) -> dict[str, Any]:
        fm: dict[str, Any] = {
            "id": self.id,
            "category": self.category,
        }
        if self.merchant_display is not None:
            fm["merchant_display"] = self.merchant_display
        if self.default_flag is not None:
            fm["default_flag"] = self.default_flag
        if self.treat_as_transfer:
            fm["treat_as_transfer"] = True
        fm["priority"] = self.priority
        fm["status"] = self.status
        fm["match"] = self.match.to_dict()
        return fm


def _parse_decimal(raw: Any, field_name: str) -> Decimal:
    if isinstance(raw, bool) or not isinstance(raw, (int, float, Decimal, str)):
        raise ValueError(f"{field_name} must be numeric, got {raw!r}")
    try:
        return Decimal(str(raw))
    except InvalidOperation as exc:
        raise ValueError(f"invalid numeric value for {field_name}: {raw!r}") from exc


def _parse_text_predicate(raw: Any, field_name: str) -> TextPredicate:
    if not isinstance(raw, dict):
        raise ValueError(f"{field_name} must be a mapping with 'contains' or 'regex'")
    unknown = set(raw.keys()) - {"contains", "regex"}
    if unknown:
        raise ValueError(f"{field_name} has unsupported keys: {sorted(unknown)}")
    contains = raw.get("contains")
    regex = raw.get("regex")
    if contains is not None and (not isinstance(contains, str) or not contains):
        raise ValueError(f"{field_name}.contains must be a non-empty string")
    if regex is not None and (not isinstance(regex, str) or not regex):
        raise ValueError(f"{field_name}.regex must be a non-empty string")
    return TextPredicate(contains=contains, regex=regex)


def parse_pattern_markdown(
    text: str,
    *,
    rel_path: str | None = None,
) -> RecognitionPattern:
    """Parse a Recognition Pattern Markdown file with YAML frontmatter."""
    fm, body, err = parse_markdown_frontmatter(text)
    if err is not None or fm is None:
        raise ValueError(err or "invalid pattern frontmatter")

    raw_id = fm.get("id")
    if not isinstance(raw_id, str) or not raw_id.strip():
        raise ValueError("pattern frontmatter requires non-empty string 'id'")
    pattern_id = raw_id.strip()

    raw_cat = fm.get("category")
    if not isinstance(raw_cat, str) or not raw_cat.strip():
        raise ValueError("pattern frontmatter requires non-empty string 'category'")
    category = raw_cat.strip()

    merchant_display_raw = fm.get("merchant_display")
    merchant_display: str | None = None
    if merchant_display_raw is not None:
        if not isinstance(merchant_display_raw, str) or not merchant_display_raw.strip():
            raise ValueError("merchant_display must be a non-empty string when provided")
        merchant_display = merchant_display_raw.strip()

    status = fm.get("status", "active")
    if status not in VALID_PATTERN_STATUSES:
        raise ValueError(f"invalid pattern status: {status!r}")

    priority_raw = fm.get("priority", 0)
    if isinstance(priority_raw, bool) or not isinstance(priority_raw, int):
        raise ValueError(f"priority must be an integer, got {priority_raw!r}")

    default_flag_raw = fm.get("default_flag")
    default_flag: str | None = None
    if default_flag_raw is not None:
        if not isinstance(default_flag_raw, str) or not default_flag_raw.strip():
            raise ValueError("default_flag must be a non-empty string when provided")
        default_flag = default_flag_raw.strip()

    treat_as_transfer_raw = fm.get("treat_as_transfer", False)
    if not isinstance(treat_as_transfer_raw, bool):
        raise ValueError("treat_as_transfer must be a boolean")

    match_raw = fm.get("match")
    if not isinstance(match_raw, dict):
        raise ValueError("pattern frontmatter requires 'match' mapping")

    unknown_match = set(match_raw.keys()) - ALLOWED_MATCH_FIELDS
    if unknown_match:
        raise ValueError(f"unsupported match predicate fields: {sorted(unknown_match)}")

    orig_desc = (
        _parse_text_predicate(match_raw["original_description"], "original_description")
        if "original_description" in match_raw and match_raw["original_description"] is not None
        else None
    )
    plaid_name = (
        _parse_text_predicate(match_raw["plaid_name"], "plaid_name")
        if "plaid_name" in match_raw and match_raw["plaid_name"] is not None
        else None
    )
    merchant_name = (
        _parse_text_predicate(match_raw["merchant_name"], "merchant_name")
        if "merchant_name" in match_raw and match_raw["merchant_name"] is not None
        else None
    )

    def _opt_str(key: str) -> str | None:
        val = match_raw.get(key)
        if val is None:
            return None
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"match.{key} must be a non-empty string")
        return val.strip()

    amount_min = (
        _parse_decimal(match_raw["amount_min"], "match.amount_min")
        if match_raw.get("amount_min") is not None
        else None
    )
    amount_max = (
        _parse_decimal(match_raw["amount_max"], "match.amount_max")
        if match_raw.get("amount_max") is not None
        else None
    )

    match_spec = PatternMatchSpec(
        original_description=orig_desc,
        plaid_name=plaid_name,
        merchant_name=merchant_name,
        payment_channel=_opt_str("payment_channel"),
        linked_account_id=_opt_str("linked_account_id"),
        account_mask=_opt_str("account_mask"),
        amount_min=amount_min,
        amount_max=amount_max,
    )

    return RecognitionPattern(
        id=pattern_id,
        category=category,
        merchant_display=merchant_display,
        match=match_spec,
        priority=priority_raw,
        status=status,
        default_flag=default_flag,
        treat_as_transfer=treat_as_transfer_raw,
        rationale=body.strip(),
        rel_path=rel_path,
    )


def load_pattern_file(
    path: Path | str,
    *,
    vault_root: Path | str | None = None,
) -> RecognitionPattern:
    """Load and parse a single Vault/patterns/<slug>.md file."""
    p = Path(path)
    rel_path = (
        p.relative_to(Path(vault_root)).as_posix()
        if vault_root is not None
        else p.name
    )
    return parse_pattern_markdown(p.read_text(encoding="utf-8"), rel_path=rel_path)


def load_patterns(
    vault_root: Path | str,
    *,
    include_disabled: bool = False,
) -> list[RecognitionPattern]:
    """Load all Recognition Patterns from Vault/patterns/*.md."""
    root = Path(vault_root)
    patterns_dir = root / "patterns"
    if not patterns_dir.is_dir():
        return []
    patterns: list[RecognitionPattern] = []
    for path in sorted(patterns_dir.glob("*.md")):
        pat = load_pattern_file(path, vault_root=root)
        if include_disabled or pat.status == "active":
            patterns.append(pat)
    return patterns


def render_pattern_markdown(pattern: RecognitionPattern) -> str:
    """Serialize a RecognitionPattern to Markdown with YAML frontmatter."""
    yaml_str = yaml.safe_dump(pattern.to_frontmatter(), sort_keys=False).rstrip("\n")
    body = pattern.rationale.strip()
    if body:
        return f"---\n{yaml_str}\n---\n\n{body}\n"
    return f"---\n{yaml_str}\n---\n"
