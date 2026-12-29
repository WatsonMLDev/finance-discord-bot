"""CLI entrypoint for finance-bot (db migrate, vault init, sync, digest, bot run)."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from datetime import date
import json
import os
import sys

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

    # sync subcommand (pattern matching + inquiry trigger evaluation)
    sync_parser = subparsers.add_parser(
        "sync",
        help="Run Recognition Pattern matching and Inquiry trigger evaluation",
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
        from finance_bot.budget.config import load_rules
        from finance_bot.budget.inquiries import evaluate_inquiry_triggers
        from finance_bot.patterns.matcher import apply_patterns_to_ledger
        from finance_bot.patterns.models import load_patterns

        patterns = load_patterns(vault_dir, include_disabled=False)
        pat_res = apply_patterns_to_ledger(args.database_url, patterns)
        rules = load_rules(vault_dir)
        inq_res = evaluate_inquiry_triggers(args.database_url, rules)
        print(
            f"Sync reconciliation complete: patterns_classified={len(pat_res.classified)}, "
            f"inquiries_opened={len(inq_res.opened)}, overflow={inq_res.overflow_count}"
        )
        return 0

    if args.command == "digest":
        vault_dir = args.vault_dir or default_vault_dir()
        if vault_dir is None:
            print("Error: --vault-dir or FINANCE_VAULT_DIR must be provided.", file=sys.stderr)
            return 2
        from finance_bot.discord.digests import generate_monthly_digest, generate_weekly_digest

        if args.digest_command == "weekly":
            as_of = date.fromisoformat(args.as_of) if args.as_of else None
            print(generate_weekly_digest(args.database_url, vault_dir, as_of=as_of))
            return 0
        if args.digest_command == "monthly":
            as_of = date.fromisoformat(args.as_of) if args.as_of else None
            print(
                generate_monthly_digest(
                    args.database_url,
                    vault_dir,
                    year=args.year,
                    month=args.month,
                    as_of=as_of,
                )
            )
            return 0

    if args.command == "bot" and args.bot_command == "run":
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
