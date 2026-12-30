"""Four-channel Discord bot orchestrator (#inquiries, #vault-conflicts, #digests, #chat)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row

from finance_bot.agent.orchestrator import HostAgentOrchestrator, TurnResult
from finance_bot.agent.session_store import AgentSessionStore
from finance_bot.budget.config import load_rules
from finance_bot.budget.inquiries import InquiryEvaluationResult, evaluate_inquiry_triggers
from finance_bot.discord.adapter import (
    CreatedThread,
    DiscordAdapter,
    DiscordChannelConfig,
    PostedMessage,
)
from finance_bot.discord.conflicts import (
    ConflictResolutionResult,
    post_vault_conflict_thread,
    resolve_vault_conflict_reply,
)
from finance_bot.discord.digests import generate_monthly_digest, generate_weekly_digest
from finance_bot.patterns.matcher import PatternApplyResult, apply_patterns_to_ledger
from finance_bot.patterns.models import load_patterns
from finance_bot.plaid.client import PlaidClient
from finance_bot.plaid.sync import SyncItemResult, sync_plaid_item


@dataclass(frozen=True)
class SyncWorkflowResult:
    sync_result: SyncItemResult
    pattern_result: PatternApplyResult
    inquiry_result: InquiryEvaluationResult
    posted_threads: tuple[CreatedThread, ...]
    overflow_count: int
    overflow_message: PostedMessage | None


@dataclass(frozen=True)
class ChatTurnOutcome:
    turn_result: TurnResult
    posted_message: PostedMessage | None = None
    thread: CreatedThread | None = None
    conflict_thread: CreatedThread | None = None


def post_unposted_inquiries(
    admin_dsn: str,
    discord: DiscordAdapter,
    inquiries_channel_id: str,
    *,
    max_threads: int = 5,
    session_store: AgentSessionStore | None = None,
) -> tuple[list[CreatedThread], int, PostedMessage | None]:
    """Post up to max_threads dedicated #inquiries threads for open Inquiries without threads."""
    store = session_store or AgentSessionStore(admin_dsn)
    with psycopg.connect(admin_dsn, row_factory=dict_row) as conn:
        unposted = conn.execute(
            """
            SELECT i.inquiry_id::text AS inquiry_id,
                   i.entry_id::text AS entry_id,
                   i.transfer_id::text AS transfer_id,
                   i.kind,
                   i.reason,
                   e.amount,
                   e.date,
                   COALESCE(e.merchant_display, e.merchant_name, e.plaid_name, e.original_description) AS label
            FROM inquiries i
            LEFT JOIN ledger_entries e ON e.entry_id = i.entry_id
            WHERE i.status = 'open'
              AND i.discord_thread_id IS NULL
            ORDER BY i.created_at ASC, e.date ASC NULLS LAST, e.plaid_transaction_id ASC NULLS LAST, i.inquiry_id ASC
            """
        ).fetchall()

    to_post = unposted[:max_threads]
    overflow = max(0, len(unposted) - max_threads)
    created_threads: list[CreatedThread] = []

    for row in to_post:
        label = row["label"] or row["kind"]
        amt_str = (
            f"${abs(Decimal(str(row['amount']))):,.2f}"
            if row.get("amount") is not None
            else ""
        )
        date_str = str(row["date"]) if row.get("date") is not None else ""
        title = f"[Inquiry] {label} {amt_str}".strip()[:95]
        body = (
            f"**Inquiry** (`{row['kind']}`)\n"
            f"- Entry: `{row['entry_id'] or row['transfer_id']}`\n"
            f"- Merchant / Description: {label}\n"
            + (f"- Amount: {amt_str} on {date_str}\n" if amt_str else "")
            + f"- Reason: {row['reason']}\n\n"
            "Reply in this thread to annotate, classify, flag, or confirm a Recognition Pattern."
        )
        thread = discord.create_thread(
            inquiries_channel_id,
            title,
            body,
        )
        with psycopg.connect(admin_dsn) as conn:
            with conn.transaction():
                conn.execute(
                    """
                    UPDATE inquiries
                    SET discord_channel_id = %s,
                        discord_thread_id = %s,
                        discord_message_id = %s
                    WHERE inquiry_id = %s
                    """,
                    (
                        inquiries_channel_id,
                        thread.thread_id,
                        thread.message_id,
                        row["inquiry_id"],
                    ),
                )
        store.create_session(
            stage="inquiry",
            discord_channel_id=inquiries_channel_id,
            discord_thread_id=thread.thread_id,
            inquiry_id=row["inquiry_id"],
        )
        created_threads.append(thread)

    overflow_msg: PostedMessage | None = None
    if overflow > 0:
        overflow_msg = discord.post_message(
            inquiries_channel_id,
            (
                f"Posted {len(created_threads)} Inquiry threads (cap: {max_threads} per sync). "
                f"**{overflow}** additional open Inquiries remain queued for the next sync or "
                "can be inspected via `#chat`."
            ),
        )

    return created_threads, overflow, overflow_msg


class FinanceDiscordBot:
    """Stateless 4-channel Discord coordinator backed by Postgres and HostAgentOrchestrator."""

    def __init__(
        self,
        *,
        admin_dsn: str,
        ro_dsn: str,
        vault_dir: Path | str,
        method_dir: Path | str,
        channels: DiscordChannelConfig,
        discord: DiscordAdapter,
        orchestrator: HostAgentOrchestrator,
    ) -> None:
        self.admin_dsn = admin_dsn
        self.ro_dsn = ro_dsn
        self.vault_dir = Path(vault_dir).resolve()
        self.method_dir = Path(method_dir).resolve()
        self.channels = channels
        self.discord = discord
        self.orchestrator = orchestrator
        self.session_store = AgentSessionStore(admin_dsn)

    def _fetch_inquiry_context(self, inquiry_id: str) -> dict[str, Any]:
        with psycopg.connect(self.admin_dsn, row_factory=dict_row) as conn:
            row = conn.execute(
                """
                SELECT i.inquiry_id::text AS inquiry_id,
                       i.entry_id::text AS entry_id,
                       i.transfer_id::text AS transfer_id,
                       i.kind,
                       i.reason,
                       i.status,
                       e.plaid_transaction_id,
                       e.linked_account_id,
                       e.amount,
                       e.iso_currency_code,
                       e.date,
                       e.original_description,
                       e.plaid_name,
                       e.merchant_name,
                       e.category,
                       e.classified_by,
                       a.name AS account_name,
                       a.mask AS account_mask
                FROM inquiries i
                LEFT JOIN ledger_entries e ON e.entry_id = i.entry_id
                LEFT JOIN linked_accounts a ON a.linked_account_id = e.linked_account_id
                WHERE i.inquiry_id = %s
                """,
                (inquiry_id,),
            ).fetchone()
            if row is None:
                return {"inquiry_id": inquiry_id}
            return {
                k: (str(v) if isinstance(v, (Decimal, date)) else v)
                for k, v in row.items()
                if v is not None
            }

    def post_unposted_inquiries(self, *, max_threads: int = 5) -> tuple[list[CreatedThread], int, PostedMessage | None]:
        """Post up to max_threads dedicated #inquiries threads for open Inquiries without threads."""
        return post_unposted_inquiries(
            self.admin_dsn,
            self.discord,
            self.channels.inquiries_channel_id,
            max_threads=max_threads,
            session_store=self.session_store,
        )

    def sync_and_post_inquiries(
        self,
        plaid_client: PlaidClient,
        *,
        item_id: str,
        access_token: str = "sandbox-token",
        institution_name: str | None = None,
    ) -> SyncWorkflowResult:
        """Run Plaid sync -> active Recognition Patterns -> Inquiry triggers -> #inquiries threads."""
        sync_res = sync_plaid_item(
            self.admin_dsn,
            plaid_client,
            item_id=item_id,
            access_token=access_token,
            institution_name=institution_name,
        )
        patterns = load_patterns(self.vault_dir, include_disabled=False)
        pattern_res = apply_patterns_to_ledger(self.admin_dsn, patterns)
        rules = load_rules(self.vault_dir)
        inquiry_res = evaluate_inquiry_triggers(self.admin_dsn, rules)

        max_threads = rules.inquiry_thresholds.max_threads_per_sync
        posted_threads, overflow_count, overflow_msg = self.post_unposted_inquiries(
            max_threads=max_threads
        )
        return SyncWorkflowResult(
            sync_result=sync_res,
            pattern_result=pattern_res,
            inquiry_result=inquiry_res,
            posted_threads=tuple(posted_threads),
            overflow_count=overflow_count,
            overflow_message=overflow_msg,
        )

    def post_conflict_thread(self, proposal_id: str) -> CreatedThread:
        """Open a dedicated #vault-conflicts thread for a specific Tier 3 proposal."""
        return post_vault_conflict_thread(
            self.admin_dsn,
            self.discord,
            self.channels.vault_conflicts_channel_id,
            proposal_id,
        )

    def post_pending_conflict_threads(self) -> list[CreatedThread]:
        """Open #vault-conflicts threads for any open Tier 3 proposals not yet posted."""
        with psycopg.connect(self.admin_dsn, row_factory=dict_row) as conn:
            rows = conn.execute(
                """
                SELECT proposal_id::text AS proposal_id
                FROM vault_conflict_proposals
                WHERE status = 'open'
                  AND discord_thread_id IS NULL
                ORDER BY created_at ASC
                """
            ).fetchall()
        return [self.post_conflict_thread(r["proposal_id"]) for r in rows]

    def handle_inquiry_reply(
        self,
        thread_id: str,
        user_message: str,
        *,
        images: Sequence[Any] = (),
    ) -> TurnResult:
        """Route a user reply in an #inquiries thread to the stateless host LLM orchestrator."""
        session = self.session_store.find_session_by_thread(thread_id)
        if session is None:
            # Recover session from inquiries table if needed
            with psycopg.connect(self.admin_dsn, row_factory=dict_row) as conn:
                inq = conn.execute(
                    """
                    SELECT inquiry_id::text AS inquiry_id
                    FROM inquiries
                    WHERE discord_thread_id = %s
                    LIMIT 1
                    """,
                    (thread_id,),
                ).fetchone()
            if inq is None:
                raise LookupError(f"No Inquiry or session found for thread {thread_id}")
            session = self.session_store.create_session(
                stage="inquiry",
                discord_channel_id=self.channels.inquiries_channel_id,
                discord_thread_id=thread_id,
                inquiry_id=inq["inquiry_id"],
            )

        ledger_ctx = (
            self._fetch_inquiry_context(session.inquiry_id)
            if session.inquiry_id is not None
            else None
        )
        turn_res = self.orchestrator.run_turn(
            session_id=session.session_id,
            user_message=user_message,
            ledger_context=ledger_ctx,
            images=images,
        )
        self.discord.post_thread_reply(thread_id, turn_res.reply_text)

        if turn_res.commit_outcome.tier == "tier-3" and turn_res.commit_outcome.proposal_id:
            self.post_conflict_thread(turn_res.commit_outcome.proposal_id)

        return turn_res

    def handle_conflict_reply(
        self,
        thread_id: str,
        user_reply: str,
    ) -> ConflictResolutionResult:
        """Handle a user resolution reply in a #vault-conflicts thread."""
        res = resolve_vault_conflict_reply(
            self.admin_dsn,
            self.vault_dir,
            thread_id=thread_id,
            user_reply=user_reply,
        )
        self.discord.post_thread_reply(thread_id, res.message)
        return res

    def post_weekly_digest(self, *, as_of: date | None = None) -> PostedMessage:
        """Generate and post the weekly snapshot to #digests."""
        content = generate_weekly_digest(self.admin_dsn, self.vault_dir, as_of=as_of)
        return self.discord.post_message(self.channels.digests_channel_id, content)

    def post_monthly_digest(
        self,
        *,
        year: int,
        month: int,
        as_of: date | None = None,
    ) -> PostedMessage:
        """Generate and post the monthly close-out to #digests."""
        content = generate_monthly_digest(
            self.admin_dsn,
            self.vault_dir,
            year=year,
            month=month,
            as_of=as_of,
        )
        return self.discord.post_message(self.channels.digests_channel_id, content)

    def handle_chat_message(
        self,
        user_message: str,
        *,
        thread_id: str | None = None,
        branch_thread: bool = False,
        thread_title: str | None = None,
        images: Sequence[Any] = (),
    ) -> ChatTurnOutcome:
        """Handle an ad-hoc #chat question or follow-up inside a branched #chat thread."""
        created_thread: CreatedThread | None = None
        posted_msg: PostedMessage | None = None

        if thread_id is not None:
            session = self.session_store.find_session_by_thread(thread_id)
            if session is None:
                session = self.session_store.create_session(
                    stage="chat",
                    discord_channel_id=self.channels.chat_channel_id,
                    discord_thread_id=thread_id,
                )
            active_thread_id: str | None = thread_id
        elif branch_thread:
            title = (thread_title or f"Chat: {user_message[:60]}").strip()[:95]
            created_thread = self.discord.create_thread(
                self.channels.chat_channel_id,
                title,
                f"Starting dedicated thread for: {user_message}",
            )
            active_thread_id = created_thread.thread_id
            session = self.session_store.create_session(
                stage="chat",
                discord_channel_id=self.channels.chat_channel_id,
                discord_thread_id=active_thread_id,
            )
        else:
            active_thread_id = None
            session = self.session_store.find_active_channel_session(
                self.channels.chat_channel_id,
                stage="chat",
            )
            if session is None:
                session = self.session_store.create_session(
                    stage="chat",
                    discord_channel_id=self.channels.chat_channel_id,
                )

        turn_res = self.orchestrator.run_turn(
            session_id=session.session_id,
            user_message=user_message,
            images=images,
        )

        if active_thread_id is not None:
            self.discord.post_thread_reply(active_thread_id, turn_res.reply_text)
        else:
            posted_msg = self.discord.post_message(
                self.channels.chat_channel_id,
                turn_res.reply_text,
            )

        conflict_thread: CreatedThread | None = None
        if turn_res.commit_outcome.tier == "tier-3" and turn_res.commit_outcome.proposal_id:
            conflict_thread = self.post_conflict_thread(turn_res.commit_outcome.proposal_id)

        return ChatTurnOutcome(
            turn_result=turn_res,
            posted_message=posted_msg,
            thread=created_thread,
            conflict_thread=conflict_thread,
        )

    def dispatch_incoming_message(
        self,
        channel_id: str,
        content: str,
        *,
        thread_id: str | None = None,
        images: Sequence[Any] = (),
    ) -> Any:
        """Route an incoming Discord message event across the 4-channel topology."""
        if channel_id == self.channels.inquiries_channel_id and thread_id is not None:
            return self.handle_inquiry_reply(thread_id, content, images=images)

        if channel_id == self.channels.vault_conflicts_channel_id and thread_id is not None:
            return self.handle_conflict_reply(thread_id, content)

        if channel_id == self.channels.chat_channel_id:
            if thread_id is not None:
                return self.handle_chat_message(content, thread_id=thread_id, images=images)
            stripped = content.strip()
            lowered = stripped.lower()
            if lowered in {"/new", "/reset"}:
                active = self.session_store.find_active_channel_session(
                    self.channels.chat_channel_id,
                    stage="chat",
                )
                if active is not None:
                    self.session_store.update_session(active.session_id, status="completed")
                return self.discord.post_message(
                    self.channels.chat_channel_id,
                    "Started a fresh chat session.",
                )
            branch = lowered.startswith("/thread ")
            cleaned = stripped[8:].strip() if branch else content
            return self.handle_chat_message(cleaned, branch_thread=branch, images=images)

        return None
