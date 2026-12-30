"""Serialized three-tier Vault commit gate with Postgres advisory lock and write-intent atomicity."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
import difflib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any, Literal

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
import yaml

from finance_bot.uds.intents import WriteIntent, apply_write_intents
from finance_bot.vault.validator import ValidationIssue, VaultValidator
from finance_bot.workspace.assembler import (
    VAULT_ADVISORY_LOCK_KEY,
    StagedWorkspace,
    WorkspaceAssembler,
    snapshot_vault_tree,
)

CommitTier = Literal["noop", "tier-1", "tier-2", "tier-3", "retry-needed"]

_MISSING = object()


@dataclass(frozen=True)
class CommitOutcome:
    """Result of submitting a staged workspace and write-intents to the commit gate."""

    tier: CommitTier
    committed: bool
    base_rev: int
    live_rev: int
    new_rev: int
    files_committed: tuple[str, ...] = ()
    merged_files: tuple[str, ...] = ()
    intents_applied: int = 0
    reason: str = ""
    validation_issues: tuple[ValidationIssue, ...] = ()
    proposal_id: str | None = None
    discord_conflict_payload: dict[str, Any] | None = None
    git_commit_sha: str | None = None


def _merge_yaml_dicts(
    base: dict[Any, Any],
    live: dict[Any, Any],
    cand: dict[Any, Any],
) -> dict[Any, Any] | None:
    """Recursively merge two additive non-contradictory YAML mappings relative to base."""
    merged: dict[Any, Any] = {}
    all_keys = list(dict.fromkeys([*base.keys(), *live.keys(), *cand.keys()]))
    for key in all_keys:
        b_val = base.get(key, _MISSING)
        l_val = live.get(key, _MISSING)
        c_val = cand.get(key, _MISSING)

        if l_val == b_val:
            if c_val is not _MISSING:
                merged[key] = c_val
        elif c_val == b_val:
            if l_val is not _MISSING:
                merged[key] = l_val
        elif l_val == c_val:
            if l_val is not _MISSING:
                merged[key] = l_val
        elif isinstance(l_val, dict) and isinstance(c_val, dict):
            sub_base = b_val if isinstance(b_val, dict) else {}
            sub_merged = _merge_yaml_dicts(sub_base, l_val, c_val)
            if sub_merged is None:
                return None
            merged[key] = sub_merged
        else:
            return None
    return merged


def _try_tier2_merge(
    rel_path: str,
    base_text: str | None,
    live_text: str,
    cand_text: str,
) -> str | None:
    """Attempt a structurally additive, non-contradictory Tier 2 merge.

    Returns merged UTF-8 text if safely mergeable, or None if semantically conflicting.
    """
    if cand_text == live_text:
        return live_text

    if rel_path.endswith((".yaml", ".yml")):
        try:
            base_obj = yaml.safe_load(base_text) if base_text is not None else {}
            live_obj = yaml.safe_load(live_text)
            cand_obj = yaml.safe_load(cand_text)
        except yaml.YAMLError:
            return None
        if base_obj is None:
            base_obj = {}
        if isinstance(base_obj, dict) and isinstance(live_obj, dict) and isinstance(cand_obj, dict):
            merged = _merge_yaml_dicts(base_obj, live_obj, cand_obj)
            if merged is None:
                return None
            return yaml.safe_dump(merged, sort_keys=False)
        return None

    # Markdown / plain-text additive suffix merge
    if base_text is not None and live_text.startswith(base_text) and cand_text.startswith(base_text):
        live_added = live_text[len(base_text) :]
        cand_added = cand_text[len(base_text) :]
        if live_added.strip() and cand_added.strip():
            live_lines = {ln.strip() for ln in live_added.splitlines() if ln.strip()}
            cand_lines = {ln.strip() for ln in cand_added.splitlines() if ln.strip()}
            if live_lines.isdisjoint(cand_lines):
                sep = "" if live_added.endswith("\n") else "\n"
                return f"{base_text}{live_added}{sep}{cand_added}"

    return None


def _atomic_write_text(dest: Path, content: str) -> None:
    """Atomically write UTF-8 text to dest via a temp file in the same directory + os.replace.

    Preserves existing file mode/ownership (or parent dir ownership with 0o644 for new files)
    so host users can always read/edit Vault files written by a containerized commit gate.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    existing_stat = dest.stat() if dest.exists() else None
    parent_stat = dest.parent.stat()
    target_mode = (existing_stat.st_mode & 0o777) if existing_stat is not None else 0o644
    target_uid = existing_stat.st_uid if existing_stat is not None else parent_stat.st_uid
    target_gid = existing_stat.st_gid if existing_stat is not None else parent_stat.st_gid

    fd, tmp_name = tempfile.mkstemp(prefix=".vault-tmp-", dir=str(dest.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, target_mode)
        try:
            os.chown(tmp_name, target_uid, target_gid)
        except PermissionError:
            pass
        os.replace(tmp_name, dest)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _unified_diff(
    rel_path: str,
    live_text: str,
    cand_text: str,
    *,
    run_id: str,
    base_rev: int,
    live_rev: int,
) -> str:
    return "".join(
        difflib.unified_diff(
            live_text.splitlines(keepends=True),
            cand_text.splitlines(keepends=True),
            fromfile=f"live/{rel_path} (rev {live_rev})",
            tofile=f"proposed/{rel_path} (run {run_id}, base rev {base_rev})",
        )
    )


def _git_commit_vault(vault_dir: Path, message: str) -> str | None:
    """If vault_dir is a git repository, stage changes and create a commit."""
    if not (vault_dir / ".git").exists():
        return None
    subprocess.run(
        ["git", "add", "-A"],
        cwd=vault_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=vault_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    if not status.stdout.strip():
        return None
    subprocess.run(
        ["git", "commit", "-m", message],
        cwd=vault_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=vault_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    return sha.stdout.strip()


class VaultCommitGate:
    """Serialized Postgres advisory-lock commit gate implementing Tiers 1–3."""

    def __init__(
        self,
        *,
        vault_dir: Path | str,
        admin_dsn: str,
        validator: VaultValidator | None = None,
        auto_git_commit: bool = True,
    ) -> None:
        self.vault_dir = Path(vault_dir).resolve()
        self.admin_dsn = admin_dsn
        self.validator = validator or VaultValidator()
        self.auto_git_commit = auto_git_commit

    def _apply_rollback_pattern_disables(
        self,
        *,
        cur: psycopg.Cursor[dict[str, Any]],
        write_intents: Sequence[WriteIntent],
        live_contents: dict[str, str],
        final_writes: dict[str, str],
        final_deletes: list[str],
    ) -> None:
        """Disable matching Vault/patterns/<slug>.md files for rollback-pattern intents."""
        rollback_intents = [i for i in write_intents if i.action == "rollback-pattern"]
        if not rollback_intents:
            return

        from finance_bot.patterns.models import (
            parse_pattern_markdown,
            render_pattern_markdown,
        )
        from finance_bot.patterns.rollback import find_pattern_file

        for intent in rollback_intents:
            resolved_ref = intent.params.get("pattern_ref") or intent.pattern_ref
            if not resolved_ref and intent.params.get("batch_id"):
                row = cur.execute(
                    """
                    SELECT pattern_ref
                    FROM ledger_audit_log
                    WHERE batch_id = %s AND pattern_ref IS NOT NULL
                    LIMIT 1
                    """,
                    (intent.params["batch_id"],),
                ).fetchone()
                if row is not None:
                    resolved_ref = str(row["pattern_ref"])
            if not resolved_ref:
                continue

            pat_path = find_pattern_file(self.vault_dir, resolved_ref)
            if pat_path is None:
                continue
            rel_path = pat_path.relative_to(self.vault_dir).as_posix()
            if rel_path in final_deletes:
                continue

            current_text = final_writes.get(rel_path) or live_contents.get(rel_path)
            if current_text is None:
                continue
            try:
                pat = parse_pattern_markdown(current_text, rel_path=rel_path)
            except ValueError:
                continue
            if pat.status != "disabled":
                final_writes[rel_path] = render_pattern_markdown(replace(pat, status="disabled"))

    def _park_tier3(
        self,
        cur: psycopg.Cursor[dict[str, Any]],
        *,
        staged: StagedWorkspace,
        live_rev: int,
        file_path: str,
        reason: str,
        live_text: str,
        proposed_text: str | None,
        validation_issues: tuple[ValidationIssue, ...] = (),
    ) -> CommitOutcome:
        cand_for_diff = proposed_text if proposed_text is not None else ""
        diff_text = _unified_diff(
            file_path,
            live_text,
            cand_for_diff,
            run_id=staged.run_id,
            base_rev=staged.base_rev,
            live_rev=live_rev,
        )
        discord_payload = {
            "thread_title": f"[Conflict] Vault rule collision on {file_path}",
            "run_id": staged.run_id,
            "base_rev": staged.base_rev,
            "live_rev": live_rev,
            "file_path": file_path,
            "reason": reason,
            "diff": diff_text,
            "actions": ["Keep Live", "Apply Proposed", "Edit Manually"],
        }
        row = cur.execute(
            """
            INSERT INTO vault_conflict_proposals (
                run_id, base_rev, live_rev, file_path, reason,
                diff_text, proposed_content, discord_thread_payload, status
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'open')
            RETURNING proposal_id
            """,
            (
                staged.run_id,
                staged.base_rev,
                live_rev,
                file_path,
                reason,
                diff_text,
                proposed_text,
                Jsonb(discord_payload),
            ),
        ).fetchone()
        assert row is not None
        proposal_id = str(row["proposal_id"])

        cur.execute(
            """
            INSERT INTO ledger_audit_log (
                run_id, action, reason, after_snapshot
            )
            VALUES (%s, %s, %s, %s)
            """,
            (
                staged.run_id,
                "vault.commit.tier3_parked",
                reason,
                Jsonb(
                    {
                        "proposal_id": proposal_id,
                        "file_path": file_path,
                        "base_rev": staged.base_rev,
                        "live_rev": live_rev,
                    }
                ),
            ),
        )
        return CommitOutcome(
            tier="tier-3",
            committed=False,
            base_rev=staged.base_rev,
            live_rev=live_rev,
            new_rev=live_rev,
            reason=reason,
            validation_issues=validation_issues,
            proposal_id=proposal_id,
            discord_conflict_payload=discord_payload,
        )

    def commit(
        self,
        staged: StagedWorkspace,
        *,
        write_intents: Sequence[WriteIntent] = (),
        allow_stale_retry: bool = True,
    ) -> CommitOutcome:
        """Validate and commit staged Vault changes + DB write-intents atomically."""
        diff = staged.compute_diff()

        with psycopg.connect(self.admin_dsn, row_factory=dict_row) as conn:
            with conn.transaction():
                with conn.cursor(row_factory=dict_row) as cur:
                    cur.execute(
                        "SELECT pg_advisory_xact_lock(%s)",
                        (VAULT_ADVISORY_LOCK_KEY,),
                    )
                    state_row = cur.execute(
                        "SELECT rev FROM vault_state WHERE id = 1 FOR UPDATE"
                    ).fetchone()
                    live_rev = int(state_row["rev"]) if state_row is not None else 0

                    if diff.is_empty and not write_intents:
                        return CommitOutcome(
                            tier="noop",
                            committed=True,
                            base_rev=staged.base_rev,
                            live_rev=live_rev,
                            new_rev=live_rev,
                            reason="No Vault changes or DB write-intents",
                        )

                    live_hashes, live_contents = snapshot_vault_tree(self.vault_dir)

                    final_writes: dict[str, str] = {}
                    final_deletes: list[str] = []
                    merged_files: list[str] = []
                    merge_diffs: dict[str, str] = {}

                    # Evaluate deletions
                    for rel_path in diff.deleted:
                        base_hash = staged.base_hashes.get(rel_path)
                        live_hash = live_hashes.get(rel_path)
                        if live_hash is None:
                            # Already deleted concurrently
                            continue
                        if live_hash == base_hash:
                            final_deletes.append(rel_path)
                        else:
                            return self._park_tier3(
                                cur,
                                staged=staged,
                                live_rev=live_rev,
                                file_path=rel_path,
                                reason="Delete-vs-modify semantic conflict on live Vault file",
                                live_text=live_contents.get(rel_path, ""),
                                proposed_text=None,
                            )

                    # Evaluate additions
                    for rel_path, cand_text in diff.added.items():
                        if rel_path not in live_hashes:
                            final_writes[rel_path] = cand_text
                        elif live_contents[rel_path] == cand_text:
                            continue
                        else:
                            merged = _try_tier2_merge(
                                rel_path,
                                None,
                                live_contents[rel_path],
                                cand_text,
                            )
                            if merged is None:
                                return self._park_tier3(
                                    cur,
                                    staged=staged,
                                    live_rev=live_rev,
                                    file_path=rel_path,
                                    reason="Concurrent creation conflict on same Vault file",
                                    live_text=live_contents[rel_path],
                                    proposed_text=cand_text,
                                )
                            final_writes[rel_path] = merged
                            merged_files.append(rel_path)
                            merge_diffs[rel_path] = _unified_diff(
                                rel_path,
                                live_contents[rel_path],
                                merged,
                                run_id=staged.run_id,
                                base_rev=staged.base_rev,
                                live_rev=live_rev,
                            )

                    # Evaluate modifications
                    for rel_path, cand_text in diff.modified.items():
                        base_hash = staged.base_hashes.get(rel_path)
                        live_hash = live_hashes.get(rel_path)
                        if live_hash == base_hash:
                            final_writes[rel_path] = cand_text
                        elif live_hash is None:
                            return self._park_tier3(
                                cur,
                                staged=staged,
                                live_rev=live_rev,
                                file_path=rel_path,
                                reason="Modify-vs-delete semantic conflict on live Vault file",
                                live_text="",
                                proposed_text=cand_text,
                            )
                        else:
                            merged = _try_tier2_merge(
                                rel_path,
                                staged.base_contents.get(rel_path),
                                live_contents[rel_path],
                                cand_text,
                            )
                            if merged is None:
                                return self._park_tier3(
                                    cur,
                                    staged=staged,
                                    live_rev=live_rev,
                                    file_path=rel_path,
                                    reason="Same-file semantic conflict against concurrent live edit",
                                    live_text=live_contents[rel_path],
                                    proposed_text=cand_text,
                                )
                            final_writes[rel_path] = merged
                            merged_files.append(rel_path)
                            merge_diffs[rel_path] = _unified_diff(
                                rel_path,
                                live_contents[rel_path],
                                merged,
                                run_id=staged.run_id,
                                base_rev=staged.base_rev,
                                live_rev=live_rev,
                            )

                    # For any rollback-pattern write-intent, ensure the matching live Vault
                    # pattern file is also set to status: disabled inside the same commit gate
                    # transaction (unless already disabled in final_writes or deleted).
                    self._apply_rollback_pattern_disables(
                        cur=cur,
                        write_intents=write_intents,
                        live_contents=live_contents,
                        final_writes=final_writes,
                        final_deletes=final_deletes,
                    )

                    # Build temporary merged live Vault tree and run live-tree check.md validator
                    with tempfile.TemporaryDirectory(prefix="vault-validate-") as tmp_dir:
                        merged_tree = Path(tmp_dir)
                        for rel_path, content in live_contents.items():
                            if rel_path in final_deletes:
                                continue
                            dest = merged_tree / rel_path
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            dest.write_text(content, encoding="utf-8")
                        for rel_path, content in final_writes.items():
                            dest = merged_tree / rel_path
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            dest.write_text(content, encoding="utf-8")

                        validation = self.validator.validate(merged_tree)

                    if not validation.ok:
                        if allow_stale_retry and staged.base_rev < live_rev:
                            return CommitOutcome(
                                tier="retry-needed",
                                committed=False,
                                base_rev=staged.base_rev,
                                live_rev=live_rev,
                                new_rev=live_rev,
                                reason=f"Stale-snapshot check.md failure (base_rev={staged.base_rev} < live_rev={live_rev}): {validation.summary()}",
                                validation_issues=validation.issues,
                            )

                        conflict_path = (
                            validation.issues[0].path
                            if validation.issues
                            else (diff.touched_paths[0] if diff.touched_paths else "vault")
                        )
                        return self._park_tier3(
                            cur,
                            staged=staged,
                            live_rev=live_rev,
                            file_path=conflict_path,
                            reason=f"check.md validation failed: {validation.summary()}",
                            live_text=live_contents.get(conflict_path, ""),
                            proposed_text=final_writes.get(conflict_path),
                            validation_issues=validation.issues,
                        )

                    # Validation passed! Apply staged DB write-intents in the SAME Postgres transaction.
                    applied = apply_write_intents(conn, write_intents, run_id=staged.run_id)

                    new_rev = live_rev + 1
                    cur.execute(
                        "UPDATE vault_state SET rev = %s, updated_at = now() WHERE id = 1",
                        (new_rev,),
                    )

                    if merged_files:
                        cur.execute(
                            """
                            INSERT INTO ledger_audit_log (
                                run_id, action, reason, after_snapshot
                            )
                            VALUES (%s, %s, %s, %s)
                            """,
                            (
                                staged.run_id,
                                "vault.merge.tier2",
                                f"Validated Tier 2 additive merge on {', '.join(sorted(merged_files))}",
                                Jsonb(
                                    {
                                        "base_rev": staged.base_rev,
                                        "live_rev": live_rev,
                                        "new_rev": new_rev,
                                        "merged_files": sorted(merged_files),
                                        "diffs": merge_diffs,
                                    }
                                ),
                            ),
                        )

                    # Atomically write merged files to live Vault inside the lock
                    for rel_path, content in final_writes.items():
                        _atomic_write_text(self.vault_dir / rel_path, content)
                    for rel_path in final_deletes:
                        target = self.vault_dir / rel_path
                        if target.exists():
                            target.unlink()

                    git_sha: str | None = None
                    if self.auto_git_commit and (final_writes or final_deletes):
                        tier_label = "tier-2" if merged_files else "tier-1"
                        git_sha = _git_commit_vault(
                            self.vault_dir,
                            f"vault({tier_label}): rev {new_rev} from {staged.run_id}",
                        )

                    tier: CommitTier = "tier-2" if merged_files else "tier-1"
                    committed_paths = tuple(sorted({*final_writes.keys(), *final_deletes}))
                    return CommitOutcome(
                        tier=tier,
                        committed=True,
                        base_rev=staged.base_rev,
                        live_rev=live_rev,
                        new_rev=new_rev,
                        files_committed=committed_paths,
                        merged_files=tuple(sorted(merged_files)),
                        intents_applied=len(applied),
                        reason=(
                            "Validated Tier 2 additive merge committed"
                            if merged_files
                            else "Disjoint Tier 1 commit succeeded"
                        ),
                        git_commit_sha=git_sha,
                    )


def run_turn_with_stale_retry(
    *,
    assembler: WorkspaceAssembler,
    commit_gate: VaultCommitGate,
    run_id: str,
    stage: str,
    turn_fn: Callable[[StagedWorkspace], Sequence[WriteIntent]],
    ledger_context: dict[str, Any] | None = None,
    copy_method_readonly: bool = True,
) -> tuple[CommitOutcome, int]:
    """Run a turn against a staged workspace with at most one automatic stale-snapshot retry.

    Returns (final_outcome, attempts_executed).
    """
    attempts = 0
    for allow_retry in (True, False):
        attempts += 1
        staged = assembler.stage(
            run_id=run_id,
            stage=stage,
            ledger_context=ledger_context,
            copy_method_readonly=copy_method_readonly,
        )
        try:
            intents = list(turn_fn(staged))
            outcome = commit_gate.commit(
                staged,
                write_intents=intents,
                allow_stale_retry=allow_retry,
            )
            if outcome.tier != "retry-needed":
                return outcome, attempts
        finally:
            staged.cleanup()

    raise RuntimeError("unreachable")
