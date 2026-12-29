"""Integration tests for Recognition Pattern staleness, override, and drift reporting."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
import shutil

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from finance_bot.db.migrations import apply_migrations
from finance_bot.patterns import generate_pattern_health_report

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_VAULT = REPO_ROOT / "examples" / "vault"


def _seed_account(admin_dsn: str) -> None:
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(
            """
            INSERT INTO plaid_items (item_id, institution_name)
            VALUES ('item_1', 'Test Bank')
            ON CONFLICT DO NOTHING
            """
        )
        conn.execute(
            """
            INSERT INTO linked_accounts (linked_account_id, item_id, name, mask, type, subtype)
            VALUES ('acc_1', 'item_1', 'Checking', '1234', 'depository', 'checking')
            ON CONFLICT DO NOTHING
            """
        )


def _insert_entry(
    conn: psycopg.Connection,
    *,
    tx_id: str,
    amount: str,
    dt: str,
    category: str | None,
    classified_by: str | None,
    pattern_ref: str | None,
) -> str:
    row = conn.execute(
        """
        INSERT INTO ledger_entries (
            plaid_transaction_id, linked_account_id, status, amount, date,
            original_description, category, classified_by, pattern_ref
        )
        VALUES (%s, 'acc_1', 'posted', %s, %s, 'MERCHANT', %s, %s, %s)
        RETURNING entry_id
        """,
        (tx_id, Decimal(amount), dt, category, classified_by, pattern_ref),
    ).fetchone()
    assert row is not None
    return str(row["entry_id"])


def test_health_report_detects_staleness_overrides_and_drift(
    isolated_pg_db, tmp_path: Path
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    _seed_account(isolated_pg_db.admin_dsn)

    vault_dir = tmp_path / "vault"
    shutil.copytree(EXAMPLE_VAULT, vault_dir)
    # Add two more active patterns + one disabled pattern
    (vault_dir / "patterns" / "overridden-rule.md").write_text(
        "---\nid: overridden-rule\ncategory: food/dining\nstatus: active\n"
        "match:\n  original_description:\n    contains: 'BROAD'\n---\nToo broad.\n",
        encoding="utf-8",
    )
    (vault_dir / "patterns" / "drifting-rule.md").write_text(
        "---\nid: drifting-rule\ncategory: food/coffee\nstatus: active\n"
        "match:\n  original_description:\n    contains: 'DRIFT'\n---\nDrifting.\n",
        encoding="utf-8",
    )
    (vault_dir / "patterns" / "disabled-old.md").write_text(
        "---\nid: disabled-old\ncategory: food/coffee\nstatus: disabled\n"
        "match:\n  original_description:\n    contains: 'OLD'\n---\nDisabled.\n",
        encoding="utf-8",
    )

    as_of = date(2026, 6, 1)

    with psycopg.connect(isolated_pg_db.admin_dsn, autocommit=True, row_factory=dict_row) as conn:
        # 1. acme-coffee-roasters: only old match > 180 days ago -> STALE
        _insert_entry(
            conn,
            tx_id="tx_stale",
            amount="6.00",
            dt="2025-10-01",
            category="food/coffee",
            classified_by="pattern",
            pattern_ref="acme-coffee-roasters",
        )

        # 2. monthly-cloud-storage: steady healthy matches (2 baseline, 2 recent, ~$10) -> NO WARNINGS
        for idx, dt in enumerate(["2026-01-15", "2026-02-15", "2026-04-15", "2026-05-15"]):
            _insert_entry(
                conn,
                tx_id=f"tx_healthy_{idx}",
                amount="10.00",
                dt=dt,
                category="utilities/cloud-storage",
                classified_by="pattern",
                pattern_ref="monthly-cloud-storage",
            )

        # 3. overridden-rule: 3 entries originally applied by pattern, 2 overridden by user -> OVERRIDE WARNING
        for idx, (dt, final_cls_by, final_pat) in enumerate(
            [
                ("2026-05-01", "user", None),
                ("2026-05-05", "user", None),
                ("2026-05-10", "pattern", "overridden-rule"),
            ]
        ):
            eid = _insert_entry(
                conn,
                tx_id=f"tx_ovr_{idx}",
                amount="25.00",
                dt=dt,
                category="food/dining",
                classified_by=final_cls_by,
                pattern_ref=final_pat,
            )
            conn.execute(
                """
                INSERT INTO ledger_audit_log (entry_id, action, reason, pattern_ref, after_snapshot)
                VALUES (%s, 'pattern_apply', 'applied', 'overridden-rule', %s)
                """,
                (eid, Jsonb({"classified_by": "pattern", "pattern_ref": "overridden-rule"})),
            )
            if final_cls_by == "user":
                conn.execute(
                    """
                    INSERT INTO ledger_audit_log (entry_id, action, reason, after_snapshot)
                    VALUES (%s, 'classify', 'user override', %s)
                    """,
                    (eid, Jsonb({"classified_by": "user", "category": "shopping/general"})),
                )

        # 4. drifting-rule: baseline (90-180d ago) 2 matches @ $10, recent (0-90d ago) 6 matches @ $30
        for idx, dt in enumerate(["2026-01-10", "2026-02-10"]):
            _insert_entry(
                conn,
                tx_id=f"tx_drift_base_{idx}",
                amount="10.00",
                dt=dt,
                category="food/coffee",
                classified_by="pattern",
                pattern_ref="drifting-rule",
            )
        for idx, dt in enumerate(
            ["2026-03-20", "2026-04-01", "2026-04-15", "2026-05-01", "2026-05-10", "2026-05-20"]
        ):
            _insert_entry(
                conn,
                tx_id=f"tx_drift_rec_{idx}",
                amount="30.00",
                dt=dt,
                category="food/coffee",
                classified_by="pattern",
                pattern_ref="drifting-rule",
            )

    report = generate_pattern_health_report(
        isolated_pg_db.ro_dsn,
        vault_dir,
        as_of=as_of,
    )

    assert report.active_pattern_count == 4
    stale_ids = {w.pattern_id for w in report.stale_patterns}
    assert stale_ids == {"acme-coffee-roasters"}
    assert "disabled-old" not in stale_ids
    assert "monthly-cloud-storage" not in stale_ids

    override_ids = {w.pattern_id for w in report.override_warnings}
    assert override_ids == {"overridden-rule"}

    drift_kinds = {(w.pattern_id, w.kind) for w in report.drift_warnings}
    assert ("drifting-rule", "amount_drift") in drift_kinds
    assert ("drifting-rule", "frequency_drift") in drift_kinds
    assert all(w.pattern_id != "monthly-cloud-storage" for w in report.all_warnings)
