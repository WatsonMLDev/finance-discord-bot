"""Host-side Plaid sync engine, Pending Hold reconciliation, and Internal Transfer pairing."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
import re
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from finance_bot.budget.inquiries import (
    INQUIRY_KIND_HOLD_AMBIGUOUS,
    INQUIRY_KIND_HOLD_DRIFT,
    INQUIRY_KIND_REMOVED_HOLD_WITH_CONTEXT,
    INQUIRY_KIND_TRANSFER_CANDIDATE,
)
from finance_bot.plaid.client import PlaidClient

HOLD_DATE_WINDOW_DAYS = 5
TRANSFER_WINDOW_DAYS = 3
TIP_DRIFT_RATIO = Decimal("0.25")
GAS_DRIFT_MAX = Decimal("150.00")
_MASK_SUFFIX_RE = re.compile(r"(?:X{2,}|\*{2,}|#)(\d{3,4})\b", re.IGNORECASE)
_GAS_KEYWORDS = (
    "SHELL",
    "EXXON",
    "MOBIL",
    "CHEVRON",
    "SUNOCO",
    "GETGO",
    "SHEETZ",
    "CITGO",
    "VALERO",
    "MARATHON",
    "SPEEDWAY",
    "WAWA",
    "BP ",
    "FUEL",
    "GAS",
)
_NON_ALNUM_RE = re.compile(r"[^A-Z0-9]+")


@dataclass(frozen=True)
class SyncItemResult:
    item_id: str
    accounts_synced: int
    batches_committed: int
    total_added: int
    total_modified: int
    total_removed: int
    final_cursor: str | None


def _to_decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    return Decimal(str(value))


def _upsert_accounts_and_item(
    conn: psycopg.Connection,
    *,
    item_id: str,
    institution_name: str | None,
    accounts_resp: dict[str, Any],
) -> tuple[int, str | None]:
    item_meta = accounts_resp.get("item") or {}
    institution_id = item_meta.get("institution_id")
    consent_expiration_time = item_meta.get("consent_expiration_time")

    conn.execute(
        """
        INSERT INTO plaid_items (
            item_id, institution_id, institution_name, consent_expiration_time, updated_at
        )
        VALUES (%s, %s, %s, %s, now())
        ON CONFLICT (item_id) DO UPDATE SET
            institution_id = COALESCE(EXCLUDED.institution_id, plaid_items.institution_id),
            institution_name = COALESCE(EXCLUDED.institution_name, plaid_items.institution_name),
            consent_expiration_time = COALESCE(
                EXCLUDED.consent_expiration_time,
                plaid_items.consent_expiration_time
            ),
            updated_at = now()
        """,
        (item_id, institution_id, institution_name, consent_expiration_time),
    )

    accounts = accounts_resp.get("accounts") or []
    for acc in accounts:
        balances = acc.get("balances") or {}
        conn.execute(
            """
            INSERT INTO linked_accounts (
                linked_account_id, item_id, name, official_name, mask,
                type, subtype, current_balance, available_balance,
                iso_currency_code, last_synced_at, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now(), now())
            ON CONFLICT (linked_account_id) DO UPDATE SET
                item_id = EXCLUDED.item_id,
                name = EXCLUDED.name,
                official_name = EXCLUDED.official_name,
                mask = EXCLUDED.mask,
                type = EXCLUDED.type,
                subtype = EXCLUDED.subtype,
                current_balance = EXCLUDED.current_balance,
                available_balance = EXCLUDED.available_balance,
                iso_currency_code = EXCLUDED.iso_currency_code,
                last_synced_at = now(),
                updated_at = now()
            """,
            (
                acc["account_id"],
                item_id,
                acc["name"],
                acc.get("official_name"),
                acc.get("mask"),
                acc["type"],
                acc.get("subtype"),
                _to_decimal(balances.get("current")),
                _to_decimal(balances.get("available")),
                balances.get("iso_currency_code") or "USD",
            ),
        )

    row = conn.execute(
        "SELECT cursor FROM plaid_items WHERE item_id = %s",
        (item_id,),
    ).fetchone()
    current_cursor = row[0] if row else None
    return len(accounts), current_cursor


def _upsert_ledger_entry(conn: psycopg.Connection, tx: dict[str, Any]) -> str:
    status = "pending" if tx.get("pending") else "posted"
    pfc = tx.get("personal_finance_category") or {}
    currency = tx.get("iso_currency_code") or tx.get("unofficial_currency_code") or "USD"
    counterparties = tx.get("counterparties")

    row = conn.execute(
        """
        INSERT INTO ledger_entries (
            plaid_transaction_id, linked_account_id, status,
            amount, iso_currency_code, date, authorized_date,
            authorized_datetime, datetime,
            original_description, plaid_name, merchant_name,
            personal_finance_category_primary, personal_finance_category_detailed,
            personal_finance_category_confidence, payment_channel,
            transaction_code, counterparties, raw_payload, updated_at
        )
        VALUES (
            %s, %s, %s,
            %s, %s, %s, %s,
            %s, %s,
            %s, %s, %s,
            %s, %s,
            %s, %s,
            %s, %s, %s, now()
        )
        ON CONFLICT (plaid_transaction_id) DO UPDATE SET
            linked_account_id = EXCLUDED.linked_account_id,
            status = CASE
                WHEN ledger_entries.status IN ('superseded', 'removed') THEN ledger_entries.status
                ELSE EXCLUDED.status
            END,
            amount = EXCLUDED.amount,
            iso_currency_code = EXCLUDED.iso_currency_code,
            date = EXCLUDED.date,
            authorized_date = EXCLUDED.authorized_date,
            authorized_datetime = EXCLUDED.authorized_datetime,
            datetime = EXCLUDED.datetime,
            original_description = COALESCE(EXCLUDED.original_description, ledger_entries.original_description),
            plaid_name = COALESCE(EXCLUDED.plaid_name, ledger_entries.plaid_name),
            merchant_name = COALESCE(EXCLUDED.merchant_name, ledger_entries.merchant_name),
            personal_finance_category_primary = EXCLUDED.personal_finance_category_primary,
            personal_finance_category_detailed = EXCLUDED.personal_finance_category_detailed,
            personal_finance_category_confidence = EXCLUDED.personal_finance_category_confidence,
            payment_channel = EXCLUDED.payment_channel,
            transaction_code = EXCLUDED.transaction_code,
            counterparties = EXCLUDED.counterparties,
            raw_payload = EXCLUDED.raw_payload,
            updated_at = now()
        RETURNING entry_id
        """,
        (
            tx["transaction_id"],
            tx["account_id"],
            status,
            _to_decimal(tx["amount"]),
            currency,
            tx["date"],
            tx.get("authorized_date"),
            tx.get("authorized_datetime"),
            tx.get("datetime"),
            tx.get("original_description"),
            tx.get("name"),
            tx.get("merchant_name"),
            pfc.get("primary"),
            pfc.get("detailed"),
            pfc.get("confidence_level"),
            tx.get("payment_channel"),
            tx.get("transaction_code"),
            Jsonb(counterparties) if counterparties is not None else None,
            Jsonb(tx),
        ),
    ).fetchone()
    return str(row[0])


def _supersede_hold(
    conn: psycopg.Connection,
    *,
    hold_entry_id: str,
    hold_plaid_tx_id: str,
    hold_amount: Decimal,
    posted_entry_id: str,
    posted_plaid_tx_id: str,
    posted_amount: Decimal,
    reason: str,
) -> None:
    conn.execute(
        """
        UPDATE ledger_entries
        SET status = 'superseded',
            superseded_by_entry_id = %s,
            updated_at = now()
        WHERE entry_id = %s
        """,
        (posted_entry_id, hold_entry_id),
    )

    ann_ids = [
        str(r[0])
        for r in conn.execute(
            """
            UPDATE entry_annotations
            SET entry_id = %s
            WHERE entry_id = %s
            RETURNING annotation_id
            """,
            (posted_entry_id, hold_entry_id),
        ).fetchall()
    ]
    flag_ids = [
        str(r[0])
        for r in conn.execute(
            """
            UPDATE entry_flags
            SET entry_id = %s
            WHERE entry_id = %s
            RETURNING flag_id
            """,
            (posted_entry_id, hold_entry_id),
        ).fetchall()
    ]
    inq_ids = [
        str(r[0])
        for r in conn.execute(
            """
            UPDATE inquiries
            SET entry_id = %s
            WHERE entry_id = %s
            RETURNING inquiry_id
            """,
            (posted_entry_id, hold_entry_id),
        ).fetchall()
    ]

    conn.execute(
        """
        INSERT INTO ledger_audit_log (
            entry_id, action, reason, before_snapshot, after_snapshot
        )
        VALUES (%s, 'link_hold', %s, %s, %s)
        """,
        (
            posted_entry_id,
            reason,
            Jsonb(
                {
                    "hold_entry_id": hold_entry_id,
                    "hold_plaid_transaction_id": hold_plaid_tx_id,
                    "hold_amount": str(hold_amount),
                    "hold_status": "pending",
                }
            ),
            Jsonb(
                {
                    "posted_entry_id": posted_entry_id,
                    "posted_plaid_transaction_id": posted_plaid_tx_id,
                    "posted_amount": str(posted_amount),
                    "hold_status": "superseded",
                    "reparented_annotations": ann_ids,
                    "reparented_flags": flag_ids,
                    "reparented_inquiries": inq_ids,
                }
            ),
        ),
    )


def _parse_iso_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    return date.fromisoformat(str(value)[:10])


def _normalize_text(value: str | None) -> str:
    if not value:
        return ""
    return _NON_ALNUM_RE.sub(" ", value.upper()).strip()


def _prefixes_match(
    *,
    hold_orig: str | None,
    hold_name: str | None,
    hold_merchant: str | None,
    posted_orig: str | None,
    posted_name: str | None,
    posted_merchant: str | None,
) -> bool:
    hm = _normalize_text(hold_merchant)
    pm = _normalize_text(posted_merchant)
    if hm and pm and (hm == pm or hm.startswith(pm) or pm.startswith(hm)):
        return True

    hold_texts = [t for t in (_normalize_text(hold_orig), _normalize_text(hold_name)) if t]
    posted_texts = [t for t in (_normalize_text(posted_orig), _normalize_text(posted_name)) if t]
    for ht in hold_texts:
        for pt in posted_texts:
            if ht == pt:
                return True
            shorter, longer = (ht, pt) if len(ht) <= len(pt) else (pt, ht)
            if len(shorter) >= 5 and longer.startswith(shorter):
                return True
            # Compare first 2 meaningful tokens when both have at least 2 tokens
            h_tokens = ht.split()
            p_tokens = pt.split()
            if len(h_tokens) >= 2 and len(p_tokens) >= 2 and h_tokens[:2] == p_tokens[:2]:
                return True
    return False


def _is_gas_hold(
    *,
    pfc_detailed: str | None,
    orig: str | None,
    name: str | None,
    merchant: str | None,
) -> bool:
    if pfc_detailed and ("GAS" in pfc_detailed.upper() or "FUEL" in pfc_detailed.upper()):
        return True
    combined = f" {_normalize_text(orig)} {_normalize_text(name)} {_normalize_text(merchant)} "
    return any(kw in combined for kw in _GAS_KEYWORDS)


def _is_within_drift_tolerance(
    hold_amount: Decimal,
    posted_amount: Decimal,
    *,
    is_gas: bool,
) -> bool:
    diff = abs(abs(posted_amount) - abs(hold_amount))
    if diff == Decimal("0"):
        return True
    if is_gas:
        return diff <= GAS_DRIFT_MAX
    hold_abs = abs(hold_amount)
    if hold_abs == Decimal("0"):
        return False
    return diff <= hold_abs * TIP_DRIFT_RATIO


def _open_inquiry_if_not_exists(
    conn: psycopg.Connection,
    *,
    entry_id: str,
    kind: str,
    reason: str,
) -> None:
    existing = conn.execute(
        """
        SELECT 1
        FROM inquiries
        WHERE entry_id = %s AND kind = %s AND status = 'open'
        """,
        (entry_id, kind),
    ).fetchone()
    if existing is None:
        conn.execute(
            """
            INSERT INTO inquiries (entry_id, kind, reason, status)
            VALUES (%s, %s, %s, 'open')
            """,
            (entry_id, kind, reason),
        )


def _reconcile_posted_hold(
    conn: psycopg.Connection,
    *,
    posted_entry_id: str,
    tx: dict[str, Any],
) -> bool:
    """Reconcile a newly posted transaction against a matching Pending Hold."""
    posted_amount = Decimal(str(tx["amount"]))
    pending_tx_id = tx.get("pending_transaction_id")

    # 1. Deterministic pending_transaction_id match
    if pending_tx_id:
        hold = conn.execute(
            """
            SELECT entry_id, plaid_transaction_id, amount
            FROM ledger_entries
            WHERE plaid_transaction_id = %s
              AND status = 'pending'
            """,
            (pending_tx_id,),
        ).fetchone()
        if hold is not None:
            _supersede_hold(
                conn,
                hold_entry_id=str(hold[0]),
                hold_plaid_tx_id=hold[1],
                hold_amount=hold[2],
                posted_entry_id=posted_entry_id,
                posted_plaid_tx_id=tx["transaction_id"],
                posted_amount=posted_amount,
                reason=f"Deterministic pending_transaction_id match ({pending_tx_id})",
            )
            return True

    # 2. Bounded fuzzy match when pending_transaction_id is null (or unmatched)
    posted_date = _parse_iso_date(tx["date"])
    posted_auth = _parse_iso_date(tx.get("authorized_date"))
    posted_ref = posted_auth or posted_date
    if posted_ref is None:
        return False

    pfc = tx.get("personal_finance_category") or {}
    posted_orig = tx.get("original_description")
    posted_name = tx.get("name")
    posted_merchant = tx.get("merchant_name")
    posted_pfc_detailed = pfc.get("detailed")

    # Fetch pending holds on the same account with same sign
    rows = conn.execute(
        """
        SELECT entry_id, plaid_transaction_id, amount, date, authorized_date,
               original_description, plaid_name, merchant_name,
               personal_finance_category_detailed
        FROM ledger_entries
        WHERE linked_account_id = %s
          AND status = 'pending'
          AND (
              (amount > 0 AND %s > 0)
              OR (amount < 0 AND %s < 0)
              OR (amount = 0 AND %s = 0)
          )
        """,
        (tx["account_id"], posted_amount, posted_amount, posted_amount),
    ).fetchall()

    candidates = []
    for row in rows:
        hold_date = row[3]
        hold_auth = row[4]
        hold_ref = hold_auth or hold_date
        if hold_ref is None:
            continue
        if hold_auth is not None and posted_auth is not None:
            day_gap = abs((posted_auth - hold_auth).days)
        else:
            day_gap = (posted_ref - hold_ref).days
        if not (0 <= day_gap <= HOLD_DATE_WINDOW_DAYS):
            continue
        if not _prefixes_match(
            hold_orig=row[5],
            hold_name=row[6],
            hold_merchant=row[7],
            posted_orig=posted_orig,
            posted_name=posted_name,
            posted_merchant=posted_merchant,
        ):
            continue
        candidates.append(row)

    if not candidates:
        return False

    if len(candidates) > 1:
        cand_ids = ", ".join(c[1] for c in candidates)
        _open_inquiry_if_not_exists(
            conn,
            entry_id=posted_entry_id,
            kind=INQUIRY_KIND_HOLD_AMBIGUOUS,
            reason=(
                f"Posted Transaction ({tx['transaction_id']}, {posted_amount}) matched "
                f"{len(candidates)} Pending Hold candidates ({cand_ids}); left separate for review."
            ),
        )
        return False

    hold = candidates[0]
    is_gas = _is_gas_hold(
        pfc_detailed=hold[8] or posted_pfc_detailed,
        orig=hold[5] or posted_orig,
        name=hold[6] or posted_name,
        merchant=hold[7] or posted_merchant,
    )
    if _is_within_drift_tolerance(hold[2], posted_amount, is_gas=is_gas):
        _supersede_hold(
            conn,
            hold_entry_id=str(hold[0]),
            hold_plaid_tx_id=hold[1],
            hold_amount=hold[2],
            posted_entry_id=posted_entry_id,
            posted_plaid_tx_id=tx["transaction_id"],
            posted_amount=posted_amount,
            reason=(
                f"Bounded fuzzy hold match ({hold[1]}, hold={hold[2]} -> posted={posted_amount})"
            ),
        )
        return True

    _open_inquiry_if_not_exists(
        conn,
        entry_id=posted_entry_id,
        kind=INQUIRY_KIND_HOLD_DRIFT,
        reason=(
            f"Posted Transaction ({tx['transaction_id']}, {posted_amount}) drifted outside "
            f"tolerance from Pending Hold ({hold[1]}, {hold[2]}); left separate for review."
        ),
    )
    return False


def _process_removed_transaction(conn: psycopg.Connection, removed_item: dict[str, Any]) -> None:
    plaid_tx_id = removed_item.get("transaction_id")
    if not plaid_tx_id:
        return

    row = conn.execute(
        """
        SELECT entry_id, status
        FROM ledger_entries
        WHERE plaid_transaction_id = %s
        """,
        (plaid_tx_id,),
    ).fetchone()
    if row is None:
        return

    entry_id = str(row[0])
    current_status = row[1]
    # Already superseded (settled in this or an earlier batch) or already removed
    if current_status in ("superseded", "removed"):
        return

    conn.execute(
        """
        UPDATE ledger_entries
        SET status = 'removed',
            removed_at = now(),
            updated_at = now()
        WHERE entry_id = %s
        """,
        (entry_id,),
    )

    has_annotation = (
        conn.execute(
            "SELECT 1 FROM entry_annotations WHERE entry_id = %s LIMIT 1",
            (entry_id,),
        ).fetchone()
        is not None
    )
    has_flag = (
        conn.execute(
            "SELECT 1 FROM entry_flags WHERE entry_id = %s LIMIT 1",
            (entry_id,),
        ).fetchone()
        is not None
    )
    has_open_inquiry = (
        conn.execute(
            "SELECT 1 FROM inquiries WHERE entry_id = %s AND status = 'open' LIMIT 1",
            (entry_id,),
        ).fetchone()
        is not None
    )

    # Bare removed hold -> silent. Carrying Annotation/Flag without an open Inquiry -> open one.
    # Already carrying an open Inquiry -> keep it open.
    if (has_annotation or has_flag) and not has_open_inquiry:
        _open_inquiry_if_not_exists(
            conn,
            entry_id=entry_id,
            kind=INQUIRY_KIND_REMOVED_HOLD_WITH_CONTEXT,
            reason=(
                f"Pending Hold ({plaid_tx_id}) disappeared via Plaid removed without settling "
                "while carrying an existing Annotation or Flag."
            ),
        )


def _extract_mask_suffixes(*texts: str | None) -> set[str]:
    suffixes: set[str] = set()
    for text in texts:
        if not text:
            continue
        for match in _MASK_SUFFIX_RE.finditer(text):
            suffixes.add(match.group(1))
    return suffixes


def _pair_internal_transfers(
    conn: psycopg.Connection,
    candidate_entry_ids: list[str],
) -> None:
    """Auto-pair strong-signal Internal Transfers and open Inquiries for weaker candidates."""
    for entry_id in candidate_entry_ids:
        entry = conn.execute(
            """
            SELECT e.entry_id, e.plaid_transaction_id, e.linked_account_id,
                   e.amount, e.iso_currency_code, e.date, e.authorized_datetime,
                   e.original_description, e.plaid_name, a.mask
            FROM ledger_entries e
            JOIN linked_accounts a ON a.linked_account_id = e.linked_account_id
            WHERE e.entry_id = %s
              AND e.status = 'posted'
              AND e.amount <> 0
              AND NOT EXISTS (
                  SELECT 1 FROM internal_transfers t
                  WHERE (t.out_entry_id = e.entry_id OR t.in_entry_id = e.entry_id)
                    AND t.status IN ('auto_matched', 'confirmed')
              )
            """,
            (entry_id,),
        ).fetchone()
        if entry is None:
            continue

        (
            e_id,
            e_plaid_id,
            e_acc_id,
            e_amount,
            e_currency,
            e_date,
            e_auth_dt,
            e_orig,
            e_name,
            e_mask,
        ) = entry
        e_id_str = str(e_id)

        opposites = conn.execute(
            """
            SELECT o.entry_id, o.plaid_transaction_id, o.linked_account_id,
                   o.amount, o.iso_currency_code, o.date, o.authorized_datetime,
                   o.original_description, o.plaid_name, a.mask
            FROM ledger_entries o
            JOIN linked_accounts a ON a.linked_account_id = o.linked_account_id
            WHERE o.status = 'posted'
              AND o.linked_account_id <> %s
              AND o.iso_currency_code = %s
              AND o.amount = %s
              AND ABS(o.date - %s) <= %s
              AND NOT EXISTS (
                  SELECT 1 FROM internal_transfers t
                  WHERE (t.out_entry_id = o.entry_id OR t.in_entry_id = o.entry_id)
                    AND t.status IN ('auto_matched', 'confirmed')
              )
              AND NOT EXISTS (
                  SELECT 1 FROM internal_transfers t
                  WHERE (t.out_entry_id = %s AND t.in_entry_id = o.entry_id)
                     OR (t.out_entry_id = o.entry_id AND t.in_entry_id = %s)
              )
            """,
            (
                e_acc_id,
                e_currency,
                -e_amount,
                e_date,
                TRANSFER_WINDOW_DAYS,
                e_id_str,
                e_id_str,
            ),
        ).fetchall()

        if not opposites:
            continue

        e_suffixes = _extract_mask_suffixes(e_orig, e_name)
        strong: list[tuple[int, int, str, str, str, str]] = []
        weak: list[tuple[str, str, str, str]] = []

        for opp in opposites:
            (
                o_id,
                o_plaid_id,
                _o_acc_id,
                _o_amount,
                _o_currency,
                o_date,
                o_auth_dt,
                o_orig,
                o_name,
                o_mask,
            ) = opp
            o_id_str = str(o_id)

            if e_amount > 0:
                out_id, in_id = e_id_str, o_id_str
                out_plaid_id, in_plaid_id = e_plaid_id, o_plaid_id
            else:
                out_id, in_id = o_id_str, e_id_str
                out_plaid_id, in_plaid_id = o_plaid_id, e_plaid_id

            o_suffixes = _extract_mask_suffixes(o_orig, o_name)
            mask_match = bool(
                (o_mask and o_mask in e_suffixes) or (e_mask and e_mask in o_suffixes)
            )
            auth_match = (
                e_auth_dt is not None
                and o_auth_dt is not None
                and e_auth_dt == o_auth_dt
            )
            day_gap = abs((e_date - o_date).days)

            if mask_match and auth_match:
                strong.append((3, -day_gap, "mask_and_auth", out_id, in_id, f"{out_plaid_id}<->{in_plaid_id}"))
            elif mask_match:
                strong.append((2, -day_gap, "mask_only", out_id, in_id, f"{out_plaid_id}<->{in_plaid_id}"))
            elif auth_match:
                strong.append((1, -day_gap, "auth_datetime", out_id, in_id, f"{out_plaid_id}<->{in_plaid_id}"))
            else:
                weak.append((out_id, in_id, out_plaid_id, in_plaid_id))

        if strong:
            strong.sort(key=lambda item: (item[0], item[1]), reverse=True)
            best_score = (strong[0][0], strong[0][1])
            top_matches = [s for s in strong if (s[0], s[1]) == best_score]
            if len(top_matches) == 1:
                _, _, match_method, out_id, in_id, pair_label = top_matches[0]
                transfer_id = str(
                    conn.execute(
                        """
                        INSERT INTO internal_transfers (
                            out_entry_id, in_entry_id, match_method, status, decided_by
                        )
                        VALUES (%s, %s, %s, 'auto_matched', 'plaid_sync')
                        RETURNING transfer_id
                        """,
                        (out_id, in_id, match_method),
                    ).fetchone()[0]
                )
                conn.execute(
                    """
                    INSERT INTO ledger_audit_log (
                        entry_id, action, reason, after_snapshot
                    )
                    VALUES (%s, 'pair_transfer', %s, %s)
                    """,
                    (
                        out_id,
                        f"Auto-matched Internal Transfer via {match_method} ({pair_label})",
                        Jsonb(
                            {
                                "transfer_id": transfer_id,
                                "out_entry_id": out_id,
                                "in_entry_id": in_id,
                                "match_method": match_method,
                                "status": "auto_matched",
                            }
                        ),
                    ),
                )
                continue

            # Ambiguous equally-strong candidates -> open Inquiry instead of guessing
            out_id = top_matches[0][3]
            _open_inquiry_if_not_exists(
                conn,
                entry_id=out_id,
                kind=INQUIRY_KIND_TRANSFER_CANDIDATE,
                reason=(
                    f"Multiple equally-strong Internal Transfer candidates matched for "
                    f"entry {out_id}; left unpaired for confirmation."
                ),
            )
            continue

        # Weaker candidates (window-only): do NOT auto-exclude spending; open an Inquiry
        for out_id, in_id, out_plaid_id, in_plaid_id in weak:
            _open_inquiry_if_not_exists(
                conn,
                entry_id=out_id,
                kind=INQUIRY_KIND_TRANSFER_CANDIDATE,
                reason=(
                    f"Candidate Internal Transfer ({out_plaid_id} -> {in_plaid_id}, "
                    f"entries {out_id} / {in_id}) within {TRANSFER_WINDOW_DAYS} days without "
                    "matching account mask or exact authorized_datetime; confirm before excluding."
                ),
            )


def sync_plaid_item(
    dsn: str,
    client: PlaidClient,
    *,
    item_id: str,
    access_token: str,
    count: int = 500,
    institution_name: str | None = None,
) -> SyncItemResult:
    """Sync Linked Accounts and paginate /transactions/sync atomically per batch."""
    accounts_resp = client.accounts_get(access_token)

    batches_committed = 0
    total_added = 0
    total_modified = 0
    total_removed = 0

    with psycopg.connect(dsn) as conn:
        with conn.transaction():
            accounts_synced, cursor = _upsert_accounts_and_item(
                conn,
                item_id=item_id,
                institution_name=institution_name,
                accounts_resp=accounts_resp,
            )

        while True:
            started_at = datetime.now(timezone.utc)
            try:
                page = client.transactions_sync(
                    access_token,
                    cursor=cursor,
                    count=count,
                    include_original_description=True,
                )
            except Exception as exc:
                with conn.transaction():
                    conn.execute(
                        """
                        INSERT INTO sync_runs (
                            item_id, status, added_count, modified_count, removed_count,
                            error_detail, started_at, finished_at
                        )
                        VALUES (%s, 'failed', 0, 0, 0, %s, %s, now())
                        """,
                        (item_id, str(exc), started_at),
                    )
                raise

            added = page.get("added") or []
            modified = page.get("modified") or []
            removed = page.get("removed") or []
            next_cursor = page.get("next_cursor")
            has_more = bool(page.get("has_more"))

            try:
                with conn.transaction():
                    posted_in_batch: list[tuple[str, dict[str, Any]]] = []
                    for tx in added:
                        entry_id = _upsert_ledger_entry(conn, tx)
                        if not tx.get("pending"):
                            posted_in_batch.append((entry_id, tx))
                    for tx in modified:
                        entry_id = _upsert_ledger_entry(conn, tx)
                        if not tx.get("pending"):
                            posted_in_batch.append((entry_id, tx))

                    for posted_entry_id, tx in posted_in_batch:
                        _reconcile_posted_hold(
                            conn,
                            posted_entry_id=posted_entry_id,
                            tx=tx,
                        )

                    for rem in removed:
                        _process_removed_transaction(conn, rem)

                    if posted_in_batch:
                        _pair_internal_transfers(
                            conn,
                            [entry_id for entry_id, _ in posted_in_batch],
                        )

                    conn.execute(
                        """
                        UPDATE plaid_items
                        SET cursor = %s,
                            last_successful_update = now(),
                            updated_at = now()
                        WHERE item_id = %s
                        """,
                        (next_cursor, item_id),
                    )
                    conn.execute(
                        """
                        INSERT INTO sync_runs (
                            item_id, status, added_count, modified_count, removed_count,
                            started_at, finished_at
                        )
                        VALUES (%s, 'succeeded', %s, %s, %s, %s, now())
                        """,
                        (item_id, len(added), len(modified), len(removed), started_at),
                    )
            except Exception as exc:
                with conn.transaction():
                    conn.execute(
                        """
                        INSERT INTO sync_runs (
                            item_id, status, added_count, modified_count, removed_count,
                            error_detail, started_at, finished_at
                        )
                        VALUES (%s, 'failed', 0, 0, 0, %s, %s, now())
                        """,
                        (item_id, str(exc), started_at),
                    )
                raise

            cursor = next_cursor
            batches_committed += 1
            total_added += len(added)
            total_modified += len(modified)
            total_removed += len(removed)

            if not has_more:
                break

    return SyncItemResult(
        item_id=item_id,
        accounts_synced=accounts_synced,
        batches_committed=batches_committed,
        total_added=total_added,
        total_modified=total_modified,
        total_removed=total_removed,
        final_cursor=cursor,
    )
