"""Configurable Inquiry trigger evaluation against Postgres ledger_entries (ADR 0004)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from finance_bot.budget.config import RulesConfig

INQUIRY_KIND_HOLD_AMBIGUOUS = "hold_reconciliation_ambiguous"
INQUIRY_KIND_HOLD_DRIFT = "hold_drift_out_of_tolerance"
INQUIRY_KIND_TRANSFER_CANDIDATE = "transfer_candidate"
INQUIRY_KIND_REMOVED_HOLD_WITH_CONTEXT = "removed_hold_with_context"

PRESERVED_INQUIRY_KINDS: frozenset[str] = frozenset(
    {
        INQUIRY_KIND_HOLD_AMBIGUOUS,
        INQUIRY_KIND_HOLD_DRIFT,
        INQUIRY_KIND_TRANSFER_CANDIDATE,
        INQUIRY_KIND_REMOVED_HOLD_WITH_CONTEXT,
        # Legacy aliases preserved for backwards compatibility
        "ambiguous_hold_match",
        "hold_drift",
    }
)


@dataclass(frozen=True)
class InquiryDecision:
    """Single evaluation outcome for a ledger entry or transfer candidate."""

    entry_id: str | None
    transfer_id: str | None
    kind: str
    action: str  # "opened" | "existing" | "skipped"
    reason: str
    inquiry_id: str | None = None


@dataclass(frozen=True)
class InquiryEvaluationResult:
    """Aggregated result of evaluating Inquiry triggers."""

    opened: tuple[InquiryDecision, ...]
    existing: tuple[InquiryDecision, ...]
    skipped: tuple[InquiryDecision, ...]
    max_threads_per_sync: int

    @property
    def threads_to_post(self) -> tuple[InquiryDecision, ...]:
        return self.opened[: self.max_threads_per_sync]

    @property
    def overflow_count(self) -> int:
        return max(0, len(self.opened) - self.max_threads_per_sync)


def _open_or_find_inquiry(
    conn: psycopg.Connection,
    *,
    entry_id: str | None,
    transfer_id: str | None,
    kind: str,
    reason: str,
    existing_open: dict[tuple[str | None, str | None, str], str],
) -> tuple[str, bool]:
    """Ensure an open Inquiry exists for (entry_id, transfer_id, kind).

    Returns (inquiry_id, created_new).
    """
    key = (entry_id, transfer_id, kind)
    if key in existing_open:
        return existing_open[key], False

    row = conn.execute(
        """
        INSERT INTO inquiries (entry_id, transfer_id, kind, reason, status)
        VALUES (%s, %s, %s, %s, 'open')
        RETURNING inquiry_id
        """,
        (entry_id, transfer_id, kind, reason),
    ).fetchone()
    inquiry_id = str(row["inquiry_id"] if isinstance(row, dict) else row[0])
    existing_open[key] = inquiry_id

    conn.execute(
        """
        INSERT INTO ledger_audit_log (entry_id, action, reason, after_snapshot)
        VALUES (%s, 'open_inquiry', %s, %s)
        """,
        (
            entry_id,
            reason,
            Jsonb(
                {
                    "inquiry_id": inquiry_id,
                    "entry_id": entry_id,
                    "transfer_id": transfer_id,
                    "kind": kind,
                    "status": "open",
                }
            ),
        ),
    )
    return inquiry_id, True


def _evaluate_on_conn(
    conn: psycopg.Connection,
    rules: RulesConfig,
    *,
    entry_ids: Sequence[str] | None = None,
) -> InquiryEvaluationResult:
    thresholds = rules.inquiry_thresholds
    silent_levels = {lvl.upper() for lvl in thresholds.silent_confidence_levels}

    with conn.cursor(row_factory=dict_row) as cur:
        if entry_ids is not None:
            id_list = [str(eid) for eid in entry_ids]
            if not id_list:
                return InquiryEvaluationResult(
                    opened=(),
                    existing=(),
                    skipped=(),
                    max_threads_per_sync=thresholds.max_threads_per_sync,
                )
            entries: list[dict[str, Any]] = cur.execute(
                """
                SELECT entry_id::text AS entry_id,
                       plaid_transaction_id,
                       status,
                       amount,
                       personal_finance_category_confidence,
                       classified_by,
                       pattern_ref,
                       merchant_name,
                       plaid_name
                FROM ledger_entries
                WHERE entry_id = ANY(%s::uuid[])
                ORDER BY date ASC, created_at ASC, entry_id ASC
                """,
                (id_list,),
            ).fetchall()
        else:
            entries = cur.execute(
                """
                SELECT entry_id::text AS entry_id,
                       plaid_transaction_id,
                       status,
                       amount,
                       personal_finance_category_confidence,
                       classified_by,
                       pattern_ref,
                       merchant_name,
                       plaid_name
                FROM ledger_entries
                ORDER BY date ASC, created_at ASC, entry_id ASC
                """
            ).fetchall()

        if not entries:
            return InquiryEvaluationResult(
                opened=(),
                existing=(),
                skipped=(),
                max_threads_per_sync=thresholds.max_threads_per_sync,
            )

        eval_ids = [e["entry_id"] for e in entries]

        # Entries participating in auto_matched or confirmed Internal Transfers
        xfer_rows = cur.execute(
            """
            SELECT out_entry_id::text AS out_id, in_entry_id::text AS in_id
            FROM internal_transfers
            WHERE status IN ('auto_matched', 'confirmed')
              AND (out_entry_id = ANY(%s::uuid[]) OR in_entry_id = ANY(%s::uuid[]))
            """,
            (eval_ids, eval_ids),
        ).fetchall()
        excluded_transfer_entries: set[str] = set()
        for r in xfer_rows:
            excluded_transfer_entries.add(r["out_id"])
            excluded_transfer_entries.add(r["in_id"])

        # Existing open inquiries for these entries
        open_inq_rows = cur.execute(
            """
            SELECT inquiry_id::text AS inquiry_id,
                   entry_id::text AS entry_id,
                   transfer_id::text AS transfer_id,
                   kind,
                   reason
            FROM inquiries
            WHERE status = 'open'
              AND entry_id = ANY(%s::uuid[])
            ORDER BY created_at ASC
            """,
            (eval_ids,),
        ).fetchall()

        existing_open: dict[tuple[str | None, str | None, str], str] = {}
        open_by_entry: dict[str, list[dict[str, Any]]] = {}
        for r in open_inq_rows:
            key = (r["entry_id"], r["transfer_id"], r["kind"])
            existing_open[key] = r["inquiry_id"]
            if r["entry_id"] is not None:
                open_by_entry.setdefault(r["entry_id"], []).append(r)

        # User context check for removed holds (annotations, flags, or open inquiries)
        ann_ids = {
            r["entry_id"]
            for r in cur.execute(
                """
                SELECT DISTINCT entry_id::text AS entry_id
                FROM entry_annotations
                WHERE entry_id = ANY(%s::uuid[])
                """,
                (eval_ids,),
            ).fetchall()
        }
        flag_ids = {
            r["entry_id"]
            for r in cur.execute(
                """
                SELECT DISTINCT entry_id::text AS entry_id
                FROM entry_flags
                WHERE entry_id = ANY(%s::uuid[])
                """,
                (eval_ids,),
            ).fetchall()
        }

    opened: list[InquiryDecision] = []
    existing: list[InquiryDecision] = []
    skipped: list[InquiryDecision] = []
    recorded_existing_ids: set[str] = set()

    for entry in entries:
        eid: str = entry["entry_id"]
        status: str = entry["status"]
        amount = Decimal(str(entry["amount"]))
        abs_amount = abs(amount)
        classified_by: str | None = entry["classified_by"]
        confidence = (entry["personal_finance_category_confidence"] or "").strip().upper()
        label = entry["merchant_name"] or entry["plaid_name"] or entry["plaid_transaction_id"]

        # Preserve any already-open drift/transfer/removed inquiries from sync
        has_preserved_open_inquiry = False
        for open_inq in open_by_entry.get(eid, ()):
            if open_inq["kind"] in PRESERVED_INQUIRY_KINDS:
                has_preserved_open_inquiry = True
                inq_id = open_inq["inquiry_id"]
                if inq_id not in recorded_existing_ids:
                    recorded_existing_ids.add(inq_id)
                    existing.append(
                        InquiryDecision(
                            entry_id=eid,
                            transfer_id=open_inq["transfer_id"],
                            kind=open_inq["kind"],
                            action="existing",
                            reason=open_inq["reason"],
                            inquiry_id=inq_id,
                        )
                    )

        if status == "superseded":
            skipped.append(
                InquiryDecision(
                    entry_id=eid,
                    transfer_id=None,
                    kind="none",
                    action="skipped",
                    reason="superseded Pending Hold",
                )
            )
            continue

        if eid in excluded_transfer_entries:
            skipped.append(
                InquiryDecision(
                    entry_id=eid,
                    transfer_id=None,
                    kind="none",
                    action="skipped",
                    reason="auto_matched or confirmed Internal Transfer leg",
                )
            )
            continue

        if classified_by == "pattern":
            skipped.append(
                InquiryDecision(
                    entry_id=eid,
                    transfer_id=None,
                    kind="none",
                    action="skipped",
                    reason=f"matched Recognition Pattern '{entry['pattern_ref']}'",
                )
            )
            continue

        if classified_by == "user":
            skipped.append(
                InquiryDecision(
                    entry_id=eid,
                    transfer_id=None,
                    kind="none",
                    action="skipped",
                    reason="already classified by user",
                )
            )
            continue

        if status == "removed":
            has_context = (eid in ann_ids) or (eid in flag_ids) or bool(open_by_entry.get(eid))
            if has_context:
                reason = (
                    f"Removed Pending Hold ({label}, ${abs_amount:.2f}) carried user context "
                    "(Annotation, Flag, or open Inquiry) without settling."
                )
                inq_id, created = _open_or_find_inquiry(
                    conn,
                    entry_id=eid,
                    transfer_id=None,
                    kind="removed_hold_with_context",
                    reason=reason,
                    existing_open=existing_open,
                )
                if created:
                    opened.append(
                        InquiryDecision(
                            entry_id=eid,
                            transfer_id=None,
                            kind="removed_hold_with_context",
                            action="opened",
                            reason=reason,
                            inquiry_id=inq_id,
                        )
                    )
                elif inq_id not in recorded_existing_ids:
                    recorded_existing_ids.add(inq_id)
                    existing.append(
                        InquiryDecision(
                            entry_id=eid,
                            transfer_id=None,
                            kind="removed_hold_with_context",
                            action="existing",
                            reason=reason,
                            inquiry_id=inq_id,
                        )
                    )
            else:
                skipped.append(
                    InquiryDecision(
                        entry_id=eid,
                        transfer_id=None,
                        kind="none",
                        action="skipped",
                        reason="bare removed Pending Hold without user context",
                    )
                )
            continue

        if status == "pending":
            if abs_amount >= thresholds.large_pending_hold_amount:
                reason = (
                    f"Large Pending Hold ({label}, ${abs_amount:.2f}) meets/exceeds "
                    f"${thresholds.large_pending_hold_amount:.2f} threshold."
                )
                inq_id, created = _open_or_find_inquiry(
                    conn,
                    entry_id=eid,
                    transfer_id=None,
                    kind="large_pending_hold",
                    reason=reason,
                    existing_open=existing_open,
                )
                decision = InquiryDecision(
                    entry_id=eid,
                    transfer_id=None,
                    kind="large_pending_hold",
                    action="opened" if created else "existing",
                    reason=reason,
                    inquiry_id=inq_id,
                )
                if created:
                    opened.append(decision)
                elif inq_id not in recorded_existing_ids:
                    recorded_existing_ids.add(inq_id)
                    existing.append(decision)
            else:
                skipped.append(
                    InquiryDecision(
                        entry_id=eid,
                        transfer_id=None,
                        kind="none",
                        action="skipped",
                        reason=(
                            f"routine Pending Hold (${abs_amount:.2f} < "
                            f"${thresholds.large_pending_hold_amount:.2f}); waiting for settlement"
                        ),
                    )
                )
            continue

        if status == "posted":
            if has_preserved_open_inquiry:
                continue
            if confidence in silent_levels and abs_amount < thresholds.unmatched_posted_amount:
                skipped.append(
                    InquiryDecision(
                        entry_id=eid,
                        transfer_id=None,
                        kind="none",
                        action="skipped",
                        reason=(
                            f"silent Posted Transaction ({confidence} confidence, "
                            f"${abs_amount:.2f} < ${thresholds.unmatched_posted_amount:.2f})"
                        ),
                    )
                )
            else:
                reason = (
                    f"Unmatched Posted Transaction ({label}, ${abs_amount:.2f}, "
                    f"confidence={confidence or 'NONE'}) requires clarification."
                )
                inq_id, created = _open_or_find_inquiry(
                    conn,
                    entry_id=eid,
                    transfer_id=None,
                    kind="unmatched_posted_transaction",
                    reason=reason,
                    existing_open=existing_open,
                )
                decision = InquiryDecision(
                    entry_id=eid,
                    transfer_id=None,
                    kind="unmatched_posted_transaction",
                    action="opened" if created else "existing",
                    reason=reason,
                    inquiry_id=inq_id,
                )
                if created:
                    opened.append(decision)
                elif inq_id not in recorded_existing_ids:
                    recorded_existing_ids.add(inq_id)
                    existing.append(decision)

    return InquiryEvaluationResult(
        opened=tuple(opened),
        existing=tuple(existing),
        skipped=tuple(skipped),
        max_threads_per_sync=thresholds.max_threads_per_sync,
    )


def evaluate_inquiry_triggers(
    dsn_or_conn: str | psycopg.Connection,
    rules: RulesConfig,
    *,
    entry_ids: Sequence[str] | None = None,
) -> InquiryEvaluationResult:
    """Evaluate ledger entries against rules.yaml Inquiry thresholds idempotently."""
    if isinstance(dsn_or_conn, str):
        with psycopg.connect(dsn_or_conn) as conn:
            with conn.transaction():
                return _evaluate_on_conn(conn, rules, entry_ids=entry_ids)
    return _evaluate_on_conn(dsn_or_conn, rules, entry_ids=entry_ids)
