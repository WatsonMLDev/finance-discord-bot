"""TDD tests for stateless HostAgentOrchestrator and Postgres session persistence."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row

from finance_bot.agent import AgentSessionStore, HostAgentOrchestrator
from finance_bot.config import default_method_dir
from finance_bot.db.migrations import apply_migrations
from finance_bot.llm import FakeLLMClient, LLMMessage, LLMResponse, ToolCall
from finance_bot.sandbox import LocalSubprocessRuntime
from finance_bot.vault.init import init_vault
from tests.conftest import IsolatedDatabase


def _seed_account_and_entry(
    admin_dsn: str,
    *,
    plaid_tx_id: str = "tx_coffee_1",
    amount: str = "18.50",
    merchant: str = "BLUE BOTTLE COFFEE",
) -> str:
    with psycopg.connect(admin_dsn, row_factory=dict_row) as conn:
        with conn.transaction():
            conn.execute(
                """
                INSERT INTO plaid_items (item_id, institution_name, status)
                VALUES ('item_1', 'Test Bank', 'active')
                ON CONFLICT (item_id) DO NOTHING
                """
            )
            conn.execute(
                """
                INSERT INTO linked_accounts (linked_account_id, item_id, name, mask, type, subtype)
                VALUES ('acc_1', 'item_1', 'Checking', '1234', 'depository', 'checking')
                ON CONFLICT (linked_account_id) DO NOTHING
                """
            )
            row = conn.execute(
                """
                INSERT INTO ledger_entries (
                    plaid_transaction_id, linked_account_id, status,
                    amount, iso_currency_code, date,
                    original_description, plaid_name, merchant_name,
                    personal_finance_category_primary, personal_finance_category_detailed,
                    personal_finance_category_confidence
                )
                VALUES (%s, 'acc_1', 'posted', %s, 'USD', %s, %s, %s, %s,
                        'FOOD_AND_DRINK', 'FOOD_AND_DRINK_COFFEE', 'LOW')
                RETURNING entry_id::text AS entry_id
                """,
                (plaid_tx_id, amount, date(2026, 3, 15), merchant, merchant, merchant),
            ).fetchone()
            assert row is not None
            return str(row["entry_id"])


def test_stateless_orchestrator_persists_turns_and_commits_across_fresh_instances(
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
    entry_id = _seed_account_and_entry(isolated_pg_db.admin_dsn)

    store = AgentSessionStore(isolated_pg_db.admin_dsn)
    session = store.create_session(
        stage="inquiry",
        discord_channel_id="ch_inq",
        discord_thread_id="th_inq_1",
    )

    # Turn 1: annotate + classify via UDS CLI inside sandbox
    llm_turn1 = FakeLLMClient(
        [
            LLMResponse(
                tool_calls=(
                    ToolCall(
                        id="tc_1",
                        name="exec",
                        arguments={
                            "command": (
                                f'python3 method/_tools/ledger_mutate.py annotate '
                                f'--entry-id {entry_id} --body "Team coffee beans" '
                                f'--reason "User clarified coffee purchase"'
                            )
                        },
                    ),
                    ToolCall(
                        id="tc_2",
                        name="exec",
                        arguments={
                            "command": (
                                f'python3 method/_tools/ledger_mutate.py classify '
                                f'--entry-id {entry_id} --category food/dining '
                                f'--merchant-display "Blue Bottle Coffee" '
                                f'--classified-by user --reason "User clarified coffee"'
                            )
                        },
                    ),
                )
            ),
            LLMResponse(content="Got it! Annotated and classified as food/dining."),
        ]
    )

    orch_1 = HostAgentOrchestrator(
        admin_dsn=isolated_pg_db.admin_dsn,
        ro_dsn=isolated_pg_db.ro_dsn,
        vault_dir=vault_dir,
        method_dir=default_method_dir(),
        llm_client=llm_turn1,
        sandbox_runtime=LocalSubprocessRuntime(),
    )

    res1 = orch_1.run_turn(
        session_id=session.session_id,
        user_message="That was Blue Bottle coffee beans, put it in food/dining.",
        ledger_context={"entry_id": entry_id},
    )

    assert res1.commit_outcome.committed is True
    assert res1.commit_outcome.intents_applied == 2
    assert "food/dining" in res1.reply_text
    assert len(res1.tool_transcript) == 2

    # Verify DB mutations were committed atomically
    with psycopg.connect(isolated_pg_db.admin_dsn, row_factory=dict_row) as conn:
        entry = conn.execute(
            "SELECT category, merchant_display, classified_by FROM ledger_entries WHERE entry_id = %s",
            (entry_id,),
        ).fetchone()
        assert entry is not None
        assert entry["category"] == "food/dining"
        assert entry["merchant_display"] == "Blue Bottle Coffee"
        assert entry["classified_by"] == "user"

        anns = conn.execute(
            "SELECT body FROM entry_annotations WHERE entry_id = %s",
            (entry_id,),
        ).fetchall()
        assert [a["body"] for a in anns] == ["Team coffee beans"]

    # Turn 2: BRAND-NEW orchestrator instance (zero in-memory state!)
    seen_messages: list[LLMMessage] = []

    def turn2_script(messages: list[LLMMessage], call_idx: int) -> LLMResponse:
        if call_idx == 0:
            seen_messages.extend(messages)
            return LLMResponse(content="Yes, I remember we classified Blue Bottle as food/dining.")
        return LLMResponse(content="done")

    orch_2 = HostAgentOrchestrator(
        admin_dsn=isolated_pg_db.admin_dsn,
        ro_dsn=isolated_pg_db.ro_dsn,
        vault_dir=vault_dir,
        method_dir=default_method_dir(),
        llm_client=FakeLLMClient(turn2_script),
        sandbox_runtime=LocalSubprocessRuntime(),
    )
    res2 = orch_2.run_turn(
        session_id=session.session_id,
        user_message="Which category did we pick just now?",
    )

    assert "food/dining" in res2.reply_text
    # Confirm Turn 2 loaded Turn 1's user + assistant history from Postgres
    history_texts = [m.content or "" for m in seen_messages]
    assert any("Blue Bottle coffee beans" in t for t in history_texts)
    assert any("Annotated and classified as food/dining" in t for t in history_texts)

    # Confirm all turns are persisted in Postgres
    turns = store.load_turns(session.session_id)
    assert len(turns) == 4  # user1, assistant1, user2, assistant2
    assert [t.role for t in turns] == ["user", "assistant", "user", "assistant"]


def test_orchestrator_parks_tier3_conflict_and_discards_write_intents(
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
    entry_id = _seed_account_and_entry(isolated_pg_db.admin_dsn)

    store = AgentSessionStore(isolated_pg_db.admin_dsn)
    session = store.create_session(stage="chat", discord_channel_id="ch_chat")

    # Script an LLM tool call that mutates budget/README.md AND stages a DB classify intent,
    # while a concurrent live edit contradicts budget/README.md before commit.
    def conflict_script(messages: list[LLMMessage], call_idx: int) -> LLMResponse:
        if call_idx == 0:
            # Simulate concurrent external edit to live Vault during the turn
            readme = vault_dir / "budget" / "README.md"
            readme.write_text("# Concurrent Live Edit\nConflicting live line.\n", encoding="utf-8")
            with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
                with conn.transaction():
                    conn.execute("UPDATE vault_state SET rev = rev + 1 WHERE id = 1")

            return LLMResponse(
                tool_calls=(
                    ToolCall(
                        id="tc_edit",
                        name="exec",
                        arguments={
                            "command": (
                                "python3 -c \"from pathlib import Path; "
                                "Path('budget/README.md').write_text('# Agent Proposed Edit\\nConflicting agent line.\\n')\""
                            )
                        },
                    ),
                    ToolCall(
                        id="tc_mut",
                        name="exec",
                        arguments={
                            "command": (
                                f'python3 method/_tools/ledger_mutate.py classify '
                                f'--entry-id {entry_id} --category food/dining '
                                f'--classified-by user --reason "Should roll back on Tier 3"'
                            )
                        },
                    ),
                )
            )
        return LLMResponse(content="Updated README and classified entry.")

    orch = HostAgentOrchestrator(
        admin_dsn=isolated_pg_db.admin_dsn,
        ro_dsn=isolated_pg_db.ro_dsn,
        vault_dir=vault_dir,
        method_dir=default_method_dir(),
        llm_client=FakeLLMClient(conflict_script),
        sandbox_runtime=LocalSubprocessRuntime(),
    )

    res = orch.run_turn(
        session_id=session.session_id,
        user_message="Update README and classify entry",
    )

    assert res.commit_outcome.tier == "tier-3"
    assert res.commit_outcome.committed is False
    assert res.commit_outcome.proposal_id is not None

    # Zero split-brain: DB entry must NOT have been classified!
    with psycopg.connect(isolated_pg_db.admin_dsn, row_factory=dict_row) as conn:
        entry = conn.execute(
            "SELECT category, classified_by FROM ledger_entries WHERE entry_id = %s",
            (entry_id,),
        ).fetchone()
        assert entry is not None
        assert entry["category"] is None
        assert entry["classified_by"] is None

    updated_session = store.get_session(session.session_id)
    assert updated_session is not None
    assert updated_session.status == "parked"
    assert updated_session.proposal_id == res.commit_outcome.proposal_id


def test_orchestrator_docker_dood_stages_workspace_socket_and_method_inside_run_dir(
    isolated_pg_db: IsolatedDatabase,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from finance_bot.sandbox.runtime import DockerSandboxRuntime

    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    vault_dir = tmp_path / "vault"
    init_vault(vault_dir)

    run_dir = tmp_path / "r"
    monkeypatch.setenv("FINANCE_RUN_DIR", str(run_dir))
    monkeypatch.delenv("FINANCE_HOST_METHOD_DIR", raising=False)

    captured: list[dict[str, Path | None]] = []

    class _SpyDockerRuntime(DockerSandboxRuntime):
        def __init__(self) -> None:
            super().__init__(image="python:3.12-slim", oci_runtime="runc")

        def open_session(
            self,
            workspace_dir: Path,
            uds_socket_path: Path,
            *,
            method_dir: Path | None = None,
        ):
            captured.append(
                {
                    "workspace_dir": Path(workspace_dir).resolve(),
                    "uds_socket_path": Path(uds_socket_path).resolve(),
                    "method_dir": Path(method_dir).resolve() if method_dir is not None else None,
                    "method_agents_exists": (Path(workspace_dir) / "method" / "AGENTS.md").is_file(),
                }
            )
            return LocalSubprocessRuntime().open_session(
                workspace_dir,
                uds_socket_path,
                method_dir=method_dir,
            )

    store = AgentSessionStore(isolated_pg_db.admin_dsn)
    session = store.create_session(stage="chat")

    orch = HostAgentOrchestrator(
        admin_dsn=isolated_pg_db.admin_dsn,
        ro_dsn=isolated_pg_db.ro_dsn,
        vault_dir=vault_dir,
        method_dir=default_method_dir(),
        llm_client=FakeLLMClient([LLMResponse(content="Done.")]),
        sandbox_runtime=_SpyDockerRuntime(),
        auto_git_commit=False,
    )
    orch.run_turn(session_id=session.session_id, user_message="Hello")

    assert len(captured) == 1
    call = captured[0]
    assert call["workspace_dir"].is_relative_to(run_dir.resolve())
    assert call["uds_socket_path"].is_relative_to(run_dir.resolve())
    assert call["method_agents_exists"] is True
    assert call["method_dir"] == call["workspace_dir"] / "method"

    # When FINANCE_HOST_METHOD_DIR is explicitly set, mount that host path directly
    host_method = tmp_path / "host-method"
    host_method.mkdir()
    monkeypatch.setenv("FINANCE_HOST_METHOD_DIR", str(host_method))

    orch2 = HostAgentOrchestrator(
        admin_dsn=isolated_pg_db.admin_dsn,
        ro_dsn=isolated_pg_db.ro_dsn,
        vault_dir=vault_dir,
        method_dir=default_method_dir(),
        llm_client=FakeLLMClient([LLMResponse(content="Done 2.")]),
        sandbox_runtime=_SpyDockerRuntime(),
        auto_git_commit=False,
    )
    orch2.run_turn(session_id=session.session_id, user_message="Hello 2")
    assert len(captured) == 2
    assert captured[1]["method_dir"] == host_method.resolve()

