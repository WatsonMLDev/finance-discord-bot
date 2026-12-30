"""CLI entrypoint for finance-bot (db migrate, vault init, sync, digest, bot run)."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
import json
import os
from pathlib import Path
import sys
from typing import Any

from finance_bot.config import (
    default_database_url,
    default_method_dir,
    default_ro_password,
    default_ro_role,
    default_vault_dir,
)
from finance_bot.db.migrations import apply_migrations
from finance_bot.vault.init import init_vault


def _default_ro_dsn(admin_dsn: str) -> str:
    env_ro = os.environ.get("DATABASE_RO_URL")
    if env_ro:
        return env_ro
    return admin_dsn


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="finance-bot",
        description="Personal finance and folder-agent assistant CLI",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # db subcommand
    db_parser = subparsers.add_parser("db", help="Database schema operations")
    db_sub = db_parser.add_subparsers(dest="db_command", required=True)
    migrate_parser = db_sub.add_parser("migrate", help="Apply pending SQL migrations")
    migrate_parser.add_argument(
        "--database-url",
        default=default_database_url(),
        help="Admin Postgres connection URL (default: DATABASE_URL env var)",
    )
    migrate_parser.add_argument(
        "--ro-role",
        default=default_ro_role(),
        help="Read-only Postgres role name (default: FINANCE_RO_ROLE or finance_ro)",
    )
    migrate_parser.add_argument(
        "--ro-password",
        default=default_ro_password(),
        help="Read-only Postgres role password (default: FINANCE_RO_PASSWORD env var)",
    )

    # vault subcommand
    vault_parser = subparsers.add_parser("vault", help="Private Vault operations")
    vault_sub = vault_parser.add_subparsers(dest="vault_command", required=True)
    init_parser = vault_sub.add_parser(
        "init",
        help="Idempotently bootstrap an external private Vault from Method templates",
    )
    init_parser.add_argument(
        "--vault-dir",
        default=None,
        help="Target Vault directory (default: FINANCE_VAULT_DIR env var)",
    )
    init_parser.add_argument(
        "--templates-dir",
        default=None,
        help="Override Method templates directory",
    )

    # sync subcommand (Plaid sync + pattern matching + inquiry trigger evaluation + optional Discord posting)
    sync_parser = subparsers.add_parser(
        "sync",
        help="Run Plaid sync (when configured), Recognition Pattern matching, and Inquiry trigger evaluation",
    )
    sync_parser.add_argument(
        "--database-url",
        default=default_database_url(),
        help="Admin Postgres connection URL (default: DATABASE_URL env var)",
    )
    sync_parser.add_argument(
        "--vault-dir",
        default=None,
        help="Private Vault directory (default: FINANCE_VAULT_DIR env var)",
    )
    sync_parser.add_argument("--plaid-client-id", default=os.environ.get("PLAID_CLIENT_ID"))
    sync_parser.add_argument("--plaid-secret", default=os.environ.get("PLAID_SECRET"))
    sync_parser.add_argument("--plaid-access-token", default=os.environ.get("PLAID_ACCESS_TOKEN"))
    sync_parser.add_argument("--plaid-item-id", default=os.environ.get("PLAID_ITEM_ID"))
    sync_parser.add_argument("--plaid-env", default=os.environ.get("PLAID_ENV", "production"))
    sync_parser.add_argument("--plaid-institution-name", default=os.environ.get("PLAID_INSTITUTION_NAME"))
    sync_parser.add_argument(
        "--post-discord",
        action="store_true",
        help="Post unposted #inquiries threads to Discord via REST API",
    )
    sync_parser.add_argument(
        "--inquiries-channel-id",
        default=os.environ.get("DISCORD_INQUIRIES_CHANNEL_ID"),
        help="Override Discord #inquiries channel ID (default: DISCORD_INQUIRIES_CHANNEL_ID)",
    )

    # digest subcommand (weekly / monthly)
    digest_parser = subparsers.add_parser("digest", help="Generate weekly or monthly #digests")
    digest_sub = digest_parser.add_subparsers(dest="digest_command", required=True)

    weekly_parser = digest_sub.add_parser("weekly", help="Generate weekly spending snapshot")
    weekly_parser.add_argument("--database-url", default=default_database_url())
    weekly_parser.add_argument("--vault-dir", default=None)
    weekly_parser.add_argument(
        "--as-of",
        default=None,
        help="Snapshot date YYYY-MM-DD (default: today)",
    )
    weekly_parser.add_argument(
        "--post-discord",
        action="store_true",
        help="Post the rendered weekly digest to #digests via Discord REST API",
    )
    weekly_parser.add_argument(
        "--digests-channel-id",
        default=os.environ.get("DISCORD_DIGESTS_CHANNEL_ID"),
        help="Override Discord #digests channel ID (default: DISCORD_DIGESTS_CHANNEL_ID)",
    )

    monthly_parser = digest_sub.add_parser("monthly", help="Generate monthly close-out digest")
    monthly_parser.add_argument("--database-url", default=default_database_url())
    monthly_parser.add_argument("--vault-dir", default=None)
    monthly_parser.add_argument("--year", type=int, required=True)
    monthly_parser.add_argument("--month", type=int, required=True)
    monthly_parser.add_argument(
        "--as-of",
        default=None,
        help="Pattern health as-of date YYYY-MM-DD (default: end of month)",
    )
    monthly_parser.add_argument(
        "--post-discord",
        action="store_true",
        help="Post the rendered monthly digest to #digests via Discord REST API",
    )
    monthly_parser.add_argument(
        "--digests-channel-id",
        default=os.environ.get("DISCORD_DIGESTS_CHANNEL_ID"),
        help="Override Discord #digests channel ID (default: DISCORD_DIGESTS_CHANNEL_ID)",
    )

    # bot subcommand
    bot_parser = subparsers.add_parser("bot", help="Discord bot runtime")
    bot_sub = bot_parser.add_subparsers(dest="bot_command", required=True)
    run_parser = bot_sub.add_parser("run", help="Run the live 4-channel Discord bot")
    run_parser.add_argument("--database-url", default=default_database_url())
    run_parser.add_argument("--ro-database-url", default=None)
    run_parser.add_argument("--vault-dir", default=None)
    run_parser.add_argument("--method-dir", default=None)
    run_parser.add_argument(
        "--sandbox",
        choices=("auto", "runsc", "runc", "docker", "local"),
        default=os.environ.get("FINANCE_SANDBOX_RUNTIME", "auto"),
        help="Sandbox runtime adapter (default: FINANCE_SANDBOX_RUNTIME or auto)",
    )

    # healthcheck subcommand
    hc_parser = subparsers.add_parser(
        "healthcheck",
        help="Verify Postgres connectivity, migrations, RO role, Vault, and Method",
    )
    hc_parser.add_argument(
        "--database-url",
        default=default_database_url(),
        help="Admin Postgres connection URL (default: DATABASE_URL env var)",
    )
    hc_parser.add_argument(
        "--ro-database-url",
        default=os.environ.get("DATABASE_RO_URL"),
        help="Read-only Postgres connection URL (default: DATABASE_RO_URL env var)",
    )
    hc_parser.add_argument(
        "--ro-role",
        default=default_ro_role(),
        help="Read-only Postgres role name when --ro-database-url is omitted",
    )
    hc_parser.add_argument(
        "--vault-dir",
        default=None,
        help="Private Vault directory (default: FINANCE_VAULT_DIR env var)",
    )
    hc_parser.add_argument(
        "--method-dir",
        default=None,
        help="Public Method directory (default: FINANCE_METHOD_DIR or repo method/)",
    )
    hc_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Output machine-readable JSON health report",
    )

    return parser


@dataclass(frozen=True)
class SyncCommandResult:
    """Combined result of `finance-bot sync`."""

    sync_result: Any | None
    pattern_result: Any
    inquiry_result: Any
    posted_threads: tuple[Any, ...] = ()
    overflow_count: int = 0
    overflow_message: Any | None = None


def run_sync(
    *,
    database_url: str,
    vault_dir: Path | str,
    plaid_client: Any | None = None,
    plaid_client_id: str | None = None,
    plaid_secret: str | None = None,
    plaid_access_token: str | None = None,
    plaid_item_id: str | None = None,
    plaid_env: str = "production",
    plaid_institution_name: str | None = None,
    post_discord: bool = False,
    inquiries_channel_id: str | None = None,
    discord_token: str | None = None,
    discord_adapter: Any | None = None,
) -> SyncCommandResult:
    """Execute optional Plaid sync -> pattern matching -> inquiry triggers -> optional Discord posting."""
    from finance_bot.budget.config import load_rules
    from finance_bot.budget.inquiries import evaluate_inquiry_triggers
    from finance_bot.patterns.matcher import apply_patterns_to_ledger
    from finance_bot.patterns.models import load_patterns

    sync_res = None
    has_live_plaid_creds = all(
        (
            (plaid_client_id or "").strip(),
            (plaid_secret or "").strip(),
            (plaid_access_token or "").strip(),
            (plaid_item_id or "").strip(),
        )
    )
    if plaid_client is not None or has_live_plaid_creds:
        from finance_bot.plaid.client import HttpPlaidClient
        from finance_bot.plaid.sync import sync_plaid_item

        client = plaid_client or HttpPlaidClient(
            client_id=(plaid_client_id or "").strip(),
            secret=(plaid_secret or "").strip(),
            env=plaid_env,
        )
        item_id = (plaid_item_id or "").strip()
        access_token = (plaid_access_token or "").strip()
        if not item_id or not access_token:
            raise ValueError("plaid_item_id and plaid_access_token are required when Plaid sync is enabled")
        sync_res = sync_plaid_item(
            database_url,
            client,
            item_id=item_id,
            access_token=access_token,
            institution_name=plaid_institution_name,
        )

    patterns = load_patterns(vault_dir, include_disabled=False)
    pat_res = apply_patterns_to_ledger(database_url, patterns)
    rules = load_rules(vault_dir)
    inq_res = evaluate_inquiry_triggers(database_url, rules)

    posted_threads: tuple[Any, ...] = ()
    overflow_count = inq_res.overflow_count
    overflow_msg = None

    if post_discord:
        from finance_bot.discord.adapter import DiscordRestAdapter
        from finance_bot.discord.bot import post_unposted_inquiries

        ch_id = (inquiries_channel_id or os.environ.get("DISCORD_INQUIRIES_CHANNEL_ID", "")).strip()
        if not ch_id:
            raise ValueError("DISCORD_INQUIRIES_CHANNEL_ID or --inquiries-channel-id is required for --post-discord")
        adapter = discord_adapter
        if adapter is None:
            tok = (discord_token or os.environ.get("DISCORD_BOT_TOKEN", "")).strip()
            if not tok:
                raise ValueError("DISCORD_BOT_TOKEN is required for --post-discord")
            adapter = DiscordRestAdapter(token=tok)
        threads, overflow_count, overflow_msg = post_unposted_inquiries(
            database_url,
            adapter,
            ch_id,
            max_threads=rules.inquiry_thresholds.max_threads_per_sync,
        )
        posted_threads = tuple(threads)

    return SyncCommandResult(
        sync_result=sync_res,
        pattern_result=pat_res,
        inquiry_result=inq_res,
        posted_threads=posted_threads,
        overflow_count=overflow_count,
        overflow_message=overflow_msg,
    )


def run_digest(
    *,
    kind: str,
    database_url: str,
    vault_dir: Path | str,
    year: int | None = None,
    month: int | None = None,
    as_of: date | None = None,
    post_discord: bool = False,
    digests_channel_id: str | None = None,
    discord_token: str | None = None,
    discord_adapter: Any | None = None,
) -> str:
    """Render weekly or monthly digest markdown and optionally post it to #digests."""
    from finance_bot.discord.digests import generate_monthly_digest, generate_weekly_digest

    if kind == "weekly":
        content = generate_weekly_digest(database_url, vault_dir, as_of=as_of)
    elif kind == "monthly":
        if year is None or month is None:
            raise ValueError("monthly digest requires year and month")
        content = generate_monthly_digest(
            database_url,
            vault_dir,
            year=year,
            month=month,
            as_of=as_of,
        )
    else:
        raise ValueError(f"Unsupported digest kind: {kind!r}")

    if post_discord:
        from finance_bot.discord.adapter import DiscordRestAdapter

        ch_id = (digests_channel_id or os.environ.get("DISCORD_DIGESTS_CHANNEL_ID", "")).strip()
        if not ch_id:
            raise ValueError("DISCORD_DIGESTS_CHANNEL_ID or --digests-channel-id is required for --post-discord")
        adapter = discord_adapter
        if adapter is None:
            tok = (discord_token or os.environ.get("DISCORD_BOT_TOKEN", "")).strip()
            if not tok:
                raise ValueError("DISCORD_BOT_TOKEN is required for --post-discord")
            adapter = DiscordRestAdapter(token=tok)
        adapter.post_message(ch_id, content)

    return content


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "db" and args.db_command == "migrate":
        applied = apply_migrations(
            args.database_url,
            ro_role=args.ro_role,
            ro_password=args.ro_password,
        )
        if applied:
            print(f"Applied migrations: {', '.join(applied)}")
        else:
            print("Database schema is already up to date.")
        return 0

    if args.command == "vault" and args.vault_command == "init":
        vault_dir = args.vault_dir or default_vault_dir()
        if vault_dir is None:
            print(
                "Error: --vault-dir or FINANCE_VAULT_DIR must be provided.",
                file=sys.stderr,
            )
            return 2
        result = init_vault(vault_dir, templates_dir=args.templates_dir)
        print(
            f"Vault initialized at {result.vault_dir} "
            f"(created: {len(result.created)}, skipped: {len(result.skipped)})"
        )
        return 0

    if args.command == "sync":
        vault_dir = args.vault_dir or default_vault_dir()
        if vault_dir is None:
            print("Error: --vault-dir or FINANCE_VAULT_DIR must be provided.", file=sys.stderr)
            return 2
        outcome = run_sync(
            database_url=args.database_url,
            vault_dir=vault_dir,
            plaid_client_id=args.plaid_client_id,
            plaid_secret=args.plaid_secret,
            plaid_access_token=args.plaid_access_token,
            plaid_item_id=args.plaid_item_id,
            plaid_env=args.plaid_env,
            plaid_institution_name=args.plaid_institution_name,
            post_discord=args.post_discord,
            inquiries_channel_id=args.inquiries_channel_id,
        )
        plaid_part = (
            f"plaid_added={outcome.sync_result.total_added}, "
            if outcome.sync_result is not None
            else ""
        )
        discord_part = (
            f", discord_threads_posted={len(outcome.posted_threads)}"
            if args.post_discord
            else ""
        )
        print(
            f"Sync reconciliation complete: {plaid_part}"
            f"patterns_classified={len(outcome.pattern_result.classified)}, "
            f"inquiries_opened={len(outcome.inquiry_result.opened)}, "
            f"overflow={outcome.overflow_count}{discord_part}"
        )
        return 0

    if args.command == "digest":
        vault_dir = args.vault_dir or default_vault_dir()
        if vault_dir is None:
            print("Error: --vault-dir or FINANCE_VAULT_DIR must be provided.", file=sys.stderr)
            return 2
        as_of = date.fromisoformat(args.as_of) if args.as_of else None
        if args.digest_command == "weekly":
            print(
                run_digest(
                    kind="weekly",
                    database_url=args.database_url,
                    vault_dir=vault_dir,
                    as_of=as_of,
                    post_discord=args.post_discord,
                    digests_channel_id=args.digests_channel_id,
                )
            )
            return 0
        if args.digest_command == "monthly":
            print(
                run_digest(
                    kind="monthly",
                    database_url=args.database_url,
                    vault_dir=vault_dir,
                    year=args.year,
                    month=args.month,
                    as_of=as_of,
                    post_discord=args.post_discord,
                    digests_channel_id=args.digests_channel_id,
                )
            )
            return 0

    if args.command == "bot" and args.bot_command == "run":
        import logging

        log_level_name = os.environ.get("FINANCE_LOG_LEVEL", "INFO").strip().upper()
        log_level = getattr(logging, log_level_name, logging.INFO)
        pkg_logger = logging.getLogger("finance_bot")
        if not pkg_logger.handlers:
            handler = logging.StreamHandler()
            handler.setFormatter(
                logging.Formatter("%(asctime)s %(levelname)-8s %(name)s %(message)s")
            )
            pkg_logger.addHandler(handler)
        pkg_logger.setLevel(log_level)
        pkg_logger.propagate = False

        vault_dir = args.vault_dir or default_vault_dir()
        if vault_dir is None:
            print("Error: --vault-dir or FINANCE_VAULT_DIR must be provided.", file=sys.stderr)
            return 2
        token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
        if not token:
            print("Error: DISCORD_BOT_TOKEN env var must be set.", file=sys.stderr)
            return 2

        from finance_bot.agent import HostAgentOrchestrator
        from finance_bot.discord import (
            DiscordChannelConfig,
            FinanceDiscordBot,
            run_discord_bot,
        )
        from finance_bot.llm import GeminiLLMClient
        from finance_bot.sandbox import resolve_sandbox_runtime

        channels = DiscordChannelConfig.from_env()
        llm = GeminiLLMClient.from_env()
        sandbox = resolve_sandbox_runtime(args.sandbox)
        method_dir = args.method_dir or default_method_dir()
        ro_dsn = args.ro_database_url or _default_ro_dsn(args.database_url)
        pkg_logger.info(
            "Starting finance-bot: sandbox=%s vault=%s gemini=%s fallback=%s",
            type(sandbox).__name__,
            vault_dir,
            llm.primary_model,
            llm.fallback_mode or "none",
        )
        orchestrator = HostAgentOrchestrator(
            admin_dsn=args.database_url,
            ro_dsn=ro_dsn,
            vault_dir=vault_dir,
            method_dir=method_dir,
            llm_client=llm,
            sandbox_runtime=sandbox,
        )

        def _factory(adapter: object) -> FinanceDiscordBot:
            return FinanceDiscordBot(
                admin_dsn=args.database_url,
                ro_dsn=ro_dsn,
                vault_dir=vault_dir,
                method_dir=method_dir,
                channels=channels,
                discord=adapter,  # type: ignore[arg-type]
                orchestrator=orchestrator,
            )

        run_discord_bot(token=token, bot_factory=_factory)
        return 0

    if args.command == "healthcheck":
        from finance_bot.healthcheck import run_healthcheck

        vault_dir = args.vault_dir or default_vault_dir()
        method_dir = args.method_dir or default_method_dir()
        report = run_healthcheck(
            args.database_url,
            ro_dsn=args.ro_database_url,
            ro_role=args.ro_role,
            vault_dir=vault_dir,
            method_dir=method_dir,
        )
        if args.as_json:
            print(json.dumps(report.to_dict(), indent=2))
        else:
            for item in report.checks:
                status = "PASS" if item.ok else "FAIL"
                print(f"[{status}] {item.name}: {item.detail}")
        return 0 if report.ok else 1

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
