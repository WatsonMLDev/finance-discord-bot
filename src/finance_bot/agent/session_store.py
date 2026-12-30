"""Postgres persistence for stateless host LLM agent sessions and turns."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


@dataclass(frozen=True)
class AgentSession:
    session_id: str
    stage: str
    discord_channel_id: str | None
    discord_thread_id: str | None
    inquiry_id: str | None
    proposal_id: str | None
    status: str
    metadata: dict[str, Any]
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class AgentTurn:
    turn_id: str
    session_id: str
    turn_index: int
    role: str
    content: str | None
    tool_calls: list[dict[str, Any]] | None
    tool_results: list[dict[str, Any]] | None
    vault_base_rev: int | None
    vault_committed_rev: int | None
    created_at: datetime


def _row_to_session(row: dict[str, Any]) -> AgentSession:
    return AgentSession(
        session_id=str(row["session_id"]),
        stage=str(row["stage"]),
        discord_channel_id=row["discord_channel_id"],
        discord_thread_id=row["discord_thread_id"],
        inquiry_id=str(row["inquiry_id"]) if row["inquiry_id"] is not None else None,
        proposal_id=str(row["proposal_id"]) if row["proposal_id"] is not None else None,
        status=str(row["status"]),
        metadata=dict(row["metadata"] or {}),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_turn(row: dict[str, Any]) -> AgentTurn:
    return AgentTurn(
        turn_id=str(row["turn_id"]),
        session_id=str(row["session_id"]),
        turn_index=int(row["turn_index"]),
        role=str(row["role"]),
        content=row["content"],
        tool_calls=list(row["tool_calls"]) if row["tool_calls"] is not None else None,
        tool_results=list(row["tool_results"]) if row["tool_results"] is not None else None,
        vault_base_rev=int(row["vault_base_rev"]) if row["vault_base_rev"] is not None else None,
        vault_committed_rev=(
            int(row["vault_committed_rev"]) if row["vault_committed_rev"] is not None else None
        ),
        created_at=row["created_at"],
    )


class AgentSessionStore:
    """Stateless Postgres repository for agent_sessions and agent_turns."""

    def __init__(self, admin_dsn: str) -> None:
        self.admin_dsn = admin_dsn

    def create_session(
        self,
        *,
        stage: str,
        discord_channel_id: str | None = None,
        discord_thread_id: str | None = None,
        inquiry_id: str | None = None,
        proposal_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> AgentSession:
        with psycopg.connect(self.admin_dsn, row_factory=dict_row) as conn:
            with conn.transaction():
                row = conn.execute(
                    """
                    INSERT INTO agent_sessions (
                        stage, discord_channel_id, discord_thread_id,
                        inquiry_id, proposal_id, status, metadata
                    )
                    VALUES (%s, %s, %s, %s, %s, 'active', %s)
                    RETURNING *
                    """,
                    (
                        stage,
                        discord_channel_id,
                        discord_thread_id,
                        inquiry_id,
                        proposal_id,
                        Jsonb(metadata or {}),
                    ),
                ).fetchone()
                assert row is not None
                return _row_to_session(row)

    def get_session(self, session_id: str) -> AgentSession | None:
        with psycopg.connect(self.admin_dsn, row_factory=dict_row) as conn:
            row = conn.execute(
                "SELECT * FROM agent_sessions WHERE session_id = %s",
                (session_id,),
            ).fetchone()
            return _row_to_session(row) if row is not None else None

    def find_session_by_thread(self, discord_thread_id: str) -> AgentSession | None:
        with psycopg.connect(self.admin_dsn, row_factory=dict_row) as conn:
            row = conn.execute(
                """
                SELECT * FROM agent_sessions
                WHERE discord_thread_id = %s
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (discord_thread_id,),
            ).fetchone()
            return _row_to_session(row) if row is not None else None

    def find_active_channel_session(
        self,
        discord_channel_id: str,
        *,
        stage: str = "chat",
    ) -> AgentSession | None:
        with psycopg.connect(self.admin_dsn, row_factory=dict_row) as conn:
            row = conn.execute(
                """
                SELECT * FROM agent_sessions
                WHERE discord_channel_id = %s
                  AND discord_thread_id IS NULL
                  AND stage = %s
                  AND status = 'active'
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (discord_channel_id, stage),
            ).fetchone()
            return _row_to_session(row) if row is not None else None

    def find_session_by_inquiry(self, inquiry_id: str) -> AgentSession | None:
        with psycopg.connect(self.admin_dsn, row_factory=dict_row) as conn:
            row = conn.execute(
                """
                SELECT * FROM agent_sessions
                WHERE inquiry_id = %s
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (inquiry_id,),
            ).fetchone()
            return _row_to_session(row) if row is not None else None

    def update_session(
        self,
        session_id: str,
        *,
        status: str | None = None,
        proposal_id: str | None = None,
        discord_thread_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> AgentSession:
        sets = ["updated_at = now()"]
        params: list[Any] = []
        if status is not None:
            sets.append("status = %s")
            params.append(status)
        if proposal_id is not None:
            sets.append("proposal_id = %s")
            params.append(proposal_id)
        if discord_thread_id is not None:
            sets.append("discord_thread_id = %s")
            params.append(discord_thread_id)
        if metadata is not None:
            sets.append("metadata = %s")
            params.append(Jsonb(metadata))
        params.append(session_id)

        with psycopg.connect(self.admin_dsn, row_factory=dict_row) as conn:
            with conn.transaction():
                row = conn.execute(
                    f"UPDATE agent_sessions SET {', '.join(sets)} WHERE session_id = %s RETURNING *",
                    params,
                ).fetchone()
                if row is None:
                    raise LookupError(f"agent_session not found: {session_id}")
                return _row_to_session(row)

    def load_turns(self, session_id: str) -> list[AgentTurn]:
        with psycopg.connect(self.admin_dsn, row_factory=dict_row) as conn:
            rows = conn.execute(
                """
                SELECT * FROM agent_turns
                WHERE session_id = %s
                ORDER BY turn_index ASC
                """,
                (session_id,),
            ).fetchall()
            return [_row_to_turn(r) for r in rows]

    def append_turn(
        self,
        session_id: str,
        *,
        role: str,
        content: str | None = None,
        tool_calls: list[dict[str, Any]] | None = None,
        tool_results: list[dict[str, Any]] | None = None,
        vault_base_rev: int | None = None,
        vault_committed_rev: int | None = None,
    ) -> AgentTurn:
        with psycopg.connect(self.admin_dsn, row_factory=dict_row) as conn:
            with conn.transaction():
                idx_row = conn.execute(
                    """
                    SELECT COALESCE(MAX(turn_index), -1) + 1 AS next_idx
                    FROM agent_turns
                    WHERE session_id = %s
                    """,
                    (session_id,),
                ).fetchone()
                next_idx = int(idx_row["next_idx"]) if idx_row is not None else 0

                row = conn.execute(
                    """
                    INSERT INTO agent_turns (
                        session_id, turn_index, role, content,
                        tool_calls, tool_results, vault_base_rev, vault_committed_rev
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING *
                    """,
                    (
                        session_id,
                        next_idx,
                        role,
                        content,
                        Jsonb(tool_calls) if tool_calls is not None else None,
                        Jsonb(tool_results) if tool_results is not None else None,
                        vault_base_rev,
                        vault_committed_rev,
                    ),
                ).fetchone()
                conn.execute(
                    "UPDATE agent_sessions SET updated_at = now() WHERE session_id = %s",
                    (session_id,),
                )
                assert row is not None
                return _row_to_turn(row)
