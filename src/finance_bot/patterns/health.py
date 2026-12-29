"""Non-blocking Recognition Pattern staleness, override, and drift reporting (ADR 0005)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import psycopg
from psycopg.rows import dict_row

from finance_bot.patterns.models import load_patterns

WarningKind = Literal["stale", "high_override_rate", "amount_drift", "frequency_drift"]


@dataclass(frozen=True)
class PatternHealthWarning:
    """Single non-blocking pattern health warning for monthly #digests."""

    pattern_id: str
    kind: WarningKind
    message: str
    metrics: dict[str, Any]


@dataclass(frozen=True)
class PatternHealthReport:
    """Aggregated non-blocking health report for active Recognition Patterns."""

    as_of: date
    active_pattern_count: int
    stale_patterns: tuple[PatternHealthWarning, ...]
    override_warnings: tuple[PatternHealthWarning, ...]
    drift_warnings: tuple[PatternHealthWarning, ...]

    @property
    def all_warnings(self) -> tuple[PatternHealthWarning, ...]:
        return (*self.stale_patterns, *self.override_warnings, *self.drift_warnings)


def _compute_report_on_conn(
    conn: psycopg.Connection[Any],
    vault_root: Path | str,
    *,
    as_of: date,
    stale_days: int,
    min_overrides: int,
    override_rate_threshold: float,
    amount_drift_ratio: float,
    frequency_drift_ratio: float,
) -> PatternHealthReport:
    active_patterns = load_patterns(vault_root, include_disabled=False)
    active_ids = [p.id for p in active_patterns]
    if not active_ids:
        return PatternHealthReport(
            as_of=as_of,
            active_pattern_count=0,
            stale_patterns=(),
            override_warnings=(),
            drift_warnings=(),
        )

    stale_cutoff = as_of - timedelta(days=stale_days)
    recent_cutoff = as_of - timedelta(days=90)
    baseline_cutoff = as_of - timedelta(days=180)

    stale_warnings: list[PatternHealthWarning] = []
    override_warnings: list[PatternHealthWarning] = []
    drift_warnings: list[PatternHealthWarning] = []

    with conn.cursor(row_factory=dict_row) as cur:
        # 1. Recent matches per pattern_ref from ledger_entries (active entries in last stale_days)
        entry_rows = cur.execute(
            """
            SELECT pattern_ref, date, amount
            FROM ledger_entries
            WHERE pattern_ref = ANY(%s)
              AND status IN ('pending', 'posted')
              AND date >= %s
              AND date <= %s
            """,
            (active_ids, min(stale_cutoff, baseline_cutoff), as_of),
        ).fetchall()

        entries_by_pattern: dict[str, list[dict[str, Any]]] = {pid: [] for pid in active_ids}
        for r in entry_rows:
            entries_by_pattern[r["pattern_ref"]].append(r)

        # 2. Override detection from ledger_audit_log + current ledger_entries.classified_by
        audit_rows = cur.execute(
            """
            SELECT a.pattern_ref,
                   a.entry_id::text AS entry_id,
                   e.classified_by AS current_classified_by,
                   e.date AS entry_date
            FROM ledger_audit_log a
            JOIN ledger_entries e ON e.entry_id = a.entry_id
            WHERE a.pattern_ref = ANY(%s)
              AND a.entry_id IS NOT NULL
              AND a.action IN ('pattern_apply', 'classify', 'bulk-reclassify')
            """,
            (active_ids,),
        ).fetchall()

        # Deduplicate per (pattern_ref, entry_id)
        applied_entries_by_pattern: dict[str, dict[str, dict[str, Any]]] = {
            pid: {} for pid in active_ids
        }
        for r in audit_rows:
            pid = r["pattern_ref"]
            eid = r["entry_id"]
            applied_entries_by_pattern[pid][eid] = {
                "current_classified_by": r["current_classified_by"],
                "entry_date": r["entry_date"],
            }

        for pid in active_ids:
            pat_entries = entries_by_pattern[pid]
            recent_matches_in_stale_window = [
                r for r in pat_entries if r["date"] >= stale_cutoff
            ]
            # Also count audit-applied entries in stale window (even if later overridden)
            audit_in_stale_window = [
                info
                for info in applied_entries_by_pattern[pid].values()
                if info["entry_date"] >= stale_cutoff and info["entry_date"] <= as_of
            ]
            if not recent_matches_in_stale_window and not audit_in_stale_window:
                stale_warnings.append(
                    PatternHealthWarning(
                        pattern_id=pid,
                        kind="stale",
                        message=f"Active Recognition Pattern '{pid}' had 0 matches in the last {stale_days} days.",
                        metrics={"stale_days": stale_days, "recent_matches": 0},
                    )
                )

            # Override rate check
            applied_map = applied_entries_by_pattern[pid]
            total_applied = len(applied_map)
            if total_applied > 0:
                overridden_count = sum(
                    1
                    for info in applied_map.values()
                    if info["current_classified_by"] == "user"
                )
                override_rate = overridden_count / total_applied
                if (
                    overridden_count >= min_overrides
                    and override_rate >= override_rate_threshold
                ):
                    override_warnings.append(
                        PatternHealthWarning(
                            pattern_id=pid,
                            kind="high_override_rate",
                            message=(
                                f"Recognition Pattern '{pid}' was manually overridden on "
                                f"{overridden_count}/{total_applied} entries ({override_rate:.0%})."
                            ),
                            metrics={
                                "overridden_count": overridden_count,
                                "total_applied": total_applied,
                                "override_rate": round(override_rate, 4),
                            },
                        )
                    )

            # Drift checks: baseline [baseline_cutoff, recent_cutoff) vs recent [recent_cutoff, as_of]
            baseline_rows = [
                r for r in pat_entries if baseline_cutoff <= r["date"] < recent_cutoff
            ]
            recent_rows = [
                r for r in pat_entries if recent_cutoff <= r["date"] <= as_of
            ]

            if len(baseline_rows) >= 2 and len(recent_rows) >= 2:
                base_avg = sum((abs(Decimal(str(r["amount"]))) for r in baseline_rows), Decimal("0")) / len(baseline_rows)
                rec_avg = sum((abs(Decimal(str(r["amount"]))) for r in recent_rows), Decimal("0")) / len(recent_rows)
                if base_avg > 0:
                    amt_ratio = float(abs(rec_avg - base_avg) / base_avg)
                    if amt_ratio >= amount_drift_ratio:
                        drift_warnings.append(
                            PatternHealthWarning(
                                pattern_id=pid,
                                kind="amount_drift",
                                message=(
                                    f"Recognition Pattern '{pid}' average amount drifted from "
                                    f"${base_avg:.2f} to ${rec_avg:.2f} ({amt_ratio:.0%} change)."
                                ),
                                metrics={
                                    "baseline_avg": str(base_avg.quantize(Decimal("0.01"))),
                                    "recent_avg": str(rec_avg.quantize(Decimal("0.01"))),
                                    "change_ratio": round(amt_ratio, 4),
                                },
                            )
                        )

            if len(baseline_rows) >= 2 and len(recent_rows) > 0:
                freq_ratio = abs(len(recent_rows) - len(baseline_rows)) / len(baseline_rows)
                if freq_ratio >= frequency_drift_ratio:
                    drift_warnings.append(
                        PatternHealthWarning(
                            pattern_id=pid,
                            kind="frequency_drift",
                            message=(
                                f"Recognition Pattern '{pid}' match frequency shifted from "
                                f"{len(baseline_rows)} (prior 90d) to {len(recent_rows)} (recent 90d)."
                            ),
                            metrics={
                                "baseline_count": len(baseline_rows),
                                "recent_count": len(recent_rows),
                                "change_ratio": round(freq_ratio, 4),
                            },
                        )
                    )

    return PatternHealthReport(
        as_of=as_of,
        active_pattern_count=len(active_ids),
        stale_patterns=tuple(stale_warnings),
        override_warnings=tuple(override_warnings),
        drift_warnings=tuple(drift_warnings),
    )


def generate_pattern_health_report(
    dsn_or_conn: str | psycopg.Connection[Any],
    vault_root: Path | str,
    *,
    as_of: date | None = None,
    stale_days: int = 180,
    min_overrides: int = 2,
    override_rate_threshold: float = 0.25,
    amount_drift_ratio: float = 0.50,
    frequency_drift_ratio: float = 0.50,
) -> PatternHealthReport:
    """Generate non-blocking staleness, override, and drift warnings for active patterns."""
    effective_as_of = as_of or date.today()
    if isinstance(dsn_or_conn, str):
        with psycopg.connect(dsn_or_conn) as conn:
            return _compute_report_on_conn(
                conn,
                vault_root,
                as_of=effective_as_of,
                stale_days=stale_days,
                min_overrides=min_overrides,
                override_rate_threshold=override_rate_threshold,
                amount_drift_ratio=amount_drift_ratio,
                frequency_drift_ratio=frequency_drift_ratio,
            )
    return _compute_report_on_conn(
        dsn_or_conn,
        vault_root,
        as_of=effective_as_of,
        stale_days=stale_days,
        min_overrides=min_overrides,
        override_rate_threshold=override_rate_threshold,
        amount_drift_ratio=amount_drift_ratio,
        frequency_drift_ratio=frequency_drift_ratio,
    )
