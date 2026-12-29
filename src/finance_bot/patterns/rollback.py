"""Dry-run preview and transactional rollback-pattern via ledger_audit_log (ADR 0005)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from finance_bot.patterns.models import load_pattern_file, render_pattern_markdown
from finance_bot.uds.intents import validate_and_build_intent
from finance_bot.uds.queries import json_safe
from finance_bot.vault.commit_gate import CommitOutcome, VaultCommitGate
from finance_bot.workspace.assembler import WorkspaceAssembler


def find_pattern_file(vault_root: Path | str | None, pattern_ref: str | None) -> Path | None:
    """Locate the Vault/patterns/<slug>.md file matching pattern_ref (by id or filename stem)."""
    if vault_root is None or not pattern_ref:
        return None
    patterns_dir = Path(vault_root) / "patterns"
    if not patterns_dir.is_dir():
        return None
    direct = patterns_dir / f"{pattern_ref}.md"
    if direct.is_file():
        try:
            pat = load_pattern_file(direct, vault_root=vault_root)
            if pat.id == pattern_ref:
                return direct
        except ValueError:
            pass
    for path in sorted(patterns_dir.glob("*.md")):
        try:
            pat = load_pattern_file(path, vault_root=vault_root)
        except ValueError:
            continue
        if pat.id == pattern_ref:
            return path
    return None


def _resolve_restore_target(
    cur: psycopg.Cursor[dict[str, Any]],
    *,
    entry: dict[str, Any],
    pattern_ref: str | None,
    batch_id: str | None,
) -> dict[str, Any]:
    """Compute the restore values for one ledger_entry from ledger_audit_log or Plaid fallback."""
    eid = str(entry["entry_id"])
    clauses = ["entry_id = %s", "before_snapshot IS NOT NULL"]
    params: list[Any] = [eid]
    if batch_id:
        clauses.append("batch_id = %s")
        params.append(batch_id)
    elif pattern_ref:
        clauses.append("pattern_ref = %s")
        clauses.append("action IN ('pattern_apply', 'classify', 'bulk-reclassify')")
        params.append(pattern_ref)

    where = " AND ".join(clauses)
    audit_row = cur.execute(
        f"""
        SELECT before_snapshot
        FROM ledger_audit_log
        WHERE {where}
        ORDER BY created_at DESC
        LIMIT 1
        """,
        params,
    ).fetchone()

    if audit_row is not None and isinstance(audit_row["before_snapshot"], dict):
        snap = audit_row["before_snapshot"]
        snap_cat = snap.get("category")
        snap_cls = snap.get("classified_by")
        if snap_cat is not None or snap_cls is not None:
            return {
                "category": snap_cat,
                "merchant_display": snap.get("merchant_display"),
                "classified_by": snap_cls,
                "pattern_ref": snap.get("pattern_ref"),
                "restore_source": "audit_before_snapshot",
            }

    # Fallback to Plaid's immutable personal_finance_category_* columns
    plaid_cat = (
        entry.get("personal_finance_category_detailed")
        or entry.get("personal_finance_category_primary")
    )
    plaid_merchant = entry.get("merchant_name") or entry.get("plaid_name")
    if plaid_cat:
        return {
            "category": plaid_cat,
            "merchant_display": plaid_merchant,
            "classified_by": "plaid",
            "pattern_ref": None,
            "restore_source": "plaid_immutable_fallback",
        }
    return {
        "category": None,
        "merchant_display": plaid_merchant,
        "classified_by": None,
        "pattern_ref": None,
        "restore_source": "unclassified_fallback",
    }


def _collect_rollback_candidates(
    cur: psycopg.Cursor[dict[str, Any]],
    *,
    pattern_ref: str | None,
    batch_id: str | None,
) -> tuple[str | None, list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (resolved_pattern_ref, to_revert, preserved_user_overrides)."""
    if not pattern_ref and not batch_id:
        raise ValueError("rollback-pattern requires at least one of pattern_ref or batch_id")

    resolved_ref = pattern_ref
    if batch_id:
        audit_refs = cur.execute(
            """
            SELECT DISTINCT entry_id::text AS entry_id, pattern_ref
            FROM ledger_audit_log
            WHERE batch_id = %s AND entry_id IS NOT NULL
            """,
            (batch_id,),
        ).fetchall()
        batch_entry_ids = [r["entry_id"] for r in audit_refs]
        if not resolved_ref:
            non_null_refs = [r["pattern_ref"] for r in audit_refs if r["pattern_ref"]]
            if non_null_refs:
                resolved_ref = str(non_null_refs[0])
        if not batch_entry_ids:
            return resolved_ref, [], []
        entries = cur.execute(
            """
            SELECT entry_id::text AS entry_id,
                   plaid_transaction_id,
                   linked_account_id,
                   status,
                   superseded_by_entry_id,
                   amount,
                   date,
                   original_description,
                   plaid_name,
                   merchant_name,
                   personal_finance_category_primary,
                   personal_finance_category_detailed,
                   category,
                   merchant_display,
                   classified_by,
                   pattern_ref,
                   classified_at
            FROM ledger_entries
            WHERE entry_id = ANY(%s::uuid[])
            ORDER BY date DESC, created_at DESC
            """,
            (batch_entry_ids,),
        ).fetchall()
    else:
        assert resolved_ref is not None
        entries = cur.execute(
            """
            SELECT e.entry_id::text AS entry_id,
                   e.plaid_transaction_id,
                   e.linked_account_id,
                   e.status,
                   e.superseded_by_entry_id,
                   e.amount,
                   e.date,
                   e.original_description,
                   e.plaid_name,
                   e.merchant_name,
                   e.personal_finance_category_primary,
                   e.personal_finance_category_detailed,
                   e.category,
                   e.merchant_display,
                   e.classified_by,
                   e.pattern_ref,
                   e.classified_at
            FROM ledger_entries e
            WHERE e.pattern_ref = %s
               OR EXISTS (
                   SELECT 1 FROM ledger_audit_log a
                   WHERE a.entry_id = e.entry_id
                     AND a.pattern_ref = %s
                     AND a.action IN ('pattern_apply', 'classify', 'bulk-reclassify')
               )
            ORDER BY e.date DESC, e.created_at DESC
            """,
            (resolved_ref, resolved_ref),
        ).fetchall()

    to_revert: list[dict[str, Any]] = []
    preserved_user: list[dict[str, Any]] = []
    for entry in entries:
        cls_by = entry["classified_by"]
        if cls_by == "user":
            preserved_user.append(entry)
        elif cls_by == "pattern" and (
            resolved_ref is None or entry["pattern_ref"] == resolved_ref
        ):
            to_revert.append(entry)

    return resolved_ref, to_revert, preserved_user


def preview_rollback_pattern(
    dsn_or_conn: str | psycopg.Connection[Any],
    *,
    pattern_ref: str | None = None,
    batch_id: str | None = None,
    vault_root: Path | str | None = None,
    sample_limit: int = 10,
) -> dict[str, Any]:
    """Read-only dry-run preview for rollback-pattern (never mutates DB or Vault)."""
    def _run(conn: psycopg.Connection[Any]) -> dict[str, Any]:
        with conn.cursor(row_factory=dict_row) as cur:
            resolved_ref, to_revert, preserved_user = _collect_rollback_candidates(
                cur,
                pattern_ref=pattern_ref,
                batch_id=batch_id,
            )
            sample_reverts: list[dict[str, Any]] = []
            for entry in to_revert[: max(0, sample_limit)]:
                target = _resolve_restore_target(
                    cur,
                    entry=entry,
                    pattern_ref=resolved_ref,
                    batch_id=batch_id,
                )
                sample_reverts.append(
                    json_safe(
                        {
                            "entry_id": entry["entry_id"],
                            "date": entry["date"],
                            "amount": entry["amount"],
                            "original_description": entry["original_description"],
                            "current_category": entry["category"],
                            "restore_category": target["category"],
                            "restore_classified_by": target["classified_by"],
                            "restore_source": target["restore_source"],
                        }
                    )
                )

            sample_preserved = [
                json_safe(
                    {
                        "entry_id": entry["entry_id"],
                        "date": entry["date"],
                        "amount": entry["amount"],
                        "original_description": entry["original_description"],
                        "category": entry["category"],
                        "classified_by": entry["classified_by"],
                    }
                )
                for entry in preserved_user[: max(0, sample_limit)]
            ]

        pattern_path = find_pattern_file(vault_root, resolved_ref)
        pattern_rel = (
            pattern_path.relative_to(Path(vault_root)).as_posix()
            if pattern_path is not None and vault_root is not None
            else None
        )
        return {
            "dry_run": True,
            "pattern_ref": resolved_ref,
            "batch_id": batch_id,
            "pattern_file": pattern_rel,
            "will_disable_pattern": pattern_rel is not None,
            "revert_count": len(to_revert),
            "preserved_user_override_count": len(preserved_user),
            "sample_reverts": sample_reverts,
            "preserved_user_overrides": sample_preserved,
        }

    if isinstance(dsn_or_conn, str):
        with psycopg.connect(dsn_or_conn) as conn:
            return _run(conn)
    return _run(dsn_or_conn)


def apply_rollback_on_cursor(
    cur: psycopg.Cursor[dict[str, Any]],
    *,
    pattern_ref: str | None,
    target_batch_id: str | None,
    rollback_batch_id: str,
    run_id: str | None,
    reason: str,
) -> dict[str, Any]:
    """Execute rollback-pattern DB updates inside the caller's active Postgres transaction."""
    resolved_ref, to_revert, preserved_user = _collect_rollback_candidates(
        cur,
        pattern_ref=pattern_ref,
        batch_id=target_batch_id,
    )

    reverted_ids: list[str] = []
    for entry in to_revert:
        eid = str(entry["entry_id"])
        before_snap = json_safe(
            {
                "entry_id": eid,
                "status": entry["status"],
                "superseded_by_entry_id": entry["superseded_by_entry_id"],
                "category": entry["category"],
                "merchant_display": entry["merchant_display"],
                "classified_by": entry["classified_by"],
                "pattern_ref": entry["pattern_ref"],
                "classified_at": entry["classified_at"],
            }
        )
        target = _resolve_restore_target(
            cur,
            entry=entry,
            pattern_ref=resolved_ref,
            batch_id=target_batch_id,
        )
        after_row = cur.execute(
            """
            UPDATE ledger_entries
            SET category = %s,
                merchant_display = %s,
                classified_by = %s,
                pattern_ref = %s,
                classified_at = CASE WHEN %s::text IS NULL THEN NULL ELSE now() END,
                updated_at = now()
            WHERE entry_id = %s
            RETURNING entry_id, status, superseded_by_entry_id, category,
                      merchant_display, classified_by, pattern_ref, classified_at
            """,
            (
                target["category"],
                target["merchant_display"],
                target["classified_by"],
                target["pattern_ref"],
                target["classified_by"],
                eid,
            ),
        ).fetchone()
        after_snap = json_safe(after_row)
        after_snap["restore_source"] = target["restore_source"]

        cur.execute(
            """
            INSERT INTO ledger_audit_log (
                batch_id, run_id, entry_id, action, reason, pattern_ref,
                before_snapshot, after_snapshot
            )
            VALUES (%s, %s, %s, 'rollback-pattern', %s, %s, %s, %s)
            """,
            (
                rollback_batch_id,
                run_id,
                eid,
                reason,
                resolved_ref,
                Jsonb(before_snap),
                Jsonb(after_snap),
            ),
        )
        reverted_ids.append(eid)

    return {
        "pattern_ref": resolved_ref,
        "target_batch_id": target_batch_id,
        "affected_rows": len(reverted_ids),
        "reverted_entry_ids": reverted_ids,
        "preserved_user_override_count": len(preserved_user),
    }


def execute_rollback_pattern(
    *,
    assembler: WorkspaceAssembler,
    commit_gate: VaultCommitGate,
    pattern_ref: str | None = None,
    batch_id: str | None = None,
    reason: str,
    run_id: str,
    stage: str = "chat",
) -> CommitOutcome:
    """Disable pattern file in Vault and revert pattern-classified rows in ONE advisory-lock transaction."""
    if not pattern_ref and not batch_id:
        raise ValueError("execute_rollback_pattern requires pattern_ref or batch_id")

    staged = assembler.stage(run_id=run_id, stage=stage, copy_method_readonly=False)
    try:
        resolved_ref = pattern_ref
        if not resolved_ref and batch_id:
            with psycopg.connect(commit_gate.admin_dsn, row_factory=dict_row) as conn:
                row = conn.execute(
                    """
                    SELECT pattern_ref FROM ledger_audit_log
                    WHERE batch_id = %s AND pattern_ref IS NOT NULL
                    LIMIT 1
                    """,
                    (batch_id,),
                ).fetchone()
                if row is not None:
                    resolved_ref = str(row["pattern_ref"])

        pat_path = find_pattern_file(staged.staged_dir, resolved_ref)
        if pat_path is not None:
            pat = load_pattern_file(pat_path, vault_root=staged.staged_dir)
            disabled_pat = replace(pat, status="disabled")
            pat_path.write_text(render_pattern_markdown(disabled_pat), encoding="utf-8")

        intent = validate_and_build_intent(
            "rollback-pattern",
            {
                "pattern_ref": resolved_ref,
                "batch_id": batch_id,
                "reason": reason,
                "run_id": run_id,
            },
            default_run_id=run_id,
        )
        return commit_gate.commit(staged, write_intents=[intent])
    finally:
        staged.cleanup()
