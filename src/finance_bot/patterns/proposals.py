"""Human-confirmed Recognition Pattern proposal preview and commit workflow (ADR 0005)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg.rows import dict_row

from finance_bot.patterns.models import RecognitionPattern, render_pattern_markdown
from finance_bot.uds.intents import WriteIntent, validate_and_build_intent
from finance_bot.uds.queries import json_safe
from finance_bot.vault.commit_gate import CommitOutcome, VaultCommitGate
from finance_bot.workspace.assembler import WorkspaceAssembler

RECURRING_KEYWORDS: tuple[str, ...] = (
    "subscription",
    "subscriptions",
    "utility",
    "utilities",
    "loan",
    "mortgage",
    "rent",
    "insurance",
    "internet",
    "phone",
    "recurring",
    "membership",
)


@dataclass(frozen=True)
class PatternProposalPreview:
    """Read-only preview of a proposed Recognition Pattern before human confirmation."""

    pattern: RecognitionPattern
    rel_path: str
    rendered_markdown: str
    historical_match_count: int
    backfill_entry_ids: tuple[str, ...]
    user_override_count: int
    sample_matches: tuple[dict[str, Any], ...]
    proactive_recommended: bool
    proactive_reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.pattern.id,
            "rel_path": self.rel_path,
            "category": self.pattern.category,
            "merchant_display": self.pattern.merchant_display,
            "priority": self.pattern.priority,
            "status": self.pattern.status,
            "match": self.pattern.match.to_dict(),
            "historical_match_count": self.historical_match_count,
            "backfill_count": len(self.backfill_entry_ids),
            "user_override_count": self.user_override_count,
            "sample_matches": list(self.sample_matches),
            "proactive_recommended": self.proactive_recommended,
            "proactive_reasons": list(self.proactive_reasons),
        }


def _evaluate_proactive_eligibility(
    pattern: RecognitionPattern,
    *,
    historical_match_count: int,
    recurring_hint: str | None,
) -> tuple[bool, tuple[str, ...]]:
    reasons: list[str] = []
    if historical_match_count >= 2:
        reasons.append(f"historical_matches>=2 ({historical_match_count} matches)")

    if recurring_hint and recurring_hint.strip():
        reasons.append(f"recurring_hint:{recurring_hint.strip().lower()}")

    haystack = " ".join(
        part for part in (pattern.category, pattern.rationale, pattern.merchant_display or "") if part
    ).casefold()
    for kw in RECURRING_KEYWORDS:
        if kw in haystack:
            reasons.append(f"recurring_category_or_rationale:{kw}")
            break

    return bool(reasons), tuple(reasons)


def _query_candidates(conn: psycopg.Connection[Any]) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cur:
        return cur.execute(
            """
            SELECT e.entry_id::text AS entry_id,
                   e.plaid_transaction_id,
                   e.linked_account_id,
                   a.mask AS account_mask,
                   e.status,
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
                   e.pattern_ref
            FROM ledger_entries e
            JOIN linked_accounts a ON a.linked_account_id = e.linked_account_id
            WHERE e.status IN ('pending', 'posted')
            ORDER BY e.date DESC, e.created_at DESC
            """
        ).fetchall()


def propose_pattern(
    dsn_or_conn: str | psycopg.Connection[Any],
    *,
    pattern: RecognitionPattern,
    sample_limit: int = 5,
    recurring_hint: str | None = None,
) -> PatternProposalPreview:
    """Build a read-only proposal preview for a Recognition Pattern.

    Never writes to Vault or mutates Postgres.
    """
    if isinstance(dsn_or_conn, str):
        with psycopg.connect(dsn_or_conn) as conn:
            rows = _query_candidates(conn)
    else:
        rows = _query_candidates(dsn_or_conn)

    matched = [r for r in rows if pattern.match.matches(r)]
    backfill_ids = tuple(
        str(r["entry_id"]) for r in matched if r.get("classified_by") != "user"
    )
    user_override_count = sum(1 for r in matched if r.get("classified_by") == "user")
    samples = tuple(
        json_safe(
            {
                "entry_id": r["entry_id"],
                "date": r["date"],
                "amount": r["amount"],
                "original_description": r["original_description"],
                "merchant_name": r["merchant_name"],
                "category": r["category"],
                "classified_by": r["classified_by"],
            }
        )
        for r in matched[: max(0, sample_limit)]
    )

    rel_path = pattern.rel_path or f"patterns/{pattern.id}.md"
    rendered = render_pattern_markdown(pattern)
    proactive, reasons = _evaluate_proactive_eligibility(
        pattern,
        historical_match_count=len(matched),
        recurring_hint=recurring_hint,
    )

    return PatternProposalPreview(
        pattern=pattern,
        rel_path=rel_path,
        rendered_markdown=rendered,
        historical_match_count=len(matched),
        backfill_entry_ids=backfill_ids,
        user_override_count=user_override_count,
        sample_matches=samples,
        proactive_recommended=proactive,
        proactive_reasons=reasons,
    )


def commit_pattern_proposal(
    *,
    assembler: WorkspaceAssembler,
    commit_gate: VaultCommitGate,
    proposal: PatternProposalPreview,
    run_id: str,
    reason: str,
    backfill_entry_ids: Sequence[str] | None = None,
    stage: str = "inquiry",
) -> CommitOutcome:
    """Commit a human-confirmed pattern file + optional bulk-reclassify write-intent atomically."""
    staged = assembler.stage(run_id=run_id, stage=stage, copy_method_readonly=False)
    try:
        dest = staged.staged_dir / proposal.rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(proposal.rendered_markdown, encoding="utf-8")

        target_ids = (
            list(backfill_entry_ids)
            if backfill_entry_ids is not None
            else list(proposal.backfill_entry_ids)
        )
        intents: list[WriteIntent] = []
        if target_ids:
            intents.append(
                validate_and_build_intent(
                    "bulk-reclassify",
                    {
                        "category": proposal.pattern.category,
                        "merchant_display": proposal.pattern.merchant_display,
                        "classified_by": "pattern",
                        "entry_ids": target_ids,
                        "overwrite_user": False,
                        "reason": reason,
                        "pattern_ref": proposal.pattern.id,
                        "run_id": run_id,
                    },
                    default_run_id=run_id,
                )
            )

        return commit_gate.commit(staged, write_intents=intents)
    finally:
        staged.cleanup()
