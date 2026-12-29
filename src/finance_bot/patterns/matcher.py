"""Recognition Pattern matching, precedence resolution, and ledger application (ADR 0005)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any, Literal
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from finance_bot.patterns.models import RecognitionPattern
from finance_bot.uds.queries import json_safe


@dataclass(frozen=True)
class MatchOutcome:
    """Result of evaluating active Recognition Patterns against one ledger entry."""

    status: Literal["matched", "ambiguous", "unmatched"]
    winner: RecognitionPattern | None
    candidates: tuple[RecognitionPattern, ...]
    reason: str


@dataclass(frozen=True)
class ClassifiedEntryRecord:
    entry_id: str
    pattern_id: str
    category: str
    flag_added: str | None = None
    transfer_id: str | None = None


@dataclass(frozen=True)
class AmbiguousEntryRecord:
    entry_id: str
    inquiry_id: str
    candidate_ids: tuple[str, ...]
    categories: tuple[str, ...]


@dataclass(frozen=True)
class PatternApplyResult:
    batch_id: str
    classified: tuple[ClassifiedEntryRecord, ...]
    ambiguous: tuple[AmbiguousEntryRecord, ...]
    unmatched_count: int


def match_entry(
    entry: Mapping[str, Any],
    patterns: Sequence[RecognitionPattern],
) -> MatchOutcome:
    """Evaluate active patterns against a ledger entry using ADR 0005 precedence.

    Precedence:
      1. Highest explicit `priority` wins.
      2. Specificity tie-breaker (most non-null match predicates) wins.
      3. If top-ranked patterns disagree on `category`, return `ambiguous`.
    """
    matched = [
        p for p in patterns if p.status == "active" and p.match.matches(entry)
    ]
    if not matched:
        return MatchOutcome(
            status="unmatched",
            winner=None,
            candidates=(),
            reason="no active Recognition Pattern matched",
        )

    best_rank = max((p.priority, p.match.specificity) for p in matched)
    top_ranked = sorted(
        (p for p in matched if (p.priority, p.match.specificity) == best_rank),
        key=lambda p: p.id,
    )
    distinct_categories = {p.category for p in top_ranked}
    if len(distinct_categories) > 1:
        ids_str = ", ".join(f"{p.id} ({p.category})" for p in top_ranked)
        return MatchOutcome(
            status="ambiguous",
            winner=None,
            candidates=tuple(top_ranked),
            reason=(
                f"competing Recognition Patterns tied at priority={best_rank[0]}, "
                f"specificity={best_rank[1]} with conflicting categories: {ids_str}"
            ),
        )

    winner = top_ranked[0]
    return MatchOutcome(
        status="matched",
        winner=winner,
        candidates=tuple(top_ranked),
        reason=f"matched Recognition Pattern '{winner.id}' (priority={winner.priority}, specificity={winner.match.specificity})",
    )


def _pair_transfer_counterpart(
    cur: psycopg.Cursor[dict[str, Any]],
    *,
    entry: dict[str, Any],
    pattern: RecognitionPattern,
    batch_id: str,
    run_id: str | None,
) -> str | None:
    """Attempt to pair a treat_as_transfer entry with an opposite-sign counterpart within ±3 days."""
    entry_id = str(entry["entry_id"])
    amount = Decimal(str(entry["amount"]))
    entry_date = entry["date"]
    min_date = entry_date - timedelta(days=3)
    max_date = entry_date + timedelta(days=3)

    counterpart = cur.execute(
        """
        SELECT e.entry_id::text AS entry_id, e.amount
        FROM ledger_entries e
        WHERE e.entry_id <> %s
          AND e.linked_account_id <> %s
          AND e.status IN ('pending', 'posted')
          AND e.iso_currency_code = %s
          AND e.amount = %s
          AND e.date BETWEEN %s AND %s
          AND NOT EXISTS (
              SELECT 1 FROM internal_transfers t
              WHERE (t.out_entry_id = e.entry_id OR t.in_entry_id = e.entry_id)
                AND t.status IN ('auto_matched', 'confirmed')
          )
        ORDER BY ABS(e.date - %s) ASC, e.created_at ASC
        LIMIT 1
        """,
        (
            entry_id,
            entry["linked_account_id"],
            entry["iso_currency_code"],
            -amount,
            min_date,
            max_date,
            entry_date,
        ),
    ).fetchone()

    if counterpart is None:
        return None

    other_id = str(counterpart["entry_id"])
    if amount >= 0:
        out_id, in_id = entry_id, other_id
    else:
        out_id, in_id = other_id, entry_id

    row = cur.execute(
        """
        INSERT INTO internal_transfers (
            out_entry_id, in_entry_id, match_method, status, decided_by
        )
        VALUES (%s, %s, 'manual', 'confirmed', %s)
        ON CONFLICT (out_entry_id, in_entry_id) DO UPDATE SET
            status = 'confirmed',
            decided_by = EXCLUDED.decided_by,
            paired_at = now()
        RETURNING transfer_id, out_entry_id, in_entry_id, match_method, status, decided_by
        """,
        (out_id, in_id, f"pattern:{pattern.id}"),
    ).fetchone()
    assert row is not None
    transfer_id = str(row["transfer_id"])
    cur.execute(
        """
        INSERT INTO ledger_audit_log (
            batch_id, run_id, entry_id, action, reason, pattern_ref, after_snapshot
        )
        VALUES (%s, %s, %s, 'pair-transfer', %s, %s, %s)
        """,
        (
            batch_id,
            run_id,
            out_id,
            f"Paired Internal Transfer via Recognition Pattern '{pattern.id}'",
            pattern.id,
            Jsonb(json_safe(row)),
        ),
    )
    return transfer_id


def _apply_on_conn(
    conn: psycopg.Connection[Any],
    patterns: Sequence[RecognitionPattern],
    *,
    entry_ids: Sequence[str] | None = None,
    run_id: str | None = None,
) -> PatternApplyResult:
    batch_id = str(uuid4())
    active_patterns = [p for p in patterns if p.status == "active"]

    with conn.cursor(row_factory=dict_row) as cur:
        clauses = [
            "e.status IN ('pending', 'posted')",
            "(e.classified_by IS NULL OR e.classified_by = 'plaid')",
        ]
        params: list[Any] = []
        if entry_ids is not None:
            id_list = [str(eid) for eid in entry_ids]
            if not id_list:
                return PatternApplyResult(
                    batch_id=batch_id,
                    classified=(),
                    ambiguous=(),
                    unmatched_count=0,
                )
            clauses.append("e.entry_id = ANY(%s::uuid[])")
            params.append(id_list)

        where = " AND ".join(clauses)
        rows = cur.execute(
            f"""
            SELECT e.entry_id::text AS entry_id,
                   e.plaid_transaction_id,
                   e.linked_account_id,
                   a.mask AS account_mask,
                   e.status,
                   e.superseded_by_entry_id,
                   e.amount,
                   e.iso_currency_code,
                   e.date,
                   e.original_description,
                   e.plaid_name,
                   e.merchant_name,
                   e.payment_channel,
                   e.category,
                   e.merchant_display,
                   e.classified_by,
                   e.pattern_ref,
                   e.classified_at
            FROM ledger_entries e
            JOIN linked_accounts a ON a.linked_account_id = e.linked_account_id
            WHERE {where}
            ORDER BY e.date ASC, e.created_at ASC, e.entry_id ASC
            """,
            params,
        ).fetchall()

        classified: list[ClassifiedEntryRecord] = []
        ambiguous: list[AmbiguousEntryRecord] = []
        unmatched_count = 0

        for entry in rows:
            eid = str(entry["entry_id"])
            outcome = match_entry(entry, active_patterns)

            if outcome.status == "unmatched":
                unmatched_count += 1
                continue

            if outcome.status == "ambiguous":
                cand_ids = tuple(p.id for p in outcome.candidates)
                cand_cats = tuple(p.category for p in outcome.candidates)
                existing_inq = cur.execute(
                    """
                    SELECT inquiry_id::text AS inquiry_id
                    FROM inquiries
                    WHERE entry_id = %s
                      AND kind = 'ambiguous_pattern_match'
                      AND status = 'open'
                    LIMIT 1
                    """,
                    (eid,),
                ).fetchone()
                if existing_inq is not None:
                    inq_id = str(existing_inq["inquiry_id"])
                else:
                    inq_row = cur.execute(
                        """
                        INSERT INTO inquiries (entry_id, kind, reason, status)
                        VALUES (%s, 'ambiguous_pattern_match', %s, 'open')
                        RETURNING inquiry_id::text AS inquiry_id, entry_id, kind, reason, status
                        """,
                        (eid, outcome.reason),
                    ).fetchone()
                    assert inq_row is not None
                    inq_id = str(inq_row["inquiry_id"])
                    cur.execute(
                        """
                        INSERT INTO ledger_audit_log (
                            batch_id, run_id, entry_id, action, reason, after_snapshot
                        )
                        VALUES (%s, %s, %s, 'open_inquiry', %s, %s)
                        """,
                        (
                            batch_id,
                            run_id,
                            eid,
                            outcome.reason,
                            Jsonb(json_safe(inq_row)),
                        ),
                    )
                ambiguous.append(
                    AmbiguousEntryRecord(
                        entry_id=eid,
                        inquiry_id=inq_id,
                        candidate_ids=cand_ids,
                        categories=cand_cats,
                    )
                )
                continue

            winner = outcome.winner
            assert winner is not None
            before_snapshot = {
                "entry_id": eid,
                "status": entry["status"],
                "superseded_by_entry_id": json_safe(entry["superseded_by_entry_id"]),
                "category": entry["category"],
                "merchant_display": entry["merchant_display"],
                "classified_by": entry["classified_by"],
                "pattern_ref": entry["pattern_ref"],
                "classified_at": json_safe(entry["classified_at"]),
            }

            after_row = cur.execute(
                """
                UPDATE ledger_entries
                SET category = %s,
                    merchant_display = COALESCE(%s, merchant_display),
                    classified_by = 'pattern',
                    pattern_ref = %s,
                    classified_at = now(),
                    updated_at = now()
                WHERE entry_id = %s
                RETURNING entry_id, status, superseded_by_entry_id, category,
                          merchant_display, classified_by, pattern_ref, classified_at
                """,
                (winner.category, winner.merchant_display, winner.id, eid),
            ).fetchone()

            cur.execute(
                """
                INSERT INTO ledger_audit_log (
                    batch_id, run_id, entry_id, action, reason, pattern_ref,
                    before_snapshot, after_snapshot
                )
                VALUES (%s, %s, %s, 'pattern_apply', %s, %s, %s, %s)
                """,
                (
                    batch_id,
                    run_id,
                    eid,
                    outcome.reason,
                    winner.id,
                    Jsonb(before_snapshot),
                    Jsonb(json_safe(after_row)),
                ),
            )

            flag_added: str | None = None
            if winner.default_flag:
                existing_flag = cur.execute(
                    """
                    SELECT flag_id FROM entry_flags
                    WHERE entry_id = %s AND flag_type = %s AND status = 'active'
                    LIMIT 1
                    """,
                    (eid, winner.default_flag),
                ).fetchone()
                if existing_flag is None:
                    flag_row = cur.execute(
                        """
                        INSERT INTO entry_flags (entry_id, flag_type, status, reason)
                        VALUES (%s, %s, 'active', %s)
                        RETURNING flag_id, entry_id, flag_type, status, reason
                        """,
                        (
                            eid,
                            winner.default_flag,
                            f"Default flag from Recognition Pattern '{winner.id}'",
                        ),
                    ).fetchone()
                    cur.execute(
                        """
                        INSERT INTO ledger_audit_log (
                            batch_id, run_id, entry_id, action, reason, pattern_ref, after_snapshot
                        )
                        VALUES (%s, %s, %s, 'flag', %s, %s, %s)
                        """,
                        (
                            batch_id,
                            run_id,
                            eid,
                            f"Default flag from Recognition Pattern '{winner.id}'",
                            winner.id,
                            Jsonb(json_safe(flag_row)),
                        ),
                    )
                    flag_added = winner.default_flag

            transfer_id: str | None = None
            if winner.treat_as_transfer:
                transfer_id = _pair_transfer_counterpart(
                    cur,
                    entry=entry,
                    pattern=winner,
                    batch_id=batch_id,
                    run_id=run_id,
                )

            classified.append(
                ClassifiedEntryRecord(
                    entry_id=eid,
                    pattern_id=winner.id,
                    category=winner.category,
                    flag_added=flag_added,
                    transfer_id=transfer_id,
                )
            )

    return PatternApplyResult(
        batch_id=batch_id,
        classified=tuple(classified),
        ambiguous=tuple(ambiguous),
        unmatched_count=unmatched_count,
    )


def apply_patterns_to_ledger(
    dsn_or_conn: str | psycopg.Connection[Any],
    patterns: Sequence[RecognitionPattern],
    *,
    entry_ids: Sequence[str] | None = None,
    run_id: str | None = None,
) -> PatternApplyResult:
    """Apply active Recognition Patterns to unclassified ledger entries."""
    if isinstance(dsn_or_conn, str):
        with psycopg.connect(dsn_or_conn) as conn:
            with conn.transaction():
                return _apply_on_conn(
                    conn,
                    patterns,
                    entry_ids=entry_ids,
                    run_id=run_id,
                )
    return _apply_on_conn(
        dsn_or_conn,
        patterns,
        entry_ids=entry_ids,
        run_id=run_id,
    )
