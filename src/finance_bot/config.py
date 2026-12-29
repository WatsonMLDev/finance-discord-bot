"""Environment and default path configuration for finance-bot."""

from __future__ import annotations

import os
from pathlib import Path


def repo_root() -> Path:
    """Return the repository root directory when running from a checkout."""
    return Path(__file__).resolve().parents[2]


def default_method_dir() -> Path:
    env_val = os.environ.get("FINANCE_METHOD_DIR")
    if env_val:
        return Path(env_val).expanduser().resolve()
    return repo_root() / "method"


def default_templates_dir() -> Path:
    return default_method_dir() / "_templates"


def default_vault_dir() -> Path | None:
    env_val = os.environ.get("FINANCE_VAULT_DIR")
    return Path(env_val).expanduser().resolve() if env_val else None


def default_database_url() -> str:
    return os.environ.get(
        "DATABASE_URL",
        "postgresql://finance:finance_dev_password@localhost:5432/finance",
    )


def default_ro_role() -> str:
    return os.environ.get("FINANCE_RO_ROLE", "finance_ro")


def default_ro_password() -> str | None:
    return os.environ.get("FINANCE_RO_PASSWORD")


def default_run_dir() -> Path | None:
    env_val = (os.environ.get("FINANCE_RUN_DIR") or "").strip()
    return Path(env_val).expanduser().resolve() if env_val else None


def default_host_method_dir() -> Path | None:
    env_val = (os.environ.get("FINANCE_HOST_METHOD_DIR") or "").strip()
    return Path(env_val).expanduser().resolve() if env_val else None
