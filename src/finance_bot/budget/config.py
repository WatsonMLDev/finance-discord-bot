"""Budget (`budget.yaml`) and Rules (`rules.yaml`) loader and validator (ADR 0004)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any

import yaml

if TYPE_CHECKING:
    from finance_bot.vault.validator import ValidationIssue

CATEGORY_SLUG_RE = re.compile(r"^[a-z0-9-]+/[a-z0-9-]+$")
VALID_BUCKETS: frozenset[str] = frozenset({"fixed", "variable", "goal", "debt_payoff"})
DEFAULT_SILENT_CONFIDENCE_LEVELS: tuple[str, ...] = ("VERY_HIGH", "HIGH")
TWO_PLACES = Decimal("0.01")


class BudgetConfigError(ValueError):
    """Raised when budget.yaml or rules.yaml fails schema validation."""

    def __init__(self, issues: list[tuple[str, str, str]]) -> None:
        self.issues = tuple(issues)
        summary = "; ".join(f"{path}: [{code}] {msg}" for path, code, msg in issues)
        super().__init__(summary)


@dataclass(frozen=True)
class IncomeSource:
    name: str
    monthly: Decimal


@dataclass(frozen=True)
class IncomeConfig:
    monthly_expected: Decimal = Decimal("0.00")
    sources: tuple[IncomeSource, ...] = ()


@dataclass(frozen=True)
class CategoryConfig:
    slug: str
    bucket: str
    monthly: Decimal = Decimal("0.00")
    annual: Decimal | None = None
    autopay: bool = False
    rollover: bool = False
    shared_split: Decimal | dict[str, Any] | None = None


@dataclass(frozen=True)
class AllocationsConfig:
    goal_pct: Decimal | None = None
    debt_payoff_pct: Decimal | None = None
    variable_pct: Decimal | None = None
    goal_amount: Decimal | None = None
    debt_payoff_amount: Decimal | None = None
    variable_amount: Decimal | None = None


@dataclass(frozen=True)
class SharedAccountConfig:
    key: str
    mask: str | None = None
    linked_account_id: str | None = None
    split_ratio: Decimal | None = None
    label: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class BudgetConfig:
    start_date: date
    currency: str
    income: IncomeConfig
    categories: dict[str, CategoryConfig]
    allocations: AllocationsConfig
    shared_accounts: dict[str, SharedAccountConfig]


@dataclass(frozen=True)
class InquiryThresholds:
    unmatched_posted_amount: Decimal = Decimal("100.00")
    large_pending_hold_amount: Decimal = Decimal("250.00")
    max_threads_per_sync: int = 5
    silent_confidence_levels: tuple[str, ...] = DEFAULT_SILENT_CONFIDENCE_LEVELS


@dataclass(frozen=True)
class PendingHoldReconciliationRules:
    max_authorized_date_gap_days: int = 5
    tip_drift_pct: Decimal = Decimal("0.25")
    gas_hold_max_drift_amount: Decimal = Decimal("150.00")


@dataclass(frozen=True)
class InternalTransferPairingRules:
    max_posted_date_gap_days: int = 3


@dataclass(frozen=True)
class RulesConfig:
    inquiry_thresholds: InquiryThresholds = field(default_factory=InquiryThresholds)
    pending_hold_reconciliation: PendingHoldReconciliationRules = field(
        default_factory=PendingHoldReconciliationRules
    )
    internal_transfer_pairing: InternalTransferPairingRules = field(
        default_factory=InternalTransferPairingRules
    )


def _resolve_budget_file(vault_root_or_path: Path | str, filename: str) -> Path:
    path = Path(vault_root_or_path)
    if path.is_dir():
        return path / "budget" / filename
    return path


def _parse_decimal(raw: Any) -> Decimal | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if not isinstance(raw, (int, float, str, Decimal)):
        return None
    try:
        val = Decimal(str(raw))
    except InvalidOperation:
        return None
    if not val.is_finite():
        return None
    return val


def _parse_iso_date(raw: Any) -> date | None:
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str):
        try:
            return date.fromisoformat(raw.strip())
        except ValueError:
            return None
    return None


def _parse_budget_dict(
    data: Any,
    rel_path: str = "budget/budget.yaml",
) -> tuple[BudgetConfig | None, list[tuple[str, str, str]]]:
    issues: list[tuple[str, str, str]] = []
    if not isinstance(data, dict):
        issues.append((rel_path, "invalid_budget_schema", "budget.yaml root must be a YAML mapping"))
        return None, issues

    # start_date / effective_from
    raw_start = data.get("start_date") if "start_date" in data else data.get("effective_from")
    parsed_start: date
    if raw_start is None:
        parsed_start = date(date.today().year, 1, 1)
    else:
        maybe_date = _parse_iso_date(raw_start)
        if maybe_date is None:
            issues.append(
                (rel_path, "invalid_start_date", f"invalid start_date/effective_from: {raw_start!r}")
            )
            parsed_start = date(date.today().year, 1, 1)
        else:
            parsed_start = maybe_date

    currency_raw = data.get("currency", "USD")
    if not isinstance(currency_raw, str) or not currency_raw.strip():
        issues.append((rel_path, "invalid_currency", f"currency must be a non-empty string: {currency_raw!r}"))
        currency = "USD"
    else:
        currency = currency_raw.strip().upper()

    # income
    income_raw = data.get("income")
    income_monthly = Decimal("0.00")
    income_sources: list[IncomeSource] = []
    if income_raw is not None:
        if not isinstance(income_raw, dict):
            issues.append((rel_path, "invalid_income", "'income' must be a YAML mapping"))
        else:
            if "monthly_expected" in income_raw and income_raw["monthly_expected"] is not None:
                val = _parse_decimal(income_raw["monthly_expected"])
                if val is None or val < 0:
                    issues.append(
                        (
                            rel_path,
                            "invalid_income",
                            f"income.monthly_expected must be a non-negative number, got {income_raw['monthly_expected']!r}",
                        )
                    )
                else:
                    income_monthly = val
            sources_raw = income_raw.get("sources") or []
            if not isinstance(sources_raw, list):
                issues.append((rel_path, "invalid_income", "income.sources must be a list"))
            else:
                for idx, src in enumerate(sources_raw):
                    if not isinstance(src, dict):
                        issues.append((rel_path, "invalid_income", f"income.sources[{idx}] must be a mapping"))
                        continue
                    name = src.get("name")
                    monthly_val = _parse_decimal(src.get("monthly"))
                    if not isinstance(name, str) or not name.strip():
                        issues.append((rel_path, "invalid_income", f"income.sources[{idx}].name must be a non-empty string"))
                        continue
                    if monthly_val is None or monthly_val < 0:
                        issues.append((rel_path, "invalid_income", f"income.sources[{idx}].monthly must be non-negative"))
                        continue
                    income_sources.append(IncomeSource(name=name.strip(), monthly=monthly_val))
                if "monthly_expected" not in income_raw and income_sources:
                    income_monthly = sum((s.monthly for s in income_sources), Decimal("0.00"))

    # categories
    categories_raw = data.get("categories")
    categories: dict[str, CategoryConfig] = {}
    if not isinstance(categories_raw, dict) or not categories_raw:
        issues.append(
            (rel_path, "invalid_budget_schema", "budget/budget.yaml must define a non-empty 'categories' mapping")
        )
    else:
        for slug, cfg in categories_raw.items():
            if not isinstance(slug, str) or not CATEGORY_SLUG_RE.match(slug):
                issues.append(
                    (
                        rel_path,
                        "invalid_category_slug",
                        f"category '{slug}' must match two-level 'category/subcategory' slug",
                    )
                )
            if not isinstance(cfg, dict):
                issues.append(
                    (rel_path, "invalid_category_config", f"category '{slug}' config must be a mapping")
                )
                continue

            bucket = cfg.get("bucket")
            if bucket not in VALID_BUCKETS:
                issues.append(
                    (
                        rel_path,
                        "invalid_category_bucket",
                        f"category '{slug}' has invalid bucket '{bucket}' (expected one of {sorted(VALID_BUCKETS)})",
                    )
                )

            annual_val: Decimal | None = None
            if "annual" in cfg and cfg["annual"] is not None:
                annual_val = _parse_decimal(cfg["annual"])
                if annual_val is None or annual_val < 0:
                    issues.append(
                        (
                            rel_path,
                            "invalid_category_amount",
                            f"category '{slug}' annual target must be a non-negative number",
                        )
                    )
                    annual_val = None

            raw_monthly = cfg.get("monthly") if "monthly" in cfg else cfg.get("monthly_target")
            if raw_monthly is not None:
                monthly_val = _parse_decimal(raw_monthly)
                if monthly_val is None or monthly_val < 0:
                    issues.append(
                        (
                            rel_path,
                            "invalid_category_amount",
                            f"category '{slug}' monthly target must be a non-negative number",
                        )
                    )
                    monthly_val = Decimal("0.00")
            elif annual_val is not None:
                monthly_val = (annual_val / Decimal("12")).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
            else:
                monthly_val = Decimal("0.00")

            autopay_raw = cfg.get("autopay", False)
            if not isinstance(autopay_raw, bool):
                issues.append(
                    (rel_path, "invalid_category_flag", f"category '{slug}' autopay must be a boolean")
                )
                autopay_raw = False

            rollover_raw = cfg.get("rollover", False)
            if not isinstance(rollover_raw, bool):
                issues.append(
                    (rel_path, "invalid_category_flag", f"category '{slug}' rollover must be a boolean")
                )
                rollover_raw = False

            shared_split_raw = cfg.get("shared_split")
            shared_split: Decimal | dict[str, Any] | None = None
            if shared_split_raw is not None:
                if isinstance(shared_split_raw, dict):
                    shared_split = dict(shared_split_raw)
                else:
                    split_dec = _parse_decimal(shared_split_raw)
                    if split_dec is None or split_dec < 0 or split_dec > 1:
                        issues.append(
                            (
                                rel_path,
                                "invalid_shared_split",
                                f"category '{slug}' shared_split must be between 0 and 1 or a mapping",
                            )
                        )
                    else:
                        shared_split = split_dec

            if isinstance(slug, str) and CATEGORY_SLUG_RE.match(slug) and bucket in VALID_BUCKETS:
                categories[slug] = CategoryConfig(
                    slug=slug,
                    bucket=bucket,
                    monthly=monthly_val,
                    annual=annual_val,
                    autopay=autopay_raw,
                    rollover=rollover_raw,
                    shared_split=shared_split,
                )

    # allocations
    alloc_raw = data.get("allocations")
    alloc_fields: dict[str, Decimal | None] = {
        "goal_pct": None,
        "debt_payoff_pct": None,
        "variable_pct": None,
        "goal_amount": None,
        "debt_payoff_amount": None,
        "variable_amount": None,
    }
    if alloc_raw is not None:
        if not isinstance(alloc_raw, dict):
            issues.append((rel_path, "invalid_allocations", "'allocations' must be a YAML mapping"))
        else:
            pct_sum = Decimal("0")
            for pct_key in ("goal_pct", "debt_payoff_pct", "variable_pct"):
                if pct_key in alloc_raw and alloc_raw[pct_key] is not None:
                    val = _parse_decimal(alloc_raw[pct_key])
                    if val is None or val < 0 or val > 100:
                        issues.append(
                            (rel_path, "invalid_allocations", f"allocations.{pct_key} must be between 0 and 100")
                        )
                    else:
                        alloc_fields[pct_key] = val
                        pct_sum += val
            if pct_sum > Decimal("100"):
                issues.append(
                    (
                        rel_path,
                        "invalid_allocations",
                        f"allocations percentage rules sum to {pct_sum}%, which exceeds 100%",
                    )
                )
            for amt_key in ("goal_amount", "debt_payoff_amount", "variable_amount"):
                if amt_key in alloc_raw and alloc_raw[amt_key] is not None:
                    val = _parse_decimal(alloc_raw[amt_key])
                    if val is None or val < 0:
                        issues.append(
                            (rel_path, "invalid_allocations", f"allocations.{amt_key} must be non-negative")
                        )
                    else:
                        alloc_fields[amt_key] = val

    # shared_accounts
    shared_raw = data.get("shared_accounts")
    shared_accounts: dict[str, SharedAccountConfig] = {}
    if shared_raw is not None:
        if not isinstance(shared_raw, dict):
            issues.append((rel_path, "invalid_shared_accounts", "'shared_accounts' must be a YAML mapping"))
        else:
            for key, cfg in shared_raw.items():
                if not isinstance(cfg, dict):
                    issues.append(
                        (rel_path, "invalid_shared_accounts", f"shared_accounts.{key} must be a mapping")
                    )
                    continue
                split_ratio: Decimal | None = None
                if "split_ratio" in cfg and cfg["split_ratio"] is not None:
                    ratio_val = _parse_decimal(cfg["split_ratio"])
                    if ratio_val is None or ratio_val < 0 or ratio_val > 1:
                        issues.append(
                            (
                                rel_path,
                                "invalid_shared_accounts",
                                f"shared_accounts.{key}.split_ratio must be between 0 and 1",
                            )
                        )
                    else:
                        split_ratio = ratio_val
                mask_raw = cfg.get("mask")
                linked_id_raw = cfg.get("linked_account_id")
                label_raw = cfg.get("label")
                extra_meta = {
                    k: v
                    for k, v in cfg.items()
                    if k not in {"mask", "linked_account_id", "split_ratio", "label"}
                }
                shared_accounts[str(key)] = SharedAccountConfig(
                    key=str(key),
                    mask=str(mask_raw) if mask_raw is not None else None,
                    linked_account_id=str(linked_id_raw) if linked_id_raw is not None else None,
                    split_ratio=split_ratio,
                    label=str(label_raw) if label_raw is not None else None,
                    metadata=extra_meta,
                )

    if issues:
        return None, issues

    return (
        BudgetConfig(
            start_date=parsed_start,
            currency=currency,
            income=IncomeConfig(
                monthly_expected=income_monthly,
                sources=tuple(income_sources),
            ),
            categories=categories,
            allocations=AllocationsConfig(**alloc_fields),
            shared_accounts=shared_accounts,
        ),
        [],
    )


def _parse_rules_dict(
    data: Any,
    rel_path: str = "budget/rules.yaml",
) -> tuple[RulesConfig | None, list[tuple[str, str, str]]]:
    issues: list[tuple[str, str, str]] = []
    if data is None:
        return RulesConfig(), []
    if not isinstance(data, dict):
        issues.append((rel_path, "invalid_rules_schema", "rules.yaml root must be a YAML mapping"))
        return None, issues

    # inquiry_thresholds
    inq_raw = data.get("inquiry_thresholds") or {}
    unmatched_amt = Decimal("100.00")
    large_hold_amt = Decimal("250.00")
    max_threads = 5
    silent_levels = DEFAULT_SILENT_CONFIDENCE_LEVELS

    if not isinstance(inq_raw, dict):
        issues.append((rel_path, "invalid_rules_schema", "inquiry_thresholds must be a mapping"))
    else:
        if "unmatched_posted_amount" in inq_raw and inq_raw["unmatched_posted_amount"] is not None:
            val = _parse_decimal(inq_raw["unmatched_posted_amount"])
            if val is None or val < 0:
                issues.append(
                    (
                        rel_path,
                        "invalid_rules_threshold",
                        "inquiry_thresholds.unmatched_posted_amount must be a non-negative number",
                    )
                )
            else:
                unmatched_amt = val
        if "large_pending_hold_amount" in inq_raw and inq_raw["large_pending_hold_amount"] is not None:
            val = _parse_decimal(inq_raw["large_pending_hold_amount"])
            if val is None or val < 0:
                issues.append(
                    (
                        rel_path,
                        "invalid_rules_threshold",
                        "inquiry_thresholds.large_pending_hold_amount must be a non-negative number",
                    )
                )
            else:
                large_hold_amt = val
        if "max_threads_per_sync" in inq_raw and inq_raw["max_threads_per_sync"] is not None:
            raw_max = inq_raw["max_threads_per_sync"]
            if isinstance(raw_max, bool) or not isinstance(raw_max, int) or raw_max < 1:
                issues.append(
                    (
                        rel_path,
                        "invalid_rules_threshold",
                        "inquiry_thresholds.max_threads_per_sync must be an integer >= 1",
                    )
                )
            else:
                max_threads = raw_max
        if "silent_confidence_levels" in inq_raw and inq_raw["silent_confidence_levels"] is not None:
            raw_levels = inq_raw["silent_confidence_levels"]
            if not isinstance(raw_levels, list) or not all(
                isinstance(x, str) and x.strip() for x in raw_levels
            ):
                issues.append(
                    (
                        rel_path,
                        "invalid_rules_threshold",
                        "inquiry_thresholds.silent_confidence_levels must be a list of non-empty strings",
                    )
                )
            else:
                silent_levels = tuple(x.strip().upper() for x in raw_levels)

    # pending_hold_reconciliation
    hold_raw = data.get("pending_hold_reconciliation") or {}
    max_auth_gap = 5
    tip_drift = Decimal("0.25")
    gas_drift = Decimal("150.00")
    if not isinstance(hold_raw, dict):
        issues.append((rel_path, "invalid_rules_schema", "pending_hold_reconciliation must be a mapping"))
    else:
        if "max_authorized_date_gap_days" in hold_raw and hold_raw["max_authorized_date_gap_days"] is not None:
            raw_gap = hold_raw["max_authorized_date_gap_days"]
            if isinstance(raw_gap, bool) or not isinstance(raw_gap, int) or raw_gap < 0:
                issues.append(
                    (
                        rel_path,
                        "invalid_rules_threshold",
                        "pending_hold_reconciliation.max_authorized_date_gap_days must be an integer >= 0",
                    )
                )
            else:
                max_auth_gap = raw_gap
        if "tip_drift_pct" in hold_raw and hold_raw["tip_drift_pct"] is not None:
            val = _parse_decimal(hold_raw["tip_drift_pct"])
            if val is None or val < 0:
                issues.append(
                    (
                        rel_path,
                        "invalid_rules_threshold",
                        "pending_hold_reconciliation.tip_drift_pct must be a non-negative number",
                    )
                )
            else:
                tip_drift = val
        if "gas_hold_max_drift_amount" in hold_raw and hold_raw["gas_hold_max_drift_amount"] is not None:
            val = _parse_decimal(hold_raw["gas_hold_max_drift_amount"])
            if val is None or val < 0:
                issues.append(
                    (
                        rel_path,
                        "invalid_rules_threshold",
                        "pending_hold_reconciliation.gas_hold_max_drift_amount must be a non-negative number",
                    )
                )
            else:
                gas_drift = val

    # internal_transfer_pairing
    xfer_raw = data.get("internal_transfer_pairing") or {}
    max_xfer_gap = 3
    if not isinstance(xfer_raw, dict):
        issues.append((rel_path, "invalid_rules_schema", "internal_transfer_pairing must be a mapping"))
    else:
        if "max_posted_date_gap_days" in xfer_raw and xfer_raw["max_posted_date_gap_days"] is not None:
            raw_gap = xfer_raw["max_posted_date_gap_days"]
            if isinstance(raw_gap, bool) or not isinstance(raw_gap, int) or raw_gap < 0:
                issues.append(
                    (
                        rel_path,
                        "invalid_rules_threshold",
                        "internal_transfer_pairing.max_posted_date_gap_days must be an integer >= 0",
                    )
                )
            else:
                max_xfer_gap = raw_gap

    if issues:
        return None, issues

    return (
        RulesConfig(
            inquiry_thresholds=InquiryThresholds(
                unmatched_posted_amount=unmatched_amt,
                large_pending_hold_amount=large_hold_amt,
                max_threads_per_sync=max_threads,
                silent_confidence_levels=silent_levels,
            ),
            pending_hold_reconciliation=PendingHoldReconciliationRules(
                max_authorized_date_gap_days=max_auth_gap,
                tip_drift_pct=tip_drift,
                gas_hold_max_drift_amount=gas_drift,
            ),
            internal_transfer_pairing=InternalTransferPairingRules(
                max_posted_date_gap_days=max_xfer_gap,
            ),
        ),
        [],
    )


def load_budget(vault_root_or_path: Path | str) -> BudgetConfig:
    """Load and validate Vault/budget/budget.yaml."""
    path = _resolve_budget_file(vault_root_or_path, "budget.yaml")
    if not path.is_file():
        raise BudgetConfigError([("budget/budget.yaml", "missing_budget_yaml", f"{path} does not exist")])
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise BudgetConfigError([("budget/budget.yaml", "invalid_yaml", f"YAML parse error: {exc}")]) from exc

    config, issues = _parse_budget_dict(data, rel_path="budget/budget.yaml")
    if issues or config is None:
        raise BudgetConfigError(issues)
    return config


def load_rules(vault_root_or_path: Path | str) -> RulesConfig:
    """Load and validate Vault/budget/rules.yaml (returns defaults if file is empty)."""
    path = _resolve_budget_file(vault_root_or_path, "rules.yaml")
    if not path.is_file():
        raise BudgetConfigError([("budget/rules.yaml", "missing_rules_yaml", f"{path} does not exist")])
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise BudgetConfigError([("budget/rules.yaml", "invalid_yaml", f"YAML parse error: {exc}")]) from exc

    config, issues = _parse_rules_dict(data, rel_path="budget/rules.yaml")
    if issues or config is None:
        raise BudgetConfigError(issues)
    return config


def validate_budget_and_rules(vault_root: Path) -> tuple[list[ValidationIssue], set[str]]:
    """Validate budget/budget.yaml and budget/rules.yaml for VaultValidator."""
    from finance_bot.vault.validator import ValidationIssue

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
    else:
        try:
            budget_data = yaml.safe_load(budget_path.read_text(encoding="utf-8"))
        except yaml.YAMLError:
            budget_data = None
        if budget_data is not None:
            if isinstance(budget_data, dict) and isinstance(budget_data.get("categories"), dict):
                for slug in budget_data["categories"]:
                    if isinstance(slug, str) and CATEGORY_SLUG_RE.match(slug):
                        valid_categories.add(slug)
            _, budget_issues = _parse_budget_dict(budget_data, rel_path="budget/budget.yaml")
            for path, code, msg in budget_issues:
                issues.append(ValidationIssue(path=path, code=code, message=msg))

    rules_path = budget_dir / "rules.yaml"
    if rules_path.is_file():
        try:
            rules_data = yaml.safe_load(rules_path.read_text(encoding="utf-8"))
        except yaml.YAMLError:
            rules_data = None
        if rules_data is not None:
            _, rules_issues = _parse_rules_dict(rules_data, rel_path="budget/rules.yaml")
            for path, code, msg in rules_issues:
                issues.append(ValidationIssue(path=path, code=code, message=msg))

    return issues, valid_categories
