"""CLI entrypoint for finance-bot (db migrate, vault init)."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from finance_bot.config import (
    default_database_url,
    default_ro_password,
    default_ro_role,
    default_vault_dir,
)
from finance_bot.db.migrations import apply_migrations
from finance_bot.vault.init import init_vault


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

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
