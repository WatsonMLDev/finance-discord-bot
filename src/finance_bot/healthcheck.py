"""Startup and runtime health checks for Postgres, RO role, Vault, and Method."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg

from finance_bot.config import default_method_dir, default_ro_role
from finance_bot.db.migrations import SQL_DIR
from finance_bot.vault.validator import VaultValidator


@dataclass(frozen=True)
class HealthCheckItem:
    """Result of a single startup health check."""

    name: str
    ok: bool
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}


@dataclass(frozen=True)
class HealthCheckReport:
    """Aggregated health check report."""

    ok: bool
    checks: tuple[HealthCheckItem, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checks": [c.to_dict() for c in self.checks],
        }


def _check_postgres_and_migrations(
    admin_dsn: str,
    *,
    ro_dsn: str | None,
    ro_role: str,
) -> list[HealthCheckItem]:
    items: list[HealthCheckItem] = []

    try:
        conn = psycopg.connect(admin_dsn, connect_timeout=5)
    except Exception as exc:
        items.append(HealthCheckItem("postgres_connectivity", False, f"connection failed: {exc}"))
        items.append(HealthCheckItem("migrations_applied", False, "skipped (postgres unreachable)"))
        items.append(HealthCheckItem("readonly_role", False, "skipped (postgres unreachable)"))
        return items

    migrations_ok = False
    with conn:
        try:
            row = conn.execute("SELECT 1").fetchone()
            if row and row[0] == 1:
                items.append(HealthCheckItem("postgres_connectivity", True, "connected"))
            else:
                items.append(HealthCheckItem("postgres_connectivity", False, "unexpected SELECT 1 result"))
        except Exception as exc:
            items.append(HealthCheckItem("postgres_connectivity", False, f"query failed: {exc}"))

        # Check migrations
        expected_versions = sorted(p.name for p in SQL_DIR.glob("*.sql") if p.is_file())
        try:
            has_table = conn.execute(
                "SELECT to_regclass('public.schema_migrations') IS NOT NULL"
            ).fetchone()
            if not has_table or not has_table[0]:
                items.append(
                    HealthCheckItem(
                        "migrations_applied",
                        False,
                        "schema_migrations table missing (run `finance-bot db migrate`)",
                    )
                )
            else:
                applied = {
                    r[0]
                    for r in conn.execute("SELECT version FROM public.schema_migrations").fetchall()
                }
                missing = [v for v in expected_versions if v not in applied]
                if missing:
                    items.append(
                        HealthCheckItem(
                            "migrations_applied",
                            False,
                            f"pending migrations: {', '.join(missing)}",
                        )
                    )
                else:
                    migrations_ok = True
                    items.append(
                        HealthCheckItem(
                            "migrations_applied",
                            True,
                            f"{len(expected_versions)} migration(s) applied",
                        )
                    )
        except Exception as exc:
            items.append(HealthCheckItem("migrations_applied", False, f"check failed: {exc}"))

        # Check read-only role
        if not migrations_ok:
            items.append(
                HealthCheckItem("readonly_role", False, "skipped (migrations not applied)")
            )
        elif ro_dsn:
            items.append(_check_ro_dsn(ro_dsn))
        else:
            items.append(_check_ro_role_via_admin(conn, ro_role))

    return items


def _check_ro_dsn(ro_dsn: str) -> HealthCheckItem:
    try:
        with psycopg.connect(ro_dsn, connect_timeout=5) as ro_conn:
            ro_conn.execute("SELECT count(*) FROM public.plaid_sync_status").fetchone()
            privs = ro_conn.execute(
                """
                SELECT
                    has_table_privilege(current_user, 'public.plaid_items', 'SELECT'),
                    has_table_privilege(current_user, 'public.ledger_entries', 'INSERT')
                """
            ).fetchone()
            can_read_items, can_insert_ledger = bool(privs[0]), bool(privs[1])
            if can_read_items:
                return HealthCheckItem(
                    "readonly_role",
                    False,
                    "RO role must not have SELECT on public.plaid_items",
                )
            if can_insert_ledger:
                return HealthCheckItem(
                    "readonly_role",
                    False,
                    "RO role must not have INSERT on public.ledger_entries",
                )
            return HealthCheckItem("readonly_role", True, "RO role verified (SELECT-only)")
    except Exception as exc:
        return HealthCheckItem("readonly_role", False, f"RO connection/check failed: {exc}")


def _check_ro_role_via_admin(conn: psycopg.Connection, ro_role: str) -> HealthCheckItem:
    try:
        exists = conn.execute(
            "SELECT 1 FROM pg_roles WHERE rolname = %s",
            (ro_role,),
        ).fetchone()
        if not exists:
            return HealthCheckItem("readonly_role", False, f"role '{ro_role}' does not exist")
        privs = conn.execute(
            """
            SELECT
                has_table_privilege(%s, 'public.plaid_sync_status', 'SELECT'),
                has_table_privilege(%s, 'public.plaid_items', 'SELECT'),
                has_table_privilege(%s, 'public.ledger_entries', 'INSERT')
            """,
            (ro_role, ro_role, ro_role),
        ).fetchone()
        can_read_status, can_read_items, can_insert_ledger = (
            bool(privs[0]),
            bool(privs[1]),
            bool(privs[2]),
        )
        if not can_read_status:
            return HealthCheckItem(
                "readonly_role",
                False,
                f"role '{ro_role}' missing SELECT on public.plaid_sync_status",
            )
        if can_read_items or can_insert_ledger:
            return HealthCheckItem(
                "readonly_role",
                False,
                f"role '{ro_role}' has excessive privileges",
            )
        return HealthCheckItem("readonly_role", True, f"role '{ro_role}' verified (SELECT-only)")
    except Exception as exc:
        return HealthCheckItem("readonly_role", False, f"RO role check failed: {exc}")


def _check_vault(vault_dir: Path | str | None) -> HealthCheckItem:
    if vault_dir is None:
        return HealthCheckItem(
            "vault_validation",
            False,
            "FINANCE_VAULT_DIR / --vault-dir not configured",
        )
    root = Path(vault_dir)
    if not root.is_dir():
        return HealthCheckItem(
            "vault_validation",
            False,
            f"Vault directory does not exist: {root} (run `finance-bot vault init`)",
        )

    required_files = (
        root / "_meta" / "keep-out.txt",
        root / "budget" / "budget.yaml",
        root / "budget" / "rules.yaml",
    )
    missing = [str(p.relative_to(root)) for p in required_files if not p.is_file()]
    if not (root / "patterns").is_dir():
        missing.append("patterns/")
    if missing:
        return HealthCheckItem(
            "vault_validation",
            False,
            f"missing required Vault entries: {', '.join(missing)}",
        )

    result = VaultValidator().validate(root)
    if not result.ok:
        return HealthCheckItem("vault_validation", False, result.summary())
    return HealthCheckItem("vault_validation", True, f"Vault valid at {root}")


def _check_method_dir(method_dir: Path | str | None) -> HealthCheckItem:
    root = Path(method_dir) if method_dir is not None else default_method_dir()
    if not root.is_dir():
        return HealthCheckItem("method_dir", False, f"Method directory not found: {root}")
    required = (
        root / "AGENTS.md",
        root / "check.md",
        root / "_tools" / "ledger_query.py",
        root / "_tools" / "ledger_mutate.py",
        root / "_tools" / "sql_read.py",
    )
    missing = [str(p.relative_to(root)) for p in required if not p.is_file()]
    if missing:
        return HealthCheckItem(
            "method_dir",
            False,
            f"missing Method files: {', '.join(missing)}",
        )
    return HealthCheckItem("method_dir", True, f"Method tree verified at {root}")


def run_healthcheck(
    admin_dsn: str,
    *,
    ro_dsn: str | None = None,
    ro_role: str | None = None,
    vault_dir: Path | str | None = None,
    method_dir: Path | str | None = None,
) -> HealthCheckReport:
    """Run startup health checks across Postgres, RO role, Vault, and Method."""
    checks: list[HealthCheckItem] = []
    checks.extend(
        _check_postgres_and_migrations(
            admin_dsn,
            ro_dsn=ro_dsn,
            ro_role=ro_role or default_ro_role(),
        )
    )
    checks.append(_check_vault(vault_dir))
    checks.append(_check_method_dir(method_dir))
    return HealthCheckReport(ok=all(c.ok for c in checks), checks=tuple(checks))
