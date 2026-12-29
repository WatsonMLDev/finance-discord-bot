"""Tier 3 Vault conflict thread posting and human resolution handler (#vault-conflicts)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import tempfile
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from finance_bot.discord.adapter import CreatedThread, DiscordAdapter
from finance_bot.vault.commit_gate import _atomic_write_text, _git_commit_vault
from finance_bot.vault.validator import VaultValidator
from finance_bot.workspace.assembler import VAULT_ADVISORY_LOCK_KEY, snapshot_vault_tree

_CODE_BLOCK_RE = re.compile(r"```(?:[a-zA-Z0-9_-]*)\n(.*?)```", re.DOTALL)


@dataclass(frozen=True)
class ConflictResolutionResult:
    proposal_id: str
    file_path: str
    status: str  # kept_live | applied_proposed | edited_manually | dismissed | invalid
    new_rev: int | None
    message: str


def post_vault_conflict_thread(
    admin_dsn: str,
    discord: DiscordAdapter,
    conflicts_channel_id: str,
    proposal_id: str,
) -> CreatedThread:
    """Open a dedicated #vault-conflicts thread for a parked Tier 3 proposal."""
    with psycopg.connect(admin_dsn, row_factory=dict_row) as conn:
        row = conn.execute(
            """
            SELECT proposal_id::text AS proposal_id,
                   run_id,
                   base_rev,
                   live_rev,
                   file_path,
                   reason,
                   diff_text,
                   discord_thread_payload,
                   discord_thread_id
            FROM vault_conflict_proposals
            WHERE proposal_id = %s
            """,
            (proposal_id,),
        ).fetchone()
        if row is None:
            raise LookupError(f"vault_conflict_proposal not found: {proposal_id}")

        payload = dict(row["discord_thread_payload"] or {})
        title = str(
            payload.get("thread_title")
            or f"[Conflict] Vault collision on {row['file_path']}"
        )
        diff_text = str(row["diff_text"] or "").strip() or "(empty diff)"
        body = (
            f"**Tier 3 Vault Conflict** (`proposal_id={row['proposal_id']}`)\n"
            f"- File: `{row['file_path']}`\n"
            f"- Run: `{row['run_id']}` (base rev `{row['base_rev']}` vs live rev `{row['live_rev']}`)\n"
            f"- Reason: {row['reason']}\n\n"
            f"```diff\n{diff_text}\n```\n\n"
            "Reply with one of:\n"
            "- `keep-live` — keep the current live Vault file and close this proposal\n"
            "- `apply-proposed` — apply the proposed content to the live Vault\n"
            "- `edit-manually` followed by a fenced code block with the merged file content\n"
            "- `dismiss` — dismiss this conflict proposal without modifying Vault"
        )

        thread = discord.create_thread(conflicts_channel_id, title, body)
        with conn.transaction():
            conn.execute(
                """
                UPDATE vault_conflict_proposals
                SET discord_thread_id = %s
                WHERE proposal_id = %s
                """,
                (thread.thread_id, proposal_id),
            )
        return thread


def _parse_resolution_action(user_reply: str) -> tuple[str, str | None]:
    raw = user_reply.strip()
    lower = raw.lower()
    if lower.startswith(("keep-live", "keep live")):
        return "kept_live", None
    if lower.startswith(("apply-proposed", "apply proposed")):
        return "applied_proposed", None
    if lower.startswith(("dismiss", "ignore")):
        return "dismissed", None
    if lower.startswith(("edit-manually", "edit manually", "merge")):
        match = _CODE_BLOCK_RE.search(raw)
        if match:
            return "edited_manually", match.group(1)
        lines = raw.splitlines()
        if len(lines) > 1:
            return "edited_manually", "\n".join(lines[1:]) + "\n"
        return "invalid", None
    return "invalid", None


def resolve_vault_conflict_reply(
    admin_dsn: str,
    vault_dir: Path | str,
    *,
    thread_id: str,
    user_reply: str,
    validator: VaultValidator | None = None,
    auto_git_commit: bool = True,
) -> ConflictResolutionResult:
    """Apply a human resolution reply from a #vault-conflicts thread."""
    vroot = Path(vault_dir).resolve()
    val = validator or VaultValidator()
    action, custom_content = _parse_resolution_action(user_reply)

    with psycopg.connect(admin_dsn, row_factory=dict_row) as conn:
        with conn.transaction():
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    "SELECT pg_advisory_xact_lock(%s)",
                    (VAULT_ADVISORY_LOCK_KEY,),
                )
                prop = cur.execute(
                    """
                    SELECT proposal_id::text AS proposal_id,
                           run_id,
                           file_path,
                           proposed_content,
                           status
                    FROM vault_conflict_proposals
                    WHERE discord_thread_id = %s
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (thread_id,),
                ).fetchone()
                if prop is None:
                    raise LookupError(f"No vault_conflict_proposal linked to thread {thread_id}")

                proposal_id = str(prop["proposal_id"])
                file_path = str(prop["file_path"])

                if prop["status"] != "open":
                    return ConflictResolutionResult(
                        proposal_id=proposal_id,
                        file_path=file_path,
                        status=str(prop["status"]),
                        new_rev=None,
                        message=f"Conflict `{proposal_id}` was already resolved with status `{prop['status']}`.",
                    )

                if action == "invalid":
                    return ConflictResolutionResult(
                        proposal_id=proposal_id,
                        file_path=file_path,
                        status="invalid",
                        new_rev=None,
                        message=(
                            "Unrecognized resolution command. Reply with `keep-live`, "
                            "`apply-proposed`, `edit-manually` (with a fenced code block), or `dismiss`."
                        ),
                    )

                new_rev: int | None = None
                if action in ("applied_proposed", "edited_manually"):
                    target_content = (
                        prop["proposed_content"]
                        if action == "applied_proposed"
                        else custom_content
                    )
                    if target_content is None:
                        return ConflictResolutionResult(
                            proposal_id=proposal_id,
                            file_path=file_path,
                            status="invalid",
                            new_rev=None,
                            message="Cannot apply empty proposed content; use `keep-live` or provide merged content.",
                        )

                    # Validate full merged Vault tree with check.md before writing live Vault
                    _, live_contents = snapshot_vault_tree(vroot)
                    with tempfile.TemporaryDirectory(prefix="vault-resolve-") as tmp_dir:
                        merged_tree = Path(tmp_dir)
                        for rel, text in live_contents.items():
                            dest = merged_tree / rel
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            dest.write_text(text, encoding="utf-8")
                        dest_target = merged_tree / file_path
                        dest_target.parent.mkdir(parents=True, exist_ok=True)
                        dest_target.write_text(str(target_content), encoding="utf-8")
                        validation = val.validate(merged_tree)

                    if not validation.ok:
                        return ConflictResolutionResult(
                            proposal_id=proposal_id,
                            file_path=file_path,
                            status="invalid",
                            new_rev=None,
                            message=f"Resolution failed check.md validation: {validation.summary()}",
                        )

                    state_row = cur.execute(
                        "SELECT rev FROM vault_state WHERE id = 1 FOR UPDATE"
                    ).fetchone()
                    live_rev = int(state_row["rev"]) if state_row is not None else 0
                    new_rev = live_rev + 1
                    cur.execute(
                        "UPDATE vault_state SET rev = %s, updated_at = now() WHERE id = 1",
                        (new_rev,),
                    )
                    _atomic_write_text(vroot / file_path, str(target_content))
                    if auto_git_commit:
                        _git_commit_vault(
                            vroot,
                            f"vault(conflict-resolved): {action} on {file_path} (rev {new_rev})",
                        )

                cur.execute(
                    """
                    UPDATE vault_conflict_proposals
                    SET status = %s, resolved_at = now()
                    WHERE proposal_id = %s
                    """,
                    (action, proposal_id),
                )
                cur.execute(
                    """
                    UPDATE agent_sessions
                    SET status = 'completed', updated_at = now()
                    WHERE proposal_id = %s
                    """,
                    (proposal_id,),
                )
                cur.execute(
                    """
                    INSERT INTO ledger_audit_log (run_id, action, reason, after_snapshot)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (
                        prop["run_id"],
                        f"vault.conflict.{action}",
                        f"User resolved Tier 3 conflict on {file_path} via {action}",
                        Jsonb(
                            {
                                "proposal_id": proposal_id,
                                "file_path": file_path,
                                "status": action,
                                "new_rev": new_rev,
                            }
                        ),
                    ),
                )

    rev_note = f" (Vault rev {new_rev})" if new_rev is not None else ""
    return ConflictResolutionResult(
        proposal_id=proposal_id,
        file_path=file_path,
        status=action,
        new_rev=new_rev,
        message=f"Resolved Tier 3 conflict `{proposal_id}` on `{file_path}` with `{action}`{rev_note}.",
    )
