"""Staged DB write-intents buffer, validation, and host-side transactional executor."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import threading
from typing import Any
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from finance_bot.uds.queries import json_safe

VALID_MUTATION_ACTIONS: frozenset[str] = frozenset(
    {
        "annotate",
        "flag",
        "unflag",
        "classify",
        "bulk-reclassify",
        "link-hold",
        "pair-transfer",
        "unpair-transfer",
        "open-inquiry",
        "resolve-inquiry",
        "rollback-pattern",
    }
)

VALID_CLASSIFIED_BY: frozenset[str] = frozenset({"plaid", "pattern", "user"})
VALID_MATCH_METHODS: frozenset[str] = frozenset(
    {"mask_and_auth", "mask_only", "auth_datetime", "fuzzy_window", "manual"}
)
VALID_TRANSFER_STATUSES: frozenset[str] = frozenset(
    {"auto_matched", "confirmed", "rejected"}
)
VALID_INQUIRY_RESOLUTIONS: frozenset[str] = frozenset({"resolved", "dismissed"})


@dataclass(frozen=True)
class WriteIntent:
    """A single validated, staged ledger mutation awaiting commit-gate execution."""

    intent_id: str
    action: str
    params: dict[str, Any]
    reason: str
    pattern_ref: str | None = None
    run_id: str | None = None
    staged_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "intent_id": self.intent_id,
            "action": self.action,
            "params": self.params,
            "reason": self.reason,
            "pattern_ref": self.pattern_ref,
            "run_id": self.run_id,
            "staged_at": self.staged_at,
        }


def _require_non_empty_str(payload: dict[str, Any], key: str) -> str:
    raw = payload.get(key)
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{key} is required and must be a non-empty string")
    return raw.strip()


def validate_and_build_intent(
    action: str,
    payload: dict[str, Any],
    *,
    default_run_id: str | None = None,
) -> WriteIntent:
    """Validate mutation payload and construct a staged WriteIntent."""
    if action not in VALID_MUTATION_ACTIONS:
        raise KeyError(action)

    reason = _require_non_empty_str(payload, "reason")
    pattern_ref_raw = payload.get("pattern_ref")
    pattern_ref = (
        pattern_ref_raw.strip()
        if isinstance(pattern_ref_raw, str) and pattern_ref_raw.strip()
        else None
    )
    run_id_raw = payload.get("run_id") or default_run_id
    run_id = (
        run_id_raw.strip()
        if isinstance(run_id_raw, str) and run_id_raw.strip()
        else None
    )

    params: dict[str, Any]
    if action == "annotate":
        params = {
            "entry_id": _require_non_empty_str(payload, "entry_id"),
            "body": _require_non_empty_str(payload, "body"),
            "created_by": (payload.get("created_by") or "user").strip(),
        }
    elif action == "flag":
        params = {
            "entry_id": _require_non_empty_str(payload, "entry_id"),
            "flag_type": _require_non_empty_str(payload, "flag_type"),
        }
    elif action == "unflag":
        flag_id = (payload.get("flag_id") or "").strip() or None
        entry_id = (payload.get("entry_id") or "").strip() or None
        flag_type = (payload.get("flag_type") or "").strip() or None
        if not flag_id and not (entry_id and flag_type):
            raise ValueError("unflag requires flag_id or both entry_id and flag_type")
        resolution = (payload.get("resolution") or "").strip() or None
        params = {
            "flag_id": flag_id,
            "entry_id": entry_id,
            "flag_type": flag_type,
            "resolution": resolution,
        }
    elif action == "classify":
        classified_by = (payload.get("classified_by") or "user").strip()
        if classified_by not in VALID_CLASSIFIED_BY:
            raise ValueError(f"invalid classified_by: {classified_by}")
        merchant_display = (payload.get("merchant_display") or "").strip() or None
        params = {
            "entry_id": _require_non_empty_str(payload, "entry_id"),
            "category": _require_non_empty_str(payload, "category"),
            "merchant_display": merchant_display,
            "classified_by": classified_by,
        }
    elif action == "bulk-reclassify":
        classified_by = (payload.get("classified_by") or "pattern").strip()
        if classified_by not in VALID_CLASSIFIED_BY:
            raise ValueError(f"invalid classified_by: {classified_by}")
        entry_ids = payload.get("entry_ids") or []
        if isinstance(entry_ids, str):
            entry_ids = [x.strip() for x in entry_ids.split(",") if x.strip()]
        elif isinstance(entry_ids, list):
            entry_ids = [str(x).strip() for x in entry_ids if str(x).strip()]
        else:
            raise ValueError("entry_ids must be a list of UUID strings")
        match_text = (payload.get("match_text") or "").strip() or None
        account_id = (payload.get("account_id") or "").strip() or None
        current_category = (payload.get("current_category") or "").strip() or None
        if not entry_ids and not match_text and not account_id and not current_category:
            raise ValueError(
                "bulk-reclassify requires entry_ids or at least one filter "
                "(match_text, account_id, current_category)"
            )
        merchant_display = (payload.get("merchant_display") or "").strip() or None
        params = {
            "category": _require_non_empty_str(payload, "category"),
            "merchant_display": merchant_display,
            "classified_by": classified_by,
            "entry_ids": entry_ids,
            "match_text": match_text,
            "account_id": account_id,
            "current_category": current_category,
            "overwrite_user": bool(payload.get("overwrite_user", False)),
        }
    elif action == "link-hold":
        hold_entry_id = _require_non_empty_str(payload, "hold_entry_id")
        posted_entry_id = _require_non_empty_str(payload, "posted_entry_id")
        if hold_entry_id == posted_entry_id:
            raise ValueError("hold_entry_id and posted_entry_id must differ")
        params = {
            "hold_entry_id": hold_entry_id,
            "posted_entry_id": posted_entry_id,
        }
    elif action == "pair-transfer":
        out_entry_id = _require_non_empty_str(payload, "out_entry_id")
        in_entry_id = _require_non_empty_str(payload, "in_entry_id")
        if out_entry_id == in_entry_id:
            raise ValueError("out_entry_id and in_entry_id must differ")
        match_method = (payload.get("match_method") or "manual").strip()
        if match_method not in VALID_MATCH_METHODS:
            raise ValueError(f"invalid match_method: {match_method}")
        status = (payload.get("status") or "confirmed").strip()
        if status not in VALID_TRANSFER_STATUSES:
            raise ValueError(f"invalid transfer status: {status}")
        params = {
            "out_entry_id": out_entry_id,
            "in_entry_id": in_entry_id,
            "match_method": match_method,
            "status": status,
            "decided_by": (payload.get("decided_by") or "user").strip(),
        }
    elif action == "unpair-transfer":
        params = {
            "transfer_id": _require_non_empty_str(payload, "transfer_id"),
            "decided_by": (payload.get("decided_by") or "user").strip(),
        }
    elif action == "open-inquiry":
        entry_id = (payload.get("entry_id") or "").strip() or None
        transfer_id = (payload.get("transfer_id") or "").strip() or None
        if not entry_id and not transfer_id:
            raise ValueError("open-inquiry requires entry_id or transfer_id")
        params = {
            "entry_id": entry_id,
            "transfer_id": transfer_id,
            "kind": _require_non_empty_str(payload, "kind"),
        }
    elif action == "resolve-inquiry":
        status = (payload.get("status") or "resolved").strip()
        if status not in VALID_INQUIRY_RESOLUTIONS:
            raise ValueError(f"invalid inquiry resolution status: {status}")
        params = {
            "inquiry_id": _require_non_empty_str(payload, "inquiry_id"),
            "status": status,
        }
    elif action == "rollback-pattern":
        batch_id = (payload.get("batch_id") or "").strip() or None
        if not pattern_ref and not batch_id:
            raise ValueError("rollback-pattern requires pattern_ref or batch_id")
        params = {
            "pattern_ref": pattern_ref,
            "batch_id": batch_id,
        }
    else:
        raise KeyError(action)

    return WriteIntent(
        intent_id=str(uuid4()),
        action=action,
        params=params,
        reason=reason,
        pattern_ref=pattern_ref,
        run_id=run_id,
    )


class StagedIntentBuffer:
    """Thread-safe in-memory buffer of staged write-intents for one UDS session."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._intents: list[WriteIntent] = []

    def append(self, intent: WriteIntent) -> int:
        with self._lock:
            self._intents.append(intent)
            return len(self._intents)

    def snapshot(self) -> list[WriteIntent]:
        with self._lock:
            return list(self._intents)

    def drain(self) -> list[WriteIntent]:
        with self._lock:
            drained = list(self._intents)
            self._intents.clear()
            return drained

    def clear(self) -> None:
        with self._lock:
            self._intents.clear()


def _insert_audit_log(
    cur: psycopg.Cursor[dict[str, Any]],
    *,
    batch_id: str,
    run_id: str | None,
    entry_id: str | None,
    action: str,
    reason: str,
    pattern_ref: str | None,
    before_snapshot: dict[str, Any] | None,
    after_snapshot: dict[str, Any] | None,
) -> None:
    cur.execute(
        """
        INSERT INTO ledger_audit_log (
            batch_id, run_id, entry_id, action, reason, pattern_ref,
            before_snapshot, after_snapshot
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            batch_id,
            run_id,
            entry_id,
            action,
            reason,
            pattern_ref,
            Jsonb(json_safe(before_snapshot)) if before_snapshot is not None else None,
            Jsonb(json_safe(after_snapshot)) if after_snapshot is not None else None,
        ),
    )


def _fetch_entry_classification_snapshot(
    cur: psycopg.Cursor[dict[str, Any]],
    entry_id: str,
) -> dict[str, Any] | None:
    row = cur.execute(
        """
        SELECT entry_id, status, superseded_by_entry_id, category,
               merchant_display, classified_by, pattern_ref, classified_at
        FROM ledger_entries
        WHERE entry_id = %s
        """,
        (entry_id,),
    ).fetchone()
    return json_safe(row) if row is not None else None


def _apply_one_intent(
    cur: psycopg.Cursor[dict[str, Any]],
    intent: WriteIntent,
    *,
    batch_id: str,
    effective_run_id: str | None,
) -> dict[str, Any]:
    action = intent.action
    p = intent.params

    if action == "annotate":
        row = cur.execute(
            """
            INSERT INTO entry_annotations (entry_id, body, created_by)
            VALUES (%s, %s, %s)
            RETURNING annotation_id, entry_id, body, created_by, created_at
            """,
            (p["entry_id"], p["body"], p["created_by"]),
        ).fetchone()
        after = json_safe(row)
        _insert_audit_log(
            cur,
            batch_id=batch_id,
            run_id=effective_run_id,
            entry_id=p["entry_id"],
            action=action,
            reason=intent.reason,
            pattern_ref=intent.pattern_ref,
            before_snapshot=None,
            after_snapshot=after,
        )
        return {
            "intent_id": intent.intent_id,
            "action": action,
            "batch_id": batch_id,
            "affected_rows": 1,
            "annotation_id": after["annotation_id"],
        }

    if action == "flag":
        row = cur.execute(
            """
            INSERT INTO entry_flags (entry_id, flag_type, status, reason)
            VALUES (%s, %s, 'active', %s)
            RETURNING flag_id, entry_id, flag_type, status, reason, created_at
            """,
            (p["entry_id"], p["flag_type"], intent.reason),
        ).fetchone()
        after = json_safe(row)
        _insert_audit_log(
            cur,
            batch_id=batch_id,
            run_id=effective_run_id,
            entry_id=p["entry_id"],
            action=action,
            reason=intent.reason,
            pattern_ref=intent.pattern_ref,
            before_snapshot=None,
            after_snapshot=after,
        )
        return {
            "intent_id": intent.intent_id,
            "action": action,
            "batch_id": batch_id,
            "affected_rows": 1,
            "flag_id": after["flag_id"],
        }

    if action == "unflag":
        if p.get("flag_id"):
            before_rows = cur.execute(
                """
                SELECT flag_id, entry_id, flag_type, status, reason, resolution, resolved_at
                FROM entry_flags
                WHERE flag_id = %s AND status = 'active'
                """,
                (p["flag_id"],),
            ).fetchall()
        else:
            before_rows = cur.execute(
                """
                SELECT flag_id, entry_id, flag_type, status, reason, resolution, resolved_at
                FROM entry_flags
                WHERE entry_id = %s AND flag_type = %s AND status = 'active'
                """,
                (p["entry_id"], p["flag_type"]),
            ).fetchall()
        if not before_rows:
            raise LookupError("no active flag matched unflag target")

        updated_ids: list[str] = []
        for before in before_rows:
            after = cur.execute(
                """
                UPDATE entry_flags
                SET status = 'resolved',
                    resolution = COALESCE(%s, resolution),
                    resolved_at = now()
                WHERE flag_id = %s
                RETURNING flag_id, entry_id, flag_type, status, reason, resolution, resolved_at
                """,
                (p.get("resolution"), before["flag_id"]),
            ).fetchone()
            _insert_audit_log(
                cur,
                batch_id=batch_id,
                run_id=effective_run_id,
                entry_id=str(before["entry_id"]),
                action=action,
                reason=intent.reason,
                pattern_ref=intent.pattern_ref,
                before_snapshot=json_safe(before),
                after_snapshot=json_safe(after),
            )
            updated_ids.append(str(before["flag_id"]))
        return {
            "intent_id": intent.intent_id,
            "action": action,
            "batch_id": batch_id,
            "affected_rows": len(updated_ids),
            "flag_ids": updated_ids,
        }

    if action == "classify":
        before = _fetch_entry_classification_snapshot(cur, p["entry_id"])
        if before is None:
            raise LookupError(f"ledger entry not found: {p['entry_id']}")
        after = cur.execute(
            """
            UPDATE ledger_entries
            SET category = %s,
                merchant_display = COALESCE(%s, merchant_display),
                classified_by = %s,
                pattern_ref = %s,
                classified_at = now(),
                updated_at = now()
            WHERE entry_id = %s
            RETURNING entry_id, status, superseded_by_entry_id, category,
                      merchant_display, classified_by, pattern_ref, classified_at
            """,
            (
                p["category"],
                p.get("merchant_display"),
                p["classified_by"],
                intent.pattern_ref,
                p["entry_id"],
            ),
        ).fetchone()
        _insert_audit_log(
            cur,
            batch_id=batch_id,
            run_id=effective_run_id,
            entry_id=p["entry_id"],
            action=action,
            reason=intent.reason,
            pattern_ref=intent.pattern_ref,
            before_snapshot=before,
            after_snapshot=json_safe(after),
        )
        return {
            "intent_id": intent.intent_id,
            "action": action,
            "batch_id": batch_id,
            "affected_rows": 1,
            "entry_id": p["entry_id"],
        }

    if action == "bulk-reclassify":
        clauses: list[str] = []
        sql_params: list[Any] = []
        if p.get("entry_ids"):
            clauses.append("entry_id = ANY(%s::uuid[])")
            sql_params.append(p["entry_ids"])
        else:
            clauses.append("status IN ('pending', 'posted')")
        if p.get("match_text"):
            pat = f"%{p['match_text']}%"
            clauses.append(
                "(original_description ILIKE %s OR plaid_name ILIKE %s OR merchant_name ILIKE %s)"
            )
            sql_params.extend([pat, pat, pat])
        if p.get("account_id"):
            clauses.append("linked_account_id = %s")
            sql_params.append(p["account_id"])
        if p.get("current_category"):
            clauses.append("category = %s")
            sql_params.append(p["current_category"])
        if not p.get("overwrite_user", False):
            clauses.append("(classified_by IS NULL OR classified_by <> 'user')")

        where = " AND ".join(clauses)
        targets = cur.execute(
            f"""
            SELECT entry_id, status, superseded_by_entry_id, category,
                   merchant_display, classified_by, pattern_ref, classified_at
            FROM ledger_entries
            WHERE {where}
            ORDER BY date DESC, created_at DESC
            """,
            sql_params,
        ).fetchall()

        updated_entry_ids: list[str] = []
        for before in targets:
            after = cur.execute(
                """
                UPDATE ledger_entries
                SET category = %s,
                    merchant_display = COALESCE(%s, merchant_display),
                    classified_by = %s,
                    pattern_ref = %s,
                    classified_at = now(),
                    updated_at = now()
                WHERE entry_id = %s
                RETURNING entry_id, status, superseded_by_entry_id, category,
                          merchant_display, classified_by, pattern_ref, classified_at
                """,
                (
                    p["category"],
                    p.get("merchant_display"),
                    p["classified_by"],
                    intent.pattern_ref,
                    before["entry_id"],
                ),
            ).fetchone()
            _insert_audit_log(
                cur,
                batch_id=batch_id,
                run_id=effective_run_id,
                entry_id=str(before["entry_id"]),
                action=action,
                reason=intent.reason,
                pattern_ref=intent.pattern_ref,
                before_snapshot=json_safe(before),
                after_snapshot=json_safe(after),
            )
            updated_entry_ids.append(str(before["entry_id"]))
        return {
            "intent_id": intent.intent_id,
            "action": action,
            "batch_id": batch_id,
            "affected_rows": len(updated_entry_ids),
            "entry_ids": updated_entry_ids,
        }

    if action == "link-hold":
        hold_id = p["hold_entry_id"]
        posted_id = p["posted_entry_id"]
        before = _fetch_entry_classification_snapshot(cur, hold_id)
        if before is None:
            raise LookupError(f"hold entry not found: {hold_id}")
        posted = _fetch_entry_classification_snapshot(cur, posted_id)
        if posted is None:
            raise LookupError(f"posted entry not found: {posted_id}")

        after_hold = cur.execute(
            """
            UPDATE ledger_entries
            SET status = 'superseded',
                superseded_by_entry_id = %s,
                updated_at = now()
            WHERE entry_id = %s
            RETURNING entry_id, status, superseded_by_entry_id, category,
                      merchant_display, classified_by, pattern_ref, classified_at
            """,
            (posted_id, hold_id),
        ).fetchone()

        ann_moved = cur.execute(
            "UPDATE entry_annotations SET entry_id = %s WHERE entry_id = %s",
            (posted_id, hold_id),
        ).rowcount
        flags_moved = cur.execute(
            "UPDATE entry_flags SET entry_id = %s WHERE entry_id = %s",
            (posted_id, hold_id),
        ).rowcount
        inqs_moved = cur.execute(
            "UPDATE inquiries SET entry_id = %s WHERE entry_id = %s",
            (posted_id, hold_id),
        ).rowcount

        after_snap = json_safe(after_hold)
        after_snap["reparented"] = {
            "annotations": ann_moved,
            "flags": flags_moved,
            "inquiries": inqs_moved,
        }
        _insert_audit_log(
            cur,
            batch_id=batch_id,
            run_id=effective_run_id,
            entry_id=posted_id,
            action=action,
            reason=intent.reason,
            pattern_ref=intent.pattern_ref,
            before_snapshot=before,
            after_snapshot=after_snap,
        )
        return {
            "intent_id": intent.intent_id,
            "action": action,
            "batch_id": batch_id,
            "affected_rows": 1,
            "hold_entry_id": hold_id,
            "posted_entry_id": posted_id,
            "reparented": after_snap["reparented"],
        }

    if action == "pair-transfer":
        existing = cur.execute(
            """
            SELECT transfer_id, out_entry_id, in_entry_id, match_method,
                   status, paired_at, decided_by
            FROM internal_transfers
            WHERE out_entry_id = %s AND in_entry_id = %s
            """,
            (p["out_entry_id"], p["in_entry_id"]),
        ).fetchone()
        after = cur.execute(
            """
            INSERT INTO internal_transfers (
                out_entry_id, in_entry_id, match_method, status, decided_by
            )
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (out_entry_id, in_entry_id) DO UPDATE SET
                match_method = EXCLUDED.match_method,
                status = EXCLUDED.status,
                decided_by = EXCLUDED.decided_by,
                paired_at = now()
            RETURNING transfer_id, out_entry_id, in_entry_id, match_method,
                      status, paired_at, decided_by
            """,
            (
                p["out_entry_id"],
                p["in_entry_id"],
                p["match_method"],
                p["status"],
                p["decided_by"],
            ),
        ).fetchone()
        after_snap = json_safe(after)
        _insert_audit_log(
            cur,
            batch_id=batch_id,
            run_id=effective_run_id,
            entry_id=p["out_entry_id"],
            action=action,
            reason=intent.reason,
            pattern_ref=intent.pattern_ref,
            before_snapshot=json_safe(existing) if existing is not None else None,
            after_snapshot=after_snap,
        )
        return {
            "intent_id": intent.intent_id,
            "action": action,
            "batch_id": batch_id,
            "affected_rows": 1,
            "transfer_id": after_snap["transfer_id"],
        }

    if action == "unpair-transfer":
        before = cur.execute(
            """
            SELECT transfer_id, out_entry_id, in_entry_id, match_method,
                   status, paired_at, decided_by
            FROM internal_transfers
            WHERE transfer_id = %s
            """,
            (p["transfer_id"],),
        ).fetchone()
        if before is None:
            raise LookupError(f"internal transfer not found: {p['transfer_id']}")
        after = cur.execute(
            """
            UPDATE internal_transfers
            SET status = 'rejected',
                decided_by = %s
            WHERE transfer_id = %s
            RETURNING transfer_id, out_entry_id, in_entry_id, match_method,
                      status, paired_at, decided_by
            """,
            (p["decided_by"], p["transfer_id"]),
        ).fetchone()
        _insert_audit_log(
            cur,
            batch_id=batch_id,
            run_id=effective_run_id,
            entry_id=str(before["out_entry_id"]),
            action=action,
            reason=intent.reason,
            pattern_ref=intent.pattern_ref,
            before_snapshot=json_safe(before),
            after_snapshot=json_safe(after),
        )
        return {
            "intent_id": intent.intent_id,
            "action": action,
            "batch_id": batch_id,
            "affected_rows": 1,
            "transfer_id": p["transfer_id"],
        }

    if action == "open-inquiry":
        after = cur.execute(
            """
            INSERT INTO inquiries (entry_id, transfer_id, kind, reason, status)
            VALUES (%s, %s, %s, %s, 'open')
            RETURNING inquiry_id, entry_id, transfer_id, kind, reason, status, created_at
            """,
            (p.get("entry_id"), p.get("transfer_id"), p["kind"], intent.reason),
        ).fetchone()
        after_snap = json_safe(after)
        _insert_audit_log(
            cur,
            batch_id=batch_id,
            run_id=effective_run_id,
            entry_id=p.get("entry_id"),
            action=action,
            reason=intent.reason,
            pattern_ref=intent.pattern_ref,
            before_snapshot=None,
            after_snapshot=after_snap,
        )
        return {
            "intent_id": intent.intent_id,
            "action": action,
            "batch_id": batch_id,
            "affected_rows": 1,
            "inquiry_id": after_snap["inquiry_id"],
        }

    if action == "resolve-inquiry":
        before = cur.execute(
            """
            SELECT inquiry_id, entry_id, transfer_id, kind, reason, status, resolved_at
            FROM inquiries
            WHERE inquiry_id = %s
            """,
            (p["inquiry_id"],),
        ).fetchone()
        if before is None:
            raise LookupError(f"inquiry not found: {p['inquiry_id']}")
        after = cur.execute(
            """
            UPDATE inquiries
            SET status = %s,
                resolved_at = now()
            WHERE inquiry_id = %s
            RETURNING inquiry_id, entry_id, transfer_id, kind, reason, status, resolved_at
            """,
            (p["status"], p["inquiry_id"]),
        ).fetchone()
        _insert_audit_log(
            cur,
            batch_id=batch_id,
            run_id=effective_run_id,
            entry_id=str(before["entry_id"]) if before["entry_id"] is not None else None,
            action=action,
            reason=intent.reason,
            pattern_ref=intent.pattern_ref,
            before_snapshot=json_safe(before),
            after_snapshot=json_safe(after),
        )
        return {
            "intent_id": intent.intent_id,
            "action": action,
            "batch_id": batch_id,
            "affected_rows": 1,
            "inquiry_id": p["inquiry_id"],
        }

    if action == "rollback-pattern":
        from finance_bot.patterns.rollback import apply_rollback_on_cursor

        res = apply_rollback_on_cursor(
            cur,
            pattern_ref=p.get("pattern_ref") or intent.pattern_ref,
            target_batch_id=p.get("batch_id"),
            rollback_batch_id=batch_id,
            run_id=effective_run_id,
            reason=intent.reason,
        )
        return {
            "intent_id": intent.intent_id,
            "action": action,
            "batch_id": batch_id,
            **res,
        }

    raise KeyError(action)


def apply_write_intents(
    conn: psycopg.Connection[Any],
    intents: Sequence[WriteIntent],
    *,
    run_id: str | None = None,
) -> list[dict[str, Any]]:
    """Execute staged DB write-intents inside the caller's Postgres transaction.

    Designed for #16's commit gate to invoke inside its Postgres advisory-lock
    transaction; does NOT call conn.commit() itself.
    """
    if not intents:
        return []

    results: list[dict[str, Any]] = []
    with conn.cursor(row_factory=dict_row) as cur:
        for intent in intents:
            batch_id = str(uuid4())
            effective_run_id = intent.run_id or run_id
            res = _apply_one_intent(
                cur,
                intent,
                batch_id=batch_id,
                effective_run_id=effective_run_id,
            )
            results.append(res)
    return results
