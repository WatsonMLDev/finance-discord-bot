"""Shared pytest fixtures for real Postgres integration tests."""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest


DEFAULT_ADMIN_DSN = os.environ.get(
    "TEST_POSTGRES_ADMIN_URL",
    "postgresql://finance:finance_dev_password@localhost:5432/postgres",
)


def _replace_db_and_creds(
    dsn: str,
    *,
    dbname: str,
    user: str | None = None,
    password: str | None = None,
) -> str:
    parsed = urlparse(dsn)
    netloc_user = user if user is not None else (parsed.username or "")
    netloc_pass = password if password is not None else (parsed.password or "")
    host = parsed.hostname or "localhost"
    port = f":{parsed.port}" if parsed.port else ""
    auth = f"{netloc_user}:{netloc_pass}@" if netloc_user else ""
    return urlunparse(parsed._replace(netloc=f"{auth}{host}{port}", path=f"/{dbname}"))


@dataclass(frozen=True)
class IsolatedDatabase:
    dbname: str
    admin_dsn: str
    ro_role: str
    ro_password: str
    ro_dsn: str


@pytest.fixture
def isolated_pg_db() -> Iterator[IsolatedDatabase]:
    """Create a fresh Postgres database and isolated read-only role for one test."""
    suffix = uuid.uuid4().hex[:10]
    dbname = f"finance_test_{suffix}"
    ro_role = f"finance_ro_{suffix}"
    ro_password = f"ro_pass_{suffix}"

    with psycopg.connect(DEFAULT_ADMIN_DSN, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{dbname}"')

    db_dsn = _replace_db_and_creds(DEFAULT_ADMIN_DSN, dbname=dbname)
    ro_dsn = _replace_db_and_creds(
        DEFAULT_ADMIN_DSN,
        dbname=dbname,
        user=ro_role,
        password=ro_password,
    )

    try:
        yield IsolatedDatabase(
            dbname=dbname,
            admin_dsn=db_dsn,
            ro_role=ro_role,
            ro_password=ro_password,
            ro_dsn=ro_dsn,
        )
    finally:
        with psycopg.connect(DEFAULT_ADMIN_DSN, autocommit=True) as conn:
            conn.execute(
                """
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = %s AND pid <> pg_backend_pid()
                """,
                (dbname,),
            )
            conn.execute(f'DROP DATABASE IF EXISTS "{dbname}"')
            conn.execute(f'DROP ROLE IF EXISTS "{ro_role}"')
