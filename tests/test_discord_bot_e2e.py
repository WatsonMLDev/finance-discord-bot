"""End-to-end TDD tests for the 4-channel Discord bot, digests, conflicts, and stateless LLM loop."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row

from finance_bot.agent import HostAgentOrchestrator
from finance_bot.cli import main as cli_main
from finance_bot.config import default_method_dir
from finance_bot.db.migrations import apply_migrations
from finance_bot.discord import (
    DiscordChannelConfig,
    FakeDiscordAdapter,
    FinanceDiscordBot,
)
from finance_bot.llm import FakeLLMClient, LLMMessage, LLMResponse, ToolCall
from finance_bot.plaid.client import FakePlaidClient
from finance_bot.sandbox import LocalSubprocessRuntime
from finance_bot.vault.init import init_vault
from tests.conftest import IsolatedDatabase

CHANNELS = DiscordChannelConfig(
    inquiries_channel_id="ch_inquiries",
    vault_conflicts_channel_id="ch_vault_conflicts",
    digests_channel_id="ch_digests",
    chat_channel_id="ch_chat",
)


def _plaid_tx(
    tx_id: str,
    *,
    account_id: str = "acc_chk",
    amount: float = 125.00,
    tx_date: str = "2026-03-10",
    name: str = "ACME MERCHANT",
    merchant_name: str | None = None,
    orig_desc: str | None = None,
    pfc_primary: str = "GENERAL_MERCHANDISE",
    pfc_detailed: str = "GENERAL_MERCHANDISE_OTHER",
    confidence: str = "LOW",
    pending: bool = False,
) -> dict[str, Any]:
    return {
        "transaction_id": tx_id,
        "account_id": account_id,
        "amount": amount,
        "iso_currency_code": "USD",
        "date": tx_date,
        "name": name,
        "merchant_name": merchant_name or name,
        "original_description": orig_desc or name,
        "pending": pending,
        "payment_channel": "online",
        "personal_finance_category": {
            "primary": pfc_primary,
            "detailed": pfc_detailed,
            "confidence_level": confidence,
        },
    }


def _seed_existing_pattern(vault_dir: Path) -> None:
    pat_path = vault_dir / "patterns" / "whole-foods.md"
    pat_path.write_text(
        """---
id: whole-foods
category: food/groceries
merchant_display: Whole Foods Market
priority: 10
status: active
match:
  original_description:
    contains: WHOLEFDS
---
Regular grocery store purchases.
""",
        encoding="utf-8",
    )


def test_e2e_sync_inquiries_cap_annotate_pattern_bulk_reclassify_and_rollback(
    isolated_pg_db: IsolatedDatabase,
    tmp_path: Path,
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    vault_dir = tmp_path / "vault"
    init_vault(vault_dir)
    _seed_existing_pattern(vault_dir)

    # 1 pattern-matched tx (silent) + 7 unmatched txs (> 5 cap -> 5 threads + overflow notice)
    txs = [
        _plaid_tx(
            "tx_wf_1",
            amount=84.20,
            tx_date="2026-03-01",
            name="WHOLEFDS #102",
            orig_desc="WHOLEFDS MKT #102",
        ),
        _plaid_tx(
            "tx_cloud_1",
            amount=149.00,
            tx_date="2026-03-02",
            name="CLOUDHOST PRO",
            orig_desc="CLOUDHOST PRO MONTHLY",
        ),
        _plaid_tx(
            "tx_cloud_2",
            amount=149.00,
            tx_date="2026-03-03",
            name="CLOUDHOST PRO",
            orig_desc="CLOUDHOST PRO MONTHLY",
        ),
        _plaid_tx(
            "tx_cloud_manual",
            amount=149.00,
            tx_date="2026-03-04",
            name="CLOUDHOST PRO",
            orig_desc="CLOUDHOST PRO MONTHLY",
        ),
        _plaid_tx("tx_misc_4", amount=160.00, tx_date="2026-03-05", name="MISC STORE 4"),
        _plaid_tx("tx_misc_5", amount=170.00, tx_date="2026-03-06", name="MISC STORE 5"),
        _plaid_tx("tx_misc_6", amount=180.00, tx_date="2026-03-07", name="MISC STORE 6"),
        _plaid_tx("tx_misc_7", amount=190.00, tx_date="2026-03-08", name="MISC STORE 7"),
    ]

    plaid = FakePlaidClient(
        accounts_response={
            "item": {
                "item_id": "item_1",
                "institution_id": "ins_1",
                "consent_expiration_time": "2026-06-01T00:00:00Z",
            },
            "accounts": [
                {
                    "account_id": "acc_chk",
                    "name": "Primary Checking",
                    "mask": "4321",
                    "type": "depository",
                    "subtype": "checking",
                    "balances": {"current": 4500.00, "available": 4500.00, "iso_currency_code": "USD"},
                }
            ],
        },
        sync_pages=[
            {
                "added": txs,
                "modified": [],
                "removed": [],
                "next_cursor": "cur_1",
                "has_more": False,
            }
        ],
    )

    discord = FakeDiscordAdapter()
    dummy_llm = FakeLLMClient([])
    orch = HostAgentOrchestrator(
        admin_dsn=isolated_pg_db.admin_dsn,
        ro_dsn=isolated_pg_db.ro_dsn,
        vault_dir=vault_dir,
        method_dir=default_method_dir(),
        llm_client=dummy_llm,
        sandbox_runtime=LocalSubprocessRuntime(),
    )
    bot = FinanceDiscordBot(
        admin_dsn=isolated_pg_db.admin_dsn,
        ro_dsn=isolated_pg_db.ro_dsn,
        vault_dir=vault_dir,
        method_dir=default_method_dir(),
        channels=CHANNELS,
        discord=discord,
        orchestrator=orch,
    )

    # 1. Sync + pattern match + post inquiries (capped at 5 + overflow notice)
    sync_res = bot.sync_and_post_inquiries(plaid, item_id="item_1", institution_name="Test Bank")
    assert sync_res.sync_result.total_added == 8
    assert len(sync_res.pattern_result.classified) == 1
    assert sync_res.pattern_result.classified[0].pattern_id == "whole-foods"
    assert len(sync_res.posted_threads) == 5
    assert sync_res.overflow_count == 2
    assert sync_res.overflow_message is not None
    assert "2" in sync_res.overflow_message.content
    assert len(discord.threads_in(CHANNELS.inquiries_channel_id)) == 5
    assert len(discord.messages_in(CHANNELS.inquiries_channel_id)) == 1

    # Look up entry_ids for cloud transactions and the thread for tx_cloud_1
    with psycopg.connect(isolated_pg_db.admin_dsn, row_factory=dict_row) as conn:
        cloud_rows = conn.execute(
            """
            SELECT entry_id::text AS entry_id, plaid_transaction_id
            FROM ledger_entries
            WHERE plaid_transaction_id IN ('tx_cloud_1', 'tx_cloud_2', 'tx_cloud_manual')
            ORDER BY plaid_transaction_id ASC
            """
        ).fetchall()
        id_by_tx = {r["plaid_transaction_id"]: r["entry_id"] for r in cloud_rows}

        inq_row = conn.execute(
            """
            SELECT inquiry_id::text AS inquiry_id, discord_thread_id
            FROM inquiries
            WHERE entry_id = %s
            """,
            (id_by_tx["tx_cloud_1"],),
        ).fetchone()
        assert inq_row is not None
        assert inq_row["discord_thread_id"] is not None
        cloud_thread_id = str(inq_row["discord_thread_id"])
        cloud_inquiry_id = str(inq_row["inquiry_id"])

        # Mark tx_cloud_manual as a manual user override so we can verify rollback preserves it
        conn.execute(
            """
            UPDATE ledger_entries
            SET category = 'food/dining',
                classified_by = 'user',
                merchant_display = 'CloudHost Manual Override'
            WHERE entry_id = %s
            """,
            (id_by_tx["tx_cloud_manual"],),
        )
        conn.commit()

    # 2. User replies in #inquiries thread -> Annotation + classify + resolve inquiry + propose pattern
    llm_reply_1 = FakeLLMClient(
        [
            LLMResponse(
                tool_calls=(
                    ToolCall(
                        id="c1",
                        name="exec",
                        arguments={
                            "command": (
                                f'python3 method/_tools/ledger_mutate.py annotate '
                                f'--entry-id {id_by_tx["tx_cloud_1"]} '
                                f'--body "Monthly server hosting" '
                                f'--reason "User clarified CloudHost Pro"'
                            )
                        },
                    ),
                    ToolCall(
                        id="c2",
                        name="exec",
                        arguments={
                            "command": (
                                f'python3 method/_tools/ledger_mutate.py resolve-inquiry '
                                f'--inquiry-id {cloud_inquiry_id} '
                                f'--reason "User answered inquiry"'
                            )
                        },
                    ),
                )
            ),
            LLMResponse(
                content=(
                    "Annotated CloudHost Pro and resolved this Inquiry. "
                    "I see 3 matching entries — want me to create Recognition Pattern `cloudhost-pro` "
                    "under `utilities/internet` and bulk-reclassify?"
                )
            ),
        ]
    )
    bot_turn1 = FinanceDiscordBot(
        admin_dsn=isolated_pg_db.admin_dsn,
        ro_dsn=isolated_pg_db.ro_dsn,
        vault_dir=vault_dir,
        method_dir=default_method_dir(),
        channels=CHANNELS,
        discord=discord,
        orchestrator=HostAgentOrchestrator(
            admin_dsn=isolated_pg_db.admin_dsn,
            ro_dsn=isolated_pg_db.ro_dsn,
            vault_dir=vault_dir,
            method_dir=default_method_dir(),
            llm_client=llm_reply_1,
            sandbox_runtime=LocalSubprocessRuntime(),
        ),
    )
    res1 = bot_turn1.handle_inquiry_reply(cloud_thread_id, "That's my CloudHost server bill.")
    assert res1.commit_outcome.committed is True
    assert "cloudhost-pro" in res1.reply_text

    # 3. User confirms pattern creation -> writes patterns/cloudhost-pro.md + bulk-reclassify
    pattern_content = (
        "---\n"
        "id: cloudhost-pro\n"
        "category: utilities/internet\n"
        "merchant_display: CloudHost Pro\n"
        "priority: 5\n"
        "status: active\n"
        "match:\n"
        "  original_description:\n"
        "    contains: CLOUDHOST PRO\n"
        "---\n"
        "Confirmed by user in #inquiries.\n"
    )
    entry_ids_csv = ",".join(
        [id_by_tx["tx_cloud_1"], id_by_tx["tx_cloud_2"], id_by_tx["tx_cloud_manual"]]
    )
    llm_reply_2 = FakeLLMClient(
        [
            LLMResponse(
                tool_calls=(
                    ToolCall(
                        id="c3",
                        name="exec",
                        arguments={
                            "command": (
                                "python3 -c \"from pathlib import Path; "
                                f"Path('patterns/cloudhost-pro.md').write_text({pattern_content!r})\""
                            )
                        },
                    ),
                    ToolCall(
                        id="c4",
                        name="exec",
                        arguments={
                            "command": (
                                f'python3 method/_tools/ledger_mutate.py bulk-reclassify '
                                f'--category utilities/internet '
                                f'--merchant-display "CloudHost Pro" '
                                f'--classified-by pattern '
                                f'--pattern-ref cloudhost-pro '
                                f'--entry-ids {entry_ids_csv} '
                                f'--reason "User confirmed cloudhost-pro pattern backfill"'
                            )
                        },
                    ),
                )
            ),
            LLMResponse(content="Created Recognition Pattern `cloudhost-pro` and backfilled matches."),
        ]
    )
    bot_turn2 = FinanceDiscordBot(
        admin_dsn=isolated_pg_db.admin_dsn,
        ro_dsn=isolated_pg_db.ro_dsn,
        vault_dir=vault_dir,
        method_dir=default_method_dir(),
        channels=CHANNELS,
        discord=discord,
        orchestrator=HostAgentOrchestrator(
            admin_dsn=isolated_pg_db.admin_dsn,
            ro_dsn=isolated_pg_db.ro_dsn,
            vault_dir=vault_dir,
            method_dir=default_method_dir(),
            llm_client=llm_reply_2,
            sandbox_runtime=LocalSubprocessRuntime(),
        ),
    )
    res2 = bot_turn2.handle_inquiry_reply(cloud_thread_id, "Yes, create it and backfill!")
    assert res2.commit_outcome.committed is True
    assert (vault_dir / "patterns" / "cloudhost-pro.md").is_file()

    # Verify bulk-reclassify classified tx_cloud_1 & tx_cloud_2 as pattern, preserved tx_cloud_manual as user
    with psycopg.connect(isolated_pg_db.admin_dsn, row_factory=dict_row) as conn:
        rows = {
            r["plaid_transaction_id"]: r
            for r in conn.execute(
                """
                SELECT plaid_transaction_id, category, classified_by, pattern_ref
                FROM ledger_entries
                WHERE plaid_transaction_id IN ('tx_cloud_1', 'tx_cloud_2', 'tx_cloud_manual')
                """
            ).fetchall()
        }
        assert rows["tx_cloud_1"]["category"] == "utilities/internet"
        assert rows["tx_cloud_1"]["classified_by"] == "pattern"
        assert rows["tx_cloud_2"]["category"] == "utilities/internet"
        assert rows["tx_cloud_2"]["classified_by"] == "pattern"
        assert rows["tx_cloud_manual"]["category"] == "food/dining"
        assert rows["tx_cloud_manual"]["classified_by"] == "user"

    # 4. Rollback pattern in #chat -> disables pattern file & reverts pattern-classified rows, preserving manual override
    disabled_content = pattern_content.replace("status: active", "status: disabled")
    llm_rollback = FakeLLMClient(
        [
            LLMResponse(
                tool_calls=(
                    ToolCall(
                        id="c5",
                        name="exec",
                        arguments={
                            "command": (
                                "python3 method/_tools/ledger_mutate.py rollback-pattern "
                                '--pattern-ref cloudhost-pro --dry-run --reason "Preview rollback"'
                            )
                        },
                    ),
                    ToolCall(
                        id="c6",
                        name="exec",
                        arguments={
                            "command": (
                                "python3 -c \"from pathlib import Path; "
                                f"Path('patterns/cloudhost-pro.md').write_text({disabled_content!r})\""
                            )
                        },
                    ),
                    ToolCall(
                        id="c7",
                        name="exec",
                        arguments={
                            "command": (
                                "python3 method/_tools/ledger_mutate.py rollback-pattern "
                                '--pattern-ref cloudhost-pro --reason "User confirmed rollback"'
                            )
                        },
                    ),
                )
            ),
            LLMResponse(content="Rolled back `cloudhost-pro` and preserved manual user overrides."),
        ]
    )
    bot_rollback = FinanceDiscordBot(
        admin_dsn=isolated_pg_db.admin_dsn,
        ro_dsn=isolated_pg_db.ro_dsn,
        vault_dir=vault_dir,
        method_dir=default_method_dir(),
        channels=CHANNELS,
        discord=discord,
        orchestrator=HostAgentOrchestrator(
            admin_dsn=isolated_pg_db.admin_dsn,
            ro_dsn=isolated_pg_db.ro_dsn,
            vault_dir=vault_dir,
            method_dir=default_method_dir(),
            llm_client=llm_rollback,
            sandbox_runtime=LocalSubprocessRuntime(),
        ),
    )
    rb_out = bot_rollback.handle_chat_message("Rollback cloudhost-pro now, confirmed.")
    assert rb_out.turn_result.commit_outcome.committed is True
    assert "status: disabled" in (vault_dir / "patterns" / "cloudhost-pro.md").read_text(encoding="utf-8")

    with psycopg.connect(isolated_pg_db.admin_dsn, row_factory=dict_row) as conn:
        rows = {
            r["plaid_transaction_id"]: r
            for r in conn.execute(
                """
                SELECT plaid_transaction_id, category, classified_by, pattern_ref
                FROM ledger_entries
                WHERE plaid_transaction_id IN ('tx_cloud_1', 'tx_cloud_2', 'tx_cloud_manual')
                """
            ).fetchall()
        }
        # Reverted back to Plaid fallback (not pattern)
        assert rows["tx_cloud_1"]["classified_by"] != "pattern"
        assert rows["tx_cloud_1"]["pattern_ref"] is None
        assert rows["tx_cloud_2"]["classified_by"] != "pattern"
        assert rows["tx_cloud_2"]["pattern_ref"] is None
        # Manual override untouched!
        assert rows["tx_cloud_manual"]["category"] == "food/dining"
        assert rows["tx_cloud_manual"]["classified_by"] == "user"


def test_e2e_tier3_conflict_opens_vault_conflicts_thread_and_records_resolution(
    isolated_pg_db: IsolatedDatabase,
    tmp_path: Path,
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    vault_dir = tmp_path / "vault"
    init_vault(vault_dir)
    discord = FakeDiscordAdapter()

    def conflict_script(messages: list[LLMMessage], call_idx: int) -> LLMResponse:
        if call_idx == 0:
            # Concurrent live edit to budget/README.md
            (vault_dir / "budget" / "README.md").write_text(
                "# Live Budget Notes\nLive note line.\n",
                encoding="utf-8",
            )
            with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
                with conn.transaction():
                    conn.execute("UPDATE vault_state SET rev = rev + 1 WHERE id = 1")
            return LLMResponse(
                tool_calls=(
                    ToolCall(
                        id="c_conf",
                        name="exec",
                        arguments={
                            "command": (
                                "python3 -c \"from pathlib import Path; "
                                "Path('budget/README.md').write_text('# Proposed Budget Notes\\nAgent note line.\\n')\""
                            )
                        },
                    ),
                )
            )
        return LLMResponse(content="Attempted README update.")

    bot = FinanceDiscordBot(
        admin_dsn=isolated_pg_db.admin_dsn,
        ro_dsn=isolated_pg_db.ro_dsn,
        vault_dir=vault_dir,
        method_dir=default_method_dir(),
        channels=CHANNELS,
        discord=discord,
        orchestrator=HostAgentOrchestrator(
            admin_dsn=isolated_pg_db.admin_dsn,
            ro_dsn=isolated_pg_db.ro_dsn,
            vault_dir=vault_dir,
            method_dir=default_method_dir(),
            llm_client=FakeLLMClient(conflict_script),
            sandbox_runtime=LocalSubprocessRuntime(),
        ),
    )

    chat_res = bot.handle_chat_message("Update my budget README notes.")
    assert chat_res.turn_result.commit_outcome.tier == "tier-3"
    assert chat_res.conflict_thread is not None

    # Verify #vault-conflicts thread was created with unified diff
    conflict_threads = discord.threads_in(CHANNELS.vault_conflicts_channel_id)
    assert len(conflict_threads) == 1
    cthread = conflict_threads[0]
    assert "budget/README.md" in cthread.title
    assert "Live note line." in cthread.initial_content
    assert "Agent note line." in cthread.initial_content

    # Verify DB proposal links to discord_thread_id
    with psycopg.connect(isolated_pg_db.admin_dsn, row_factory=dict_row) as conn:
        prop = conn.execute(
            "SELECT proposal_id::text AS proposal_id, discord_thread_id, status FROM vault_conflict_proposals"
        ).fetchone()
        assert prop is not None
        assert prop["discord_thread_id"] == cthread.thread_id
        assert prop["status"] == "open"

    # User resolves conflict via "apply-proposed"
    resolution = bot.handle_conflict_reply(cthread.thread_id, "apply-proposed")
    assert resolution.status == "applied_proposed"
    assert "Agent note line." in (vault_dir / "budget" / "README.md").read_text(encoding="utf-8")

    with psycopg.connect(isolated_pg_db.admin_dsn, row_factory=dict_row) as conn:
        prop_after = conn.execute(
            "SELECT status, resolved_at FROM vault_conflict_proposals WHERE proposal_id = %s",
            (prop["proposal_id"],),
        ).fetchone()
        assert prop_after is not None
        assert prop_after["status"] == "applied_proposed"
        assert prop_after["resolved_at"] is not None

    assert len(discord.replies_in(cthread.thread_id)) == 1


def test_e2e_weekly_and_monthly_digests_and_cli(
    isolated_pg_db: IsolatedDatabase,
    tmp_path: Path,
    capsys: Any,
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    vault_dir = tmp_path / "vault"
    init_vault(vault_dir)
    _seed_existing_pattern(vault_dir)  # Will appear as stale (0 matches in 180d)

    # Seed Plaid item, sync run, linked account, income, expenses, flags, and an open inquiry
    with psycopg.connect(isolated_pg_db.admin_dsn, row_factory=dict_row) as conn:
        with conn.transaction():
            conn.execute(
                """
                INSERT INTO plaid_items (
                    item_id, institution_name, consent_expiration_time,
                    last_successful_update, status
                )
                VALUES ('item_bank', 'Primary Bank', %s, %s, 'active')
                """,
                (
                    datetime(2026, 4, 15, tzinfo=timezone.utc),
                    datetime(2026, 3, 20, 12, 0, tzinfo=timezone.utc),
                ),
            )
            conn.execute(
                """
                INSERT INTO sync_runs (item_id, status, added_count, finished_at)
                VALUES ('item_bank', 'succeeded', 4, now())
                """
            )
            conn.execute(
                """
                INSERT INTO linked_accounts (linked_account_id, item_id, name, mask, type, subtype)
                VALUES ('acc_1', 'item_bank', 'Checking', '9999', 'depository', 'checking')
                """
            )
            # Income (-5000)
            conn.execute(
                """
                INSERT INTO ledger_entries (
                    plaid_transaction_id, linked_account_id, status, amount, date,
                    merchant_name, plaid_name
                )
                VALUES ('tx_inc', 'acc_1', 'posted', -5000.00, '2026-03-01', 'ACME PAYROLL', 'PAYROLL')
                """
            )
            # Fixed rent (1800)
            conn.execute(
                """
                INSERT INTO ledger_entries (
                    plaid_transaction_id, linked_account_id, status, amount, date,
                    merchant_name, category, classified_by
                )
                VALUES ('tx_rent', 'acc_1', 'posted', 1800.00, '2026-03-02', 'LANDLORD', 'housing/rent', 'user')
                """
            )
            # Variable dining (250) + active cancel-subscription flag
            sub_row = conn.execute(
                """
                INSERT INTO ledger_entries (
                    plaid_transaction_id, linked_account_id, status, amount, date,
                    merchant_name, category, classified_by
                )
                VALUES ('tx_sub', 'acc_1', 'posted', 25.00, '2026-03-10', 'OLD STREAMING', 'lifestyle/subscriptions', 'user')
                RETURNING entry_id::text AS entry_id
                """
            ).fetchone()
            assert sub_row is not None
            conn.execute(
                """
                INSERT INTO entry_flags (entry_id, flag_type, status, reason)
                VALUES (%s, 'cancel-subscription', 'active', 'No longer watching')
                """,
                (sub_row["entry_id"],),
            )
            # Open inquiry
            inq_entry = conn.execute(
                """
                INSERT INTO ledger_entries (
                    plaid_transaction_id, linked_account_id, status, amount, date,
                    merchant_name
                )
                VALUES ('tx_q', 'acc_1', 'posted', 140.00, '2026-03-12', 'MYSTERY SHOP')
                RETURNING entry_id::text AS entry_id
                """
            ).fetchone()
            assert inq_entry is not None
            conn.execute(
                """
                INSERT INTO inquiries (entry_id, kind, reason, status)
                VALUES (%s, 'unmatched_posted_transaction', 'Mystery charge', 'open')
                """,
                (inq_entry["entry_id"],),
            )

    discord = FakeDiscordAdapter()
    bot = FinanceDiscordBot(
        admin_dsn=isolated_pg_db.admin_dsn,
        ro_dsn=isolated_pg_db.ro_dsn,
        vault_dir=vault_dir,
        method_dir=default_method_dir(),
        channels=CHANNELS,
        discord=discord,
        orchestrator=HostAgentOrchestrator(
            admin_dsn=isolated_pg_db.admin_dsn,
            ro_dsn=isolated_pg_db.ro_dsn,
            vault_dir=vault_dir,
            method_dir=default_method_dir(),
            llm_client=FakeLLMClient([]),
            sandbox_runtime=LocalSubprocessRuntime(),
        ),
    )

    weekly = bot.post_weekly_digest(as_of=date(2026, 3, 20))
    assert weekly.channel_id == CHANNELS.digests_channel_id
    assert "Weekly Snapshot" in weekly.content
    assert "Core Budget Spend" in weekly.content
    assert "Open Inquiries" in weekly.content
    assert "cancel-subscription" in weekly.content or "OLD STREAMING" in weekly.content
    assert "Primary Bank" in weekly.content

    monthly = bot.post_monthly_digest(year=2026, month=3, as_of=date(2026, 3, 31))
    assert monthly.channel_id == CHANNELS.digests_channel_id
    assert "Monthly Close-Out" in monthly.content
    assert "Net Income" in monthly.content
    assert "Core Budget Spend" in monthly.content
    assert "Actual Total Cashflow" in monthly.content
    assert "Surplus Allocations" in monthly.content
    assert "Sinking-Fund Rollover Balances" in monthly.content
    assert "whole-foods" in monthly.content  # stale pattern warning

    # Verify CLI digest subcommand
    rc = cli_main(
        [
            "digest",
            "weekly",
            "--database-url",
            isolated_pg_db.admin_dsn,
            "--vault-dir",
            str(vault_dir),
            "--as-of",
            "2026-03-20",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "Weekly Snapshot" in out


def test_e2e_chat_thread_branching_and_stateless_followup(
    isolated_pg_db: IsolatedDatabase,
    tmp_path: Path,
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    vault_dir = tmp_path / "vault"
    init_vault(vault_dir)
    discord = FakeDiscordAdapter()

    bot_1 = FinanceDiscordBot(
        admin_dsn=isolated_pg_db.admin_dsn,
        ro_dsn=isolated_pg_db.ro_dsn,
        vault_dir=vault_dir,
        method_dir=default_method_dir(),
        channels=CHANNELS,
        discord=discord,
        orchestrator=HostAgentOrchestrator(
            admin_dsn=isolated_pg_db.admin_dsn,
            ro_dsn=isolated_pg_db.ro_dsn,
            vault_dir=vault_dir,
            method_dir=default_method_dir(),
            llm_client=FakeLLMClient([LLMResponse(content="Let's dive into your dining spend.")]),
            sandbox_runtime=LocalSubprocessRuntime(),
        ),
    )

    first = bot_1.handle_chat_message(
        "Let's do a deep dive on dining spend",
        branch_thread=True,
    )
    assert first.thread is not None
    assert first.thread.channel_id == CHANNELS.chat_channel_id
    thread_id = first.thread.thread_id

    # Brand-new bot + orchestrator instance resumes the exact same thread from Postgres
    seen_history: list[str] = []

    def followup_script(messages: list[LLMMessage], call_idx: int) -> LLMResponse:
        seen_history.extend(m.content or "" for m in messages)
        return LLMResponse(content="Here is the follow-up breakdown.")

    bot_2 = FinanceDiscordBot(
        admin_dsn=isolated_pg_db.admin_dsn,
        ro_dsn=isolated_pg_db.ro_dsn,
        vault_dir=vault_dir,
        method_dir=default_method_dir(),
        channels=CHANNELS,
        discord=discord,
        orchestrator=HostAgentOrchestrator(
            admin_dsn=isolated_pg_db.admin_dsn,
            ro_dsn=isolated_pg_db.ro_dsn,
            vault_dir=vault_dir,
            method_dir=default_method_dir(),
            llm_client=FakeLLMClient(followup_script),
            sandbox_runtime=LocalSubprocessRuntime(),
        ),
    )

    second = bot_2.handle_chat_message("Compare to last month", thread_id=thread_id)
    assert second.turn_result.session_id == first.turn_result.session_id
    assert any("deep dive on dining spend" in text for text in seen_history)
    assert len(discord.replies_in(thread_id)) == 2  # initial reply + follow-up reply


def test_e2e_conflict_keep_live_and_edit_manually_resolutions(
    isolated_pg_db: IsolatedDatabase,
    tmp_path: Path,
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    vault_dir = tmp_path / "vault"
    init_vault(vault_dir)
    discord = FakeDiscordAdapter()

    # Seed two open Tier 3 conflict proposals directly and resolve via dispatch_incoming_message
    with psycopg.connect(isolated_pg_db.admin_dsn, row_factory=dict_row) as conn:
        with conn.transaction():
            p1 = conn.execute(
                """
                INSERT INTO vault_conflict_proposals (
                    run_id, base_rev, live_rev, file_path, reason, diff_text, proposed_content, status
                )
                VALUES ('run-1', 0, 1, 'budget/README.md', 'conflict 1', 'diff1', '# Proposed 1\n', 'open')
                RETURNING proposal_id::text AS proposal_id
                """
            ).fetchone()
            p2 = conn.execute(
                """
                INSERT INTO vault_conflict_proposals (
                    run_id, base_rev, live_rev, file_path, reason, diff_text, proposed_content, status
                )
                VALUES ('run-2', 0, 1, 'budget/README.md', 'conflict 2', 'diff2', '# Proposed 2\n', 'open')
                RETURNING proposal_id::text AS proposal_id
                """
            ).fetchone()
            assert p1 is not None and p2 is not None

    bot = FinanceDiscordBot(
        admin_dsn=isolated_pg_db.admin_dsn,
        ro_dsn=isolated_pg_db.ro_dsn,
        vault_dir=vault_dir,
        method_dir=default_method_dir(),
        channels=CHANNELS,
        discord=discord,
        orchestrator=HostAgentOrchestrator(
            admin_dsn=isolated_pg_db.admin_dsn,
            ro_dsn=isolated_pg_db.ro_dsn,
            vault_dir=vault_dir,
            method_dir=default_method_dir(),
            llm_client=FakeLLMClient([]),
            sandbox_runtime=LocalSubprocessRuntime(),
        ),
    )

    threads = bot.post_pending_conflict_threads()
    assert len(threads) == 2

    res_keep = bot.dispatch_incoming_message(
        CHANNELS.vault_conflicts_channel_id,
        "keep-live",
        thread_id=threads[0].thread_id,
    )
    assert res_keep.status == "kept_live"

    res_merge = bot.dispatch_incoming_message(
        CHANNELS.vault_conflicts_channel_id,
        "edit-manually\n```markdown\n# Merged Budget Notes\nCombined both lines.\n```",
        thread_id=threads[1].thread_id,
    )
    assert res_merge.status == "edited_manually"
    assert "Combined both lines." in (vault_dir / "budget" / "README.md").read_text(encoding="utf-8")

