"""Discord four-channel bot, adapters, digests, and Tier 3 conflict resolution."""

from finance_bot.discord.adapter import (
    CreatedThread,
    DiscordAdapter,
    DiscordChannelConfig,
    DiscordPyAdapter,
    FakeDiscordAdapter,
    PostedMessage,
    ThreadReply,
    run_discord_bot,
)
from finance_bot.discord.bot import (
    ChatTurnOutcome,
    FinanceDiscordBot,
    SyncWorkflowResult,
)
from finance_bot.discord.conflicts import (
    ConflictResolutionResult,
    post_vault_conflict_thread,
    resolve_vault_conflict_reply,
)
from finance_bot.discord.digests import (
    generate_monthly_digest,
    generate_weekly_digest,
)

__all__ = [
    "ChatTurnOutcome",
    "ConflictResolutionResult",
    "CreatedThread",
    "DiscordAdapter",
    "DiscordChannelConfig",
    "DiscordPyAdapter",
    "FakeDiscordAdapter",
    "FinanceDiscordBot",
    "PostedMessage",
    "SyncWorkflowResult",
    "ThreadReply",
    "generate_monthly_digest",
    "generate_weekly_digest",
    "post_vault_conflict_thread",
    "resolve_vault_conflict_reply",
    "run_discord_bot",
]
