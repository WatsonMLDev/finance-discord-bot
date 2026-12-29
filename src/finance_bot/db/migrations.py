"""Plain SQL migration runner and read-only Postgres role setup."""

from __future__ import annotations

from pathlib import Path

import psycopg
from psycopg import sql

SQL_DIR = Path(__file__).parent / "sql"

READONLY_RELATIONS: tuple[str, ...] = (
    "linked_accounts",
    "ledger_entries",
    "ledger_audit_log",
    "entry_annotations",
    "entry_flags",
    "inquiries",
    "internal_transfers",
    "sync_runs",
    "plaid_sync_status",
)


def _discover_migrations(sql_dir: Path = SQL_DIR) -> list[Path]:
    return sorted(p for p in sql_dir.glob("*.sql") if p.is_file())


def ensure_readonly_role(
    conn: psycopg.Connection,
    *,
    ro_role: str = "finance_ro",
    ro_password: str | None = None,
) -> None:
    """Create (if missing) and configure strict SELECT-only grants for the RO role."""
    role_ident = sql.Identifier(ro_role)
    exists = conn.execute(
        "SELECT 1 FROM pg_roles WHERE rolname = %s",
        (ro_role,),
    ).fetchone()

    if not exists:
        if ro_password is not None:
            conn.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    role_ident,
                    sql.Literal(ro_password),
                )
            )
        else:
            conn.execute(sql.SQL("CREATE ROLE {} LOGIN").format(role_ident))
    elif ro_password is not None:
        conn.execute(
            sql.SQL("ALTER ROLE {} WITH LOGIN PASSWORD {}").format(
                role_ident,
                sql.Literal(ro_password),
            )
        )

    dbname = conn.execute("SELECT current_database()").fetchone()[0]
    db_ident = sql.Identifier(dbname)

    conn.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM {}").format(db_ident, role_ident))
    conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(db_ident, role_ident))
    conn.execute(sql.SQL("REVOKE ALL ON SCHEMA public FROM {}").format(role_ident))
    conn.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(role_ident))
    conn.execute(
        sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {}").format(role_ident)
    )
    conn.execute(
        sql.SQL("REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {}").format(role_ident)
    )

    for relation in READONLY_RELATIONS:
        conn.execute(
            sql.SQL("GRANT SELECT ON TABLE public.{} TO {}").format(
                sql.Identifier(relation),
                role_ident,
            )
        )


def apply_migrations(
    dsn: str,
    *,
    ro_role: str = "finance_ro",
    ro_password: str | None = None,
    sql_dir: Path = SQL_DIR,
) -> list[str]:
    """Apply pending plain SQL migrations in filename order and configure RO role.

    Returns the list of migration versions applied in this call.
    """
    applied_now: list[str] = []

    with psycopg.connect(dsn) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version text PRIMARY KEY,
                applied_at timestamptz NOT NULL DEFAULT now()
            )
            """
        )
        conn.commit()

        existing = {
            row[0]
            for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
        }

        for migration_path in _discover_migrations(sql_dir):
            version = migration_path.name
            if version in existing:
                continue
            migration_sql = migration_path.read_text(encoding="utf-8")
            with conn.transaction():
                conn.execute(migration_sql)
                conn.execute(
                    "INSERT INTO schema_migrations (version) VALUES (%s)",
                    (version,),
                )
            applied_now.append(version)

        with conn.transaction():
            ensure_readonly_role(conn, ro_role=ro_role, ro_password=ro_password)

    return applied_now
