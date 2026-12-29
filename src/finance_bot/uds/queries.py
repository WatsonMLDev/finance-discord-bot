"""Host-side Postgres read helpers for ledger_query and sql_read endpoints."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import psycopg
from psycopg.rows import dict_row

SQL_READ_DEFAULT_LIMIT = 200
SQL_READ_MAX_LIMIT = 1000
SQL_READ_STATEMENT_TIMEOUT_MS = 5000
QUERY_DEFAULT_LIMIT = 50
QUERY_MAX_LIMIT = 500


def json_safe(value: Any) -> Any:
    """Convert Postgres/Python values into JSON-serializable primitives."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    return str(value)


def normalize_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: json_safe(v) for k, v in row.items()} for row in rows]


def _clamp_limit(limit: int | None, *, default: int = QUERY_DEFAULT_LIMIT, maximum: int = QUERY_MAX_LIMIT) -> int:
    if limit is None:
        return default
    return max(1, min(int(limit), maximum))


def query_accounts(
    ro_dsn: str,
    *,
    item_id: str | None = None,
    account_type: str | None = None,
) -> dict[str, Any]:
    clauses: list[str] = []
    params: list[Any] = []
    if item_id:
        clauses.append("item_id = %s")
        params.append(item_id)
    if account_type:
        clauses.append("type = %s")
        params.append(account_type)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"""
        SELECT linked_account_id, item_id, name, official_name, mask, type, subtype,
               current_balance, available_balance, iso_currency_code, last_synced_at
        FROM linked_accounts
        {where}
        ORDER BY linked_account_id
    """
    with psycopg.connect(ro_dsn, row_factory=dict_row) as conn:
        rows = conn.execute(sql, params).fetchall()
    return {"accounts": normalize_rows(rows)}


def query_entries_list(
    ro_dsn: str,
    *,
    account_id: str | None = None,
    status: str | None = None,
    category: str | None = None,
    since: str | None = None,
    until: str | None = None,
    pattern_ref: str | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> dict[str, Any]:
    clauses: list[str] = []
    params: list[Any] = []
    if account_id:
        clauses.append("linked_account_id = %s")
        params.append(account_id)
    if status:
        clauses.append("status = %s")
        params.append(status)
    if category:
        clauses.append("category = %s")
        params.append(category)
    if since:
        clauses.append("date >= %s")
        params.append(since)
    if until:
        clauses.append("date <= %s")
        params.append(until)
    if pattern_ref:
        clauses.append("pattern_ref = %s")
        params.append(pattern_ref)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    lim = _clamp_limit(limit)
    off = max(0, int(offset))
    params.extend([lim, off])
    sql = f"""
        SELECT entry_id, plaid_transaction_id, linked_account_id, status,
               superseded_by_entry_id, removed_at, amount, iso_currency_code,
               date, authorized_date, authorized_datetime, datetime,
               original_description, plaid_name, merchant_name,
               personal_finance_category_primary, personal_finance_category_detailed,
               personal_finance_category_confidence, payment_channel, transaction_code,
               category, merchant_display, classified_by, pattern_ref, classified_at
        FROM ledger_entries
        {where}
        ORDER BY date DESC, created_at DESC
        LIMIT %s OFFSET %s
    """
    with psycopg.connect(ro_dsn, row_factory=dict_row) as conn:
        rows = conn.execute(sql, params).fetchall()
    return {"entries": normalize_rows(rows), "limit": lim, "offset": off}


def query_entry_get(ro_dsn: str, *, entry_id: str) -> dict[str, Any]:
    if not entry_id:
        raise ValueError("entry_id is required")
    with psycopg.connect(ro_dsn, row_factory=dict_row) as conn:
        entry = conn.execute(
            """
            SELECT entry_id, plaid_transaction_id, linked_account_id, status,
                   superseded_by_entry_id, removed_at, amount, iso_currency_code,
                   date, authorized_date, authorized_datetime, datetime,
                   original_description, plaid_name, merchant_name,
                   personal_finance_category_primary, personal_finance_category_detailed,
                   personal_finance_category_confidence, payment_channel, transaction_code,
                   counterparties, category, merchant_display, classified_by,
                   pattern_ref, classified_at, created_at, updated_at
            FROM ledger_entries
            WHERE entry_id = %s
            """,
            (entry_id,),
        ).fetchone()
        if entry is None:
            raise LookupError(f"ledger entry not found: {entry_id}")
        annotations = conn.execute(
            """
            SELECT annotation_id, entry_id, body, created_by, created_at
            FROM entry_annotations
            WHERE entry_id = %s
            ORDER BY created_at DESC
            """,
            (entry_id,),
        ).fetchall()
        flags = conn.execute(
            """
            SELECT flag_id, entry_id, flag_type, status, reason, resolution,
                   created_at, resolved_at
            FROM entry_flags
            WHERE entry_id = %s
            ORDER BY created_at DESC
            """,
            (entry_id,),
        ).fetchall()
        inquiries = conn.execute(
            """
            SELECT inquiry_id, entry_id, transfer_id, kind, reason, status,
                   discord_channel_id, discord_thread_id, discord_message_id,
                   created_at, resolved_at
            FROM inquiries
            WHERE entry_id = %s
            ORDER BY created_at DESC
            """,
            (entry_id,),
        ).fetchall()
        transfers = conn.execute(
            """
            SELECT transfer_id, out_entry_id, in_entry_id, match_method,
                   status, paired_at, decided_by
            FROM internal_transfers
            WHERE out_entry_id = %s OR in_entry_id = %s
            ORDER BY paired_at DESC
            """,
            (entry_id, entry_id),
        ).fetchall()

    return {
        "entry": json_safe(entry),
        "annotations": normalize_rows(annotations),
        "flags": normalize_rows(flags),
        "inquiries": normalize_rows(inquiries),
        "transfers": normalize_rows(transfers),
    }


def query_entries_search(
    ro_dsn: str,
    *,
    query: str,
    limit: int | None = None,
) -> dict[str, Any]:
    cleaned = query.strip()
    if not cleaned:
        raise ValueError("search query must not be empty")
    lim = _clamp_limit(limit)
    pattern = f"%{cleaned}%"
    with psycopg.connect(ro_dsn, row_factory=dict_row) as conn:
        rows = conn.execute(
            """
            SELECT entry_id, plaid_transaction_id, linked_account_id, status,
                   amount, iso_currency_code, date, original_description,
                   plaid_name, merchant_name, category, merchant_display,
                   classified_by, pattern_ref
            FROM ledger_entries
            WHERE original_description ILIKE %s
               OR plaid_name ILIKE %s
               OR merchant_name ILIKE %s
               OR merchant_display ILIKE %s
            ORDER BY date DESC, created_at DESC
            LIMIT %s
            """,
            (pattern, pattern, pattern, pattern, lim),
        ).fetchall()
    return {"entries": normalize_rows(rows), "query": cleaned, "limit": lim}


def query_unexplained(
    ro_dsn: str,
    *,
    status: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    lim = _clamp_limit(limit)
    params: list[Any] = []
    if status:
        status_clause = "e.status = %s"
        params.append(status)
    else:
        status_clause = "e.status IN ('pending', 'posted')"
    params.append(lim)
    with psycopg.connect(ro_dsn, row_factory=dict_row) as conn:
        rows = conn.execute(
            f"""
            SELECT e.entry_id, e.plaid_transaction_id, e.linked_account_id, e.status,
                   e.amount, e.iso_currency_code, e.date, e.original_description,
                   e.plaid_name, e.merchant_name, e.category, e.merchant_display,
                   e.classified_by, e.pattern_ref,
                   EXISTS (
                       SELECT 1 FROM inquiries i
                       WHERE i.entry_id = e.entry_id AND i.status = 'open'
                   ) AS has_open_inquiry
            FROM ledger_entries e
            WHERE {status_clause}
              AND (
                  e.category IS NULL
                  OR EXISTS (
                      SELECT 1 FROM inquiries i
                      WHERE i.entry_id = e.entry_id AND i.status = 'open'
                  )
              )
            ORDER BY e.date DESC, e.created_at DESC
            LIMIT %s
            """,
            params,
        ).fetchall()
    return {"entries": normalize_rows(rows), "limit": lim}


def query_transfers(
    ro_dsn: str,
    *,
    status: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    lim = _clamp_limit(limit)
    clauses: list[str] = []
    params: list[Any] = []
    if status:
        clauses.append("status = %s")
        params.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(lim)
    with psycopg.connect(ro_dsn, row_factory=dict_row) as conn:
        rows = conn.execute(
            f"""
            SELECT transfer_id, out_entry_id, in_entry_id, match_method,
                   status, paired_at, decided_by
            FROM internal_transfers
            {where}
            ORDER BY paired_at DESC
            LIMIT %s
            """,
            params,
        ).fetchall()
    return {"transfers": normalize_rows(rows), "limit": lim}


def query_flags(
    ro_dsn: str,
    *,
    status: str | None = None,
    flag_type: str | None = None,
    entry_id: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    lim = _clamp_limit(limit)
    clauses: list[str] = []
    params: list[Any] = []
    if status:
        clauses.append("status = %s")
        params.append(status)
    if flag_type:
        clauses.append("flag_type = %s")
        params.append(flag_type)
    if entry_id:
        clauses.append("entry_id = %s")
        params.append(entry_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(lim)
    with psycopg.connect(ro_dsn, row_factory=dict_row) as conn:
        rows = conn.execute(
            f"""
            SELECT flag_id, entry_id, flag_type, status, reason, resolution,
                   created_at, resolved_at
            FROM entry_flags
            {where}
            ORDER BY created_at DESC
            LIMIT %s
            """,
            params,
        ).fetchall()
    return {"flags": normalize_rows(rows), "limit": lim}


def query_inquiries(
    ro_dsn: str,
    *,
    status: str | None = None,
    kind: str | None = None,
    entry_id: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    lim = _clamp_limit(limit)
    clauses: list[str] = []
    params: list[Any] = []
    if status:
        clauses.append("status = %s")
        params.append(status)
    if kind:
        clauses.append("kind = %s")
        params.append(kind)
    if entry_id:
        clauses.append("entry_id = %s")
        params.append(entry_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(lim)
    with psycopg.connect(ro_dsn, row_factory=dict_row) as conn:
        rows = conn.execute(
            f"""
            SELECT inquiry_id, entry_id, transfer_id, kind, reason, status,
                   discord_channel_id, discord_thread_id, discord_message_id,
                   created_at, resolved_at
            FROM inquiries
            {where}
            ORDER BY created_at DESC
            LIMIT %s
            """,
            params,
        ).fetchall()
    return {"inquiries": normalize_rows(rows), "limit": lim}


def query_audit_log(
    ro_dsn: str,
    *,
    entry_id: str | None = None,
    pattern_ref: str | None = None,
    batch_id: str | None = None,
    run_id: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    lim = _clamp_limit(limit)
    clauses: list[str] = []
    params: list[Any] = []
    if entry_id:
        clauses.append("entry_id = %s")
        params.append(entry_id)
    if pattern_ref:
        clauses.append("pattern_ref = %s")
        params.append(pattern_ref)
    if batch_id:
        clauses.append("batch_id = %s")
        params.append(batch_id)
    if run_id:
        clauses.append("run_id = %s")
        params.append(run_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(lim)
    with psycopg.connect(ro_dsn, row_factory=dict_row) as conn:
        rows = conn.execute(
            f"""
            SELECT audit_id, batch_id, run_id, entry_id, action, reason,
                   pattern_ref, before_snapshot, after_snapshot, created_at
            FROM ledger_audit_log
            {where}
            ORDER BY created_at DESC
            LIMIT %s
            """,
            params,
        ).fetchall()
    return {"audit_log": normalize_rows(rows), "limit": lim}


def execute_sql_read(
    ro_dsn: str,
    query: str,
    *,
    limit: int = SQL_READ_DEFAULT_LIMIT,
) -> dict[str, Any]:
    """Execute a read-only SQL query under the dedicated RO role with guards."""
    cleaned = query.strip()
    if not cleaned:
        raise ValueError("SQL query must not be empty")

    clamped_limit = max(1, min(int(limit), SQL_READ_MAX_LIMIT))

    with psycopg.connect(ro_dsn, row_factory=dict_row) as conn:
        with conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute(
                f"SET LOCAL statement_timeout = '{SQL_READ_STATEMENT_TIMEOUT_MS}ms'"
            )
            cur = conn.execute(cleaned)
            if cur.description is None:
                return {
                    "columns": [],
                    "rows": [],
                    "row_count": 0,
                    "truncated": False,
                    "limit": clamped_limit,
                }
            columns = [col.name for col in cur.description]
            fetched = cur.fetchmany(clamped_limit + 1)
            truncated = len(fetched) > clamped_limit
            rows = normalize_rows(fetched[:clamped_limit])
            return {
                "columns": columns,
                "rows": rows,
                "row_count": len(rows),
                "truncated": truncated,
                "limit": clamped_limit,
            }
