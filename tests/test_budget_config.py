"""Tests for Vault budget.yaml & rules.yaml loading and VaultValidator integration."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
import shutil

import pytest

from finance_bot.budget import (
    BudgetConfigError,
    load_budget,
    load_rules,
)
from finance_bot.vault.validator import VaultValidator

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_VAULT = REPO_ROOT / "examples" / "vault"


def _copy_vault(tmp_path: Path) -> Path:
    dest = tmp_path / "vault"
    shutil.copytree(EXAMPLE_VAULT, dest)
    return dest


def test_load_budget_and_rules_from_example_vault() -> None:
    budget = load_budget(EXAMPLE_VAULT)
    rules = load_rules(EXAMPLE_VAULT)

    assert budget.start_date == date(2026, 1, 1)
    assert budget.currency == "USD"
    assert budget.income.monthly_expected == Decimal("5200.00")
    assert len(budget.income.sources) == 1
    assert budget.income.sources[0].name == "Example Employer Payroll"
    assert budget.income.sources[0].monthly == Decimal("5200.00")

    assert "housing/rent" in budget.categories
    rent = budget.categories["housing/rent"]
    assert rent.bucket == "fixed"
    assert rent.monthly == Decimal("1650.00")
    assert rent.autopay is True
    assert rent.rollover is False

    car = budget.categories["savings/car-maintenance"]
    assert car.bucket == "goal"
    assert car.monthly == Decimal("100.00")
    assert car.rollover is True

    assert budget.allocations.goal_pct == Decimal("25.0")
    assert budget.allocations.debt_payoff_pct == Decimal("15.0")
    assert budget.allocations.variable_pct == Decimal("60.0")
    assert budget.shared_accounts == {}

    assert rules.inquiry_thresholds.unmatched_posted_amount == Decimal("100.00")
    assert rules.inquiry_thresholds.large_pending_hold_amount == Decimal("250.00")
    assert rules.inquiry_thresholds.max_threads_per_sync == 5
    assert rules.inquiry_thresholds.silent_confidence_levels == ("VERY_HIGH", "HIGH")
    assert rules.pending_hold_reconciliation.max_authorized_date_gap_days == 5
    assert rules.pending_hold_reconciliation.tip_drift_pct == Decimal("0.25")
    assert rules.pending_hold_reconciliation.gas_hold_max_drift_amount == Decimal("150.00")
    assert rules.internal_transfer_pairing.max_posted_date_gap_days == 3


def test_load_budget_supports_optional_fields_aliases_and_shared_accounts(tmp_path: Path) -> None:
    vault = _copy_vault(tmp_path)
    (vault / "budget" / "budget.yaml").write_text(
        """
effective_from: "2026-02-01"
currency: USD
income:
  monthly_expected: 6000.00
categories:
  housing/rent:
    bucket: fixed
    monthly_target: 1800.00
    autopay: true
    shared_split: 0.5
  insurance/auto:
    bucket: fixed
    annual: 1200.00
    rollover: true
  savings/vacation:
    bucket: goal
    monthly: 250.00
    rollover: true
allocations:
  goal_amount: 500.00
  debt_payoff_amount: 300.00
shared_accounts:
  joint_checking:
    mask: "4321"
    split_ratio: 0.5
    label: "Joint Household Checking"
""",
        encoding="utf-8",
    )

    budget = load_budget(vault)
    assert budget.start_date == date(2026, 2, 1)
    assert budget.categories["housing/rent"].monthly == Decimal("1800.00")
    assert budget.categories["housing/rent"].shared_split == Decimal("0.5")
    assert budget.categories["insurance/auto"].annual == Decimal("1200.00")
    assert budget.categories["insurance/auto"].monthly == Decimal("100.00")
    assert budget.categories["insurance/auto"].rollover is True
    assert budget.allocations.goal_amount == Decimal("500.00")
    assert budget.allocations.debt_payoff_amount == Decimal("300.00")

    assert "joint_checking" in budget.shared_accounts
    joint = budget.shared_accounts["joint_checking"]
    assert joint.mask == "4321"
    assert joint.split_ratio == Decimal("0.5")
    assert joint.label == "Joint Household Checking"


def test_load_budget_rejects_invalid_schema(tmp_path: Path) -> None:
    vault = _copy_vault(tmp_path)
    (vault / "budget" / "budget.yaml").write_text(
        """
start_date: "not-a-date"
categories:
  food/groceries:
    bucket: variable
    monthly: -50.00
""",
        encoding="utf-8",
    )
    with pytest.raises(BudgetConfigError):
        load_budget(vault)


def test_vault_validator_checks_budget_and_rules_schema_invariants(tmp_path: Path) -> None:
    # 1. Invalid budget start_date, negative monthly, invalid allocations > 100%, invalid shared_split
    vault = _copy_vault(tmp_path / "v1")
    (vault / "budget" / "budget.yaml").write_text(
        """
start_date: "2026-99-99"
income:
  monthly_expected: -100
categories:
  food/groceries:
    bucket: variable
    monthly: -10
    shared_split: 1.5
allocations:
  goal_pct: 60.0
  debt_payoff_pct: 30.0
  variable_pct: 30.0
""",
        encoding="utf-8",
    )
    res = VaultValidator().validate(vault)
    assert res.ok is False
    codes = {i.code for i in res.issues}
    assert "invalid_start_date" in codes
    assert "invalid_income" in codes
    assert "invalid_category_amount" in codes
    assert "invalid_shared_split" in codes
    assert "invalid_allocations" in codes

    # 2. Invalid rules.yaml thresholds
    vault2 = _copy_vault(tmp_path / "v2")
    (vault2 / "budget" / "rules.yaml").write_text(
        """
inquiry_thresholds:
  unmatched_posted_amount: -5.00
  large_pending_hold_amount: -10.00
  max_threads_per_sync: 0
pending_hold_reconciliation:
  max_authorized_date_gap_days: -1
  tip_drift_pct: -0.1
  gas_hold_max_drift_amount: -20
internal_transfer_pairing:
  max_posted_date_gap_days: -2
""",
        encoding="utf-8",
    )
    res2 = VaultValidator().validate(vault2)
    assert res2.ok is False
    codes2 = {i.code for i in res2.issues}
    assert "invalid_rules_threshold" in codes2
