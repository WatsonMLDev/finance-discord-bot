"""Stateless host LLM agent orchestrator driving per-turn sandboxed execution and Vault commit."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import tempfile
import time
from typing import Any
from uuid import uuid4

from finance_bot.agent.session_store import AgentSessionStore, AgentTurn
from finance_bot.config import default_host_method_dir, default_run_dir
from finance_bot.llm.client import ImageAttachment, LLMClient, LLMMessage
from finance_bot.sandbox.runtime import DockerSandboxRuntime, SandboxRuntime
from finance_bot.uds.intents import WriteIntent
from finance_bot.uds.server import HostToolServer
from finance_bot.vault.commit_gate import (
    CommitOutcome,
    VaultCommitGate,
    run_turn_with_stale_retry,
)
from finance_bot.workspace.assembler import StagedWorkspace, WorkspaceAssembler

logger = logging.getLogger(__name__)


def _preview(text: str, limit: int = 240) -> str:
    single = " ".join((text or "").split())
    if len(single) <= limit:
        return single
    return single[: limit - 3] + "..."

SANDBOX_EXEC_TOOL_SCHEMA: dict[str, Any] = {
    "name": "exec",
    "description": (
        "Execute a shell command inside the ephemeral staged ICM workspace sandbox. "
        "Use this to inspect Vault files, run method/_tools/ledger_query.py, "
        "stage ledger mutations with method/_tools/ledger_mutate.py, or edit Vault files."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "Shell command to execute inside /workspace.",
            },
            "timeout": {
                "type": "number",
                "description": "Optional timeout in seconds (default 30).",
            },
        },
        "required": ["command"],
    },
}


@dataclass(frozen=True)
class ToolExecutionRecord:
    """Single sandbox tool invocation and its captured output."""

    tool_call_id: str
    tool_name: str
    arguments: dict[str, Any]
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "arguments": dict(self.arguments),
            "returncode": self.returncode,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "timed_out": self.timed_out,
        }


@dataclass(frozen=True)
class TurnResult:
    """Outcome of a single stateless orchestrator turn."""

    session_id: str
    run_id: str
    stage: str
    reply_text: str
    commit_outcome: CommitOutcome
    attempts: int
    tool_transcript: tuple[ToolExecutionRecord, ...]
    assistant_turn_index: int


def load_progressive_icm_prompt(
    method_dir: Path,
    *,
    stage: str,
    ledger_context: dict[str, Any] | None = None,
) -> str:
    """Assemble progressive ICM system prompt: Layer 0 router + CONTEXT.md + stage CONTEXT.md."""
    sections: list[str] = []
    candidates = [
        method_dir / "AGENTS.md",
        method_dir / "CONTEXT.md",
        method_dir / "stages" / stage / "CONTEXT.md",
    ]
    for path in candidates:
        if path.is_file():
            sections.append(path.read_text(encoding="utf-8").strip())

    if ledger_context:
        ctx_json = json.dumps(ledger_context, indent=2, sort_keys=True, default=str)
        sections.append(f"## Turn Ledger Context\n```json\n{ctx_json}\n```")

    return "\n\n---\n\n".join(sections)


def _turns_to_llm_messages(
    turns: list[AgentTurn],
    *,
    max_history_turns: int = 24,
) -> list[LLMMessage]:
    messages: list[LLMMessage] = []
    for turn in turns:
        if turn.role in ("user", "assistant", "system"):
            messages.append(LLMMessage(role=turn.role, content=turn.content or ""))
    if max_history_turns > 0 and len(messages) > max_history_turns:
        return messages[-max_history_turns:]
    return messages


class HostAgentOrchestrator:
    """Stateless host orchestrator: all conversation state lives in Postgres."""

    def __init__(
        self,
        *,
        admin_dsn: str,
        ro_dsn: str,
        vault_dir: Path | str,
        method_dir: Path | str,
        llm_client: LLMClient,
        sandbox_runtime: SandboxRuntime,
        commit_gate: VaultCommitGate | None = None,
        max_tool_steps: int | None = None,
        auto_git_commit: bool = True,
        run_dir: Path | str | None = None,
        host_method_dir: Path | str | None = None,
    ) -> None:
        self.admin_dsn = admin_dsn
        self.ro_dsn = ro_dsn
        self.vault_dir = Path(vault_dir).resolve()
        self.method_dir = Path(method_dir).resolve()
        self.llm_client = llm_client
        self.sandbox_runtime = sandbox_runtime
        if max_tool_steps is None:
            env_steps = os.environ.get("FINANCE_MAX_TOOL_STEPS", "").strip()
            max_tool_steps = int(env_steps) if env_steps else 25
        self.max_tool_steps = max(1, int(max_tool_steps))
        self.run_dir: Path | None = (
            Path(run_dir).expanduser().resolve() if run_dir is not None else default_run_dir()
        )
        self.host_method_dir: Path | None = (
            Path(host_method_dir).expanduser().resolve()
            if host_method_dir is not None
            else default_host_method_dir()
        )

        self.session_store = AgentSessionStore(admin_dsn)
        self.assembler = WorkspaceAssembler(
            vault_dir=self.vault_dir,
            method_dir=self.method_dir,
            admin_dsn=self.admin_dsn,
            staging_root=(self.run_dir / "workspaces") if self.run_dir is not None else None,
        )
        self.commit_gate = commit_gate or VaultCommitGate(
            vault_dir=self.vault_dir,
            admin_dsn=self.admin_dsn,
            auto_git_commit=auto_git_commit,
        )

    def run_turn(
        self,
        *,
        session_id: str,
        user_message: str,
        ledger_context: dict[str, Any] | None = None,
        run_id: str | None = None,
        images: Sequence[ImageAttachment] = (),
    ) -> TurnResult:
        """Execute one stateless turn for session_id, committing atomically via VaultCommitGate."""
        session = self.session_store.get_session(session_id)
        if session is None:
            raise LookupError(f"agent_session not found: {session_id}")

        effective_run_id = run_id or f"run-{uuid4().hex[:12]}"
        prior_turns = self.session_store.load_turns(session_id)
        system_prompt = load_progressive_icm_prompt(
            self.method_dir,
            stage=session.stage,
            ledger_context=ledger_context,
        )

        use_docker_ro_mount = isinstance(self.sandbox_runtime, DockerSandboxRuntime)
        # In Docker-out-of-Docker mode (FINANCE_RUN_DIR set without FINANCE_HOST_METHOD_DIR),
        # copy method/ read-only inside the staged workspace (which lives on the shared host
        # FINANCE_RUN_DIR path) and bind-mount that copy read-only into the sandbox container.
        copy_method_into_stage = (not use_docker_ro_mount) or (
            self.run_dir is not None and self.host_method_dir is None
        )
        attempt_state: dict[str, Any] = {
            "reply_text": "",
            "transcript": [],
        }

        image_tuple = tuple(images)
        turn_t0 = time.monotonic()
        logger.info(
            "[%s] Turn start stage=%s session=%s history=%d images=%d user=%r",
            effective_run_id,
            session.stage,
            session_id[:8],
            len(prior_turns),
            len(image_tuple),
            _preview(user_message, 140),
        )

        def _execute_attempt(staged: StagedWorkspace) -> list[WriteIntent]:
            transcript: list[ToolExecutionRecord] = []
            messages: list[LLMMessage] = [
                LLMMessage(role="system", content=system_prompt),
                *_turns_to_llm_messages(prior_turns),
                LLMMessage(role="user", content=user_message, images=image_tuple),
            ]
            reply_text = ""
            logger.info(
                "[%s] Staged workspace base_rev=%d runtime=%s",
                effective_run_id,
                staged.base_rev,
                type(self.sandbox_runtime).__name__,
            )

            sock_parent: str | None = None
            if self.run_dir is not None:
                sock_parent_path = self.run_dir / "s"
                sock_parent_path.mkdir(parents=True, exist_ok=True)
                sock_parent = str(sock_parent_path)

            with tempfile.TemporaryDirectory(
                prefix="u-",
                dir=sock_parent,
            ) as sock_dir:
                socket_path = Path(sock_dir) / "t.sock"
                with HostToolServer(
                    socket_path=socket_path,
                    admin_dsn=self.admin_dsn,
                    ro_dsn=self.ro_dsn,
                    run_id=effective_run_id,
                    vault_dir=staged.staged_dir,
                ) as tool_server:
                    if not use_docker_ro_mount:
                        method_mount: Path | None = None
                    elif self.host_method_dir is not None:
                        method_mount = self.host_method_dir
                    elif copy_method_into_stage:
                        method_mount = staged.staged_dir / "method"
                    else:
                        method_mount = self.method_dir
                    with self.sandbox_runtime.open_session(
                        staged.staged_dir,
                        socket_path,
                        method_dir=method_mount,
                    ) as sandbox:
                        for step_idx in range(1, self.max_tool_steps + 1):
                            logger.info(
                                "[%s] Step %d/%d calling LLM...",
                                effective_run_id,
                                step_idx,
                                self.max_tool_steps,
                            )
                            llm_t0 = time.monotonic()
                            resp = self.llm_client.complete(
                                messages,
                                tools=[SANDBOX_EXEC_TOOL_SCHEMA],
                            )
                            llm_ms = int((time.monotonic() - llm_t0) * 1000)
                            logger.info(
                                "[%s] Step %d/%d LLM (%s/%s) in %dms: %d tool call(s)%s",
                                effective_run_id,
                                step_idx,
                                self.max_tool_steps,
                                resp.provider or "llm",
                                resp.model or "default",
                                llm_ms,
                                len(resp.tool_calls),
                                " (final reply)" if not resp.tool_calls else "",
                            )
                            if resp.thoughts:
                                logger.info(
                                    "[%s] Thinking:\n%s",
                                    effective_run_id,
                                    resp.thoughts,
                                )
                            if not resp.tool_calls:
                                reply_text = (resp.content or "").strip()
                                break

                            messages.append(
                                LLMMessage(
                                    role="assistant",
                                    content=resp.content,
                                    tool_calls=resp.tool_calls,
                                )
                            )

                            for tc in resp.tool_calls:
                                if tc.name != "exec":
                                    logger.warning(
                                        "[%s] Unsupported tool call: %s",
                                        effective_run_id,
                                        tc.name,
                                    )
                                    output_payload = {
                                        "error": f"Unsupported tool: {tc.name}",
                                    }
                                    rec = ToolExecutionRecord(
                                        tool_call_id=tc.id,
                                        tool_name=tc.name,
                                        arguments=tc.arguments,
                                        returncode=2,
                                        stdout="",
                                        stderr=f"Unsupported tool: {tc.name}",
                                    )
                                else:
                                    cmd = str(tc.arguments.get("command", ""))
                                    timeout = float(tc.arguments.get("timeout", 30.0))
                                    logger.info(
                                        "[%s] Exec: %s",
                                        effective_run_id,
                                        _preview(cmd, 300),
                                    )
                                    exec_t0 = time.monotonic()
                                    exec_res = sandbox.exec(cmd, timeout=timeout)
                                    exec_ms = int((time.monotonic() - exec_t0) * 1000)
                                    out_preview = _preview(
                                        exec_res.stdout or exec_res.stderr, 220
                                    )
                                    logger.info(
                                        "[%s] Exit %d (%dms)%s%s",
                                        effective_run_id,
                                        exec_res.returncode,
                                        exec_ms,
                                        " [TIMED OUT]" if exec_res.timed_out else "",
                                        f" -> {out_preview}" if out_preview else "",
                                    )
                                    rec = ToolExecutionRecord(
                                        tool_call_id=tc.id,
                                        tool_name=tc.name,
                                        arguments=tc.arguments,
                                        returncode=exec_res.returncode,
                                        stdout=exec_res.stdout,
                                        stderr=exec_res.stderr,
                                        timed_out=exec_res.timed_out,
                                    )
                                    output_payload = {
                                        "returncode": exec_res.returncode,
                                        "stdout": exec_res.stdout,
                                        "stderr": exec_res.stderr,
                                        "timed_out": exec_res.timed_out,
                                    }

                                transcript.append(rec)
                                messages.append(
                                    LLMMessage(
                                        role="tool",
                                        content=json.dumps(output_payload),
                                        tool_call_id=tc.id,
                                        tool_name=tc.name,
                                    )
                                )
                        else:
                            logger.warning(
                                "[%s] Hit max_tool_steps=%d; requesting final summary without tools",
                                effective_run_id,
                                self.max_tool_steps,
                            )
                            messages.append(
                                LLMMessage(
                                    role="user",
                                    content=(
                                        "You have reached the tool-step limit for this turn. "
                                        "Without calling any more tools, summarize what you "
                                        "completed and what remains."
                                    ),
                                )
                            )
                            summary_resp = self.llm_client.complete(messages, tools=[])
                            reply_text = (
                                (summary_resp.content or "").strip()
                                or "Reached maximum tool steps for this turn without a final reply."
                            )

                    intents = tool_server.drain_staged_intents()

            attempt_state["reply_text"] = reply_text
            attempt_state["transcript"] = transcript
            return intents

        outcome, attempts = run_turn_with_stale_retry(
            assembler=self.assembler,
            commit_gate=self.commit_gate,
            run_id=effective_run_id,
            stage=session.stage,
            turn_fn=_execute_attempt,
            ledger_context=ledger_context,
            copy_method_readonly=copy_method_into_stage,
        )
        total_ms = int((time.monotonic() - turn_t0) * 1000)
        logger.info(
            "[%s] Turn done in %dms (attempts=%d) commit=%s rev=%d->%d files=%s intents=%d%s",
            effective_run_id,
            total_ms,
            attempts,
            outcome.tier,
            outcome.base_rev,
            outcome.new_rev,
            list(outcome.files_committed),
            outcome.intents_applied,
            f" reason={outcome.reason!r}" if outcome.reason else "",
        )

        transcript_records: tuple[ToolExecutionRecord, ...] = tuple(attempt_state["transcript"])
        final_reply = str(attempt_state["reply_text"])
        if outcome.tier == "tier-3":
            conflict_note = (
                f"Vault commit parked as a Tier 3 conflict (proposal {outcome.proposal_id}): "
                f"{outcome.reason}. Pending database changes were not applied until resolved."
            )
            final_reply = f"{final_reply}\n\n{conflict_note}".strip()

        # Persist user turn and assistant turn (with tool transcript + Vault rev info) in Postgres
        persisted_user_text = user_message
        if image_tuple:
            labels = ", ".join(img.filename or img.mime_type for img in image_tuple)
            tag = f"[attached image(s): {labels}]"
            persisted_user_text = f"{user_message}\n{tag}".strip() if user_message else tag
        self.session_store.append_turn(
            session_id,
            role="user",
            content=persisted_user_text,
            vault_base_rev=outcome.base_rev,
        )
        tool_calls_json = (
            [
                {
                    "id": rec.tool_call_id,
                    "name": rec.tool_name,
                    "arguments": rec.arguments,
                }
                for rec in transcript_records
            ]
            if transcript_records
            else None
        )
        tool_results_json = (
            [rec.to_dict() for rec in transcript_records] if transcript_records else None
        )
        assistant_turn = self.session_store.append_turn(
            session_id,
            role="assistant",
            content=final_reply,
            tool_calls=tool_calls_json,
            tool_results=tool_results_json,
            vault_base_rev=outcome.base_rev,
            vault_committed_rev=outcome.new_rev if outcome.committed else None,
        )

        if outcome.tier == "tier-3" and outcome.proposal_id is not None:
            is_rolling_chat = session.stage == "chat" and session.discord_thread_id is None
            self.session_store.update_session(
                session_id,
                status=None if is_rolling_chat else "parked",
                proposal_id=outcome.proposal_id,
            )

        return TurnResult(
            session_id=session_id,
            run_id=effective_run_id,
            stage=session.stage,
            reply_text=final_reply,
            commit_outcome=outcome,
            attempts=attempts,
            tool_transcript=transcript_records,
            assistant_turn_index=assistant_turn.turn_index,
        )
