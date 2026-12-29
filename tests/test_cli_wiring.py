"""Integration tests for finance-bot CLI sync and digest wiring (Plaid + Discord)."""

from __future__ import annotations

from datetime import date
from pathlib import Path
import shutil

import psycopg
from psycopg.rows import dict_row

from finance_bot.cli import run_digest, run_sync
from finance_bot.db.migrations import apply_migrations
from finance_bot.discord.adapter import FakeDiscordAdapter
from finance_bot.plaid.client import FakePlaidClient
from tests.conftest import IsolatedDatabase

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_VAULT = REPO_ROOT / "examples" / "vault"


def test_cli_run_sync_executes_plaid_patterns_inquiries_and_posts_discord_threads(
    isolated_pg_db: IsolatedDatabase,
    tmp_path: Path,
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    vault_dir = tmp_path / "vault"
    shutil.copytree(EXAMPLE_VAULT, vault_dir)

    plaid = FakePlaidClient(
        accounts_response={
            "item": {"institution_id": "ins_1"},
            "accounts": [
                {
                    "account_id": "acc_1",
                    "name": "Checking",
                    "mask": "1111",
                    "type": "depository",
                    "subtype": "checking",
                    "balances": {"current": 2500.0, "available": 2500.0, "iso_currency_code": "USD"},
                }
            ],
        },
        sync_pages=[
            {
                "added": [
                    {
                        "transaction_id": "tx_coffee_pattern",
                        "account_id": "acc_1",
                        "pending": False,
                        "amount": 6.50,
                        "date": "2026-03-10",
                        "original_description": "ACME COFFEE #102",
                        "name": "Acme Coffee",
                        "merchant_name": "Acme Coffee",
                        "personal_finance_category": {
                            "primary": "FOOD_AND_DRINK",
                            "detailed": "FOOD_AND_DRINK_COFFEE",
                            "confidence_level": "HIGH",
                        },
                    },
                    {
                        "transaction_id": "tx_large_unknown",
                        "account_id": "acc_1",
                        "pending": False,
                        "amount": 185.00,
                        "date": "2026-03-11",
                        "original_description": "MYSTERY SHOP 441",
                        "name": "Mystery Shop",
                        "merchant_name": "Mystery Shop",
                        "personal_finance_category": {
                            "primary": "GENERAL_MERCHANDISE",
                            "detailed": "GENERAL_MERCHANDISE_OTHER",
                            "confidence_level": "LOW",
                        },
                    },
                ],
                "modified": [],
                "removed": [],
                "next_cursor": "cur_cli_1",
                "has_more": False,
            }
        ],
    )
    discord = FakeDiscordAdapter()

    outcome = run_sync(
        database_url=isolated_pg_db.admin_dsn,
        vault_dir=vault_dir,
        plaid_client=plaid,
        plaid_item_id="item_cli_1",
        plaid_access_token="access-sandbox-cli",
        plaid_institution_name="Example Bank",
        post_discord=True,
        inquiries_channel_id="ch_inquiries",
        discord_adapter=discord,
    )

    assert outcome.sync_result is not None
    assert outcome.sync_result.total_added == 2
    assert len(outcome.pattern_result.classified) == 1
    assert len(outcome.inquiry_result.opened) == 1
    assert len(outcome.posted_threads) == 1
    assert len(discord.threads_in("ch_inquiries")) == 1
    assert "Mystery Shop" in discord.threads_in("ch_inquiries")[0].title

    with psycopg.connect(isolated_pg_db.admin_dsn, row_factory=dict_row) as conn:
        inq_row = conn.execute(
            "SELECT discord_thread_id, discord_channel_id FROM inquiries WHERE status = 'open'"
        ).fetchone()
        assert inq_row is not None
        assert inq_row["discord_channel_id"] == "ch_inquiries"
        assert inq_row["discord_thread_id"] == discord.threads_in("ch_inquiries")[0].thread_id


def test_cli_run_digest_weekly_and_monthly_post_to_discord(
    isolated_pg_db: IsolatedDatabase,
    tmp_path: Path,
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    vault_dir = tmp_path / "vault"
    shutil.copytree(EXAMPLE_VAULT, vault_dir)

    discord = FakeDiscordAdapter()

    weekly_text = run_digest(
        kind="weekly",
        database_url=isolated_pg_db.admin_dsn,
        vault_dir=vault_dir,
        as_of=date(2026, 3, 15),
        post_discord=True,
        digests_channel_id="ch_digests",
        discord_adapter=discord,
    )
    monthly_text = run_digest(
        kind="monthly",
        database_url=isolated_pg_db.admin_dsn,
        vault_dir=vault_dir,
        year=2026,
        month=3,
        as_of=date(2026, 3, 31),
        post_discord=True,
        digests_channel_id="ch_digests",
        discord_adapter=discord,
    )

    msgs = discord.messages_in("ch_digests")
    assert len(msgs) == 2
    assert msgs[0].content == weekly_text
    assert msgs[1].content == monthly_text
