"""Staged ICM workspace assembler with snapshot isolation and file hashing."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
from typing import Any

import psycopg

from finance_bot.config import default_run_dir

# Shared 64-bit Postgres advisory lock key for Vault snapshot & commit gate.
VAULT_ADVISORY_LOCK_KEY: int = 0x5641554C54

# Top-level directories inside a staged workspace or Vault that are never
# treated as user Vault content.
NON_VAULT_TOP_LEVEL: frozenset[str] = frozenset(
    {
        "method",
        "context",
        ".git",
        "__pycache__",
        ".pytest_cache",
    }
)


def sha256_bytes(data: bytes) -> str:
    """Return hex SHA-256 digest of bytes."""
    return hashlib.sha256(data).hexdigest()


def snapshot_vault_tree(root: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Return (rel_path -> sha256, rel_path -> utf8_text) for all Vault files under root."""
    hashes: dict[str, str] = {}
    contents: dict[str, str] = {}
    if not root.exists():
        return hashes, contents

    for dirpath, dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        rel_dir = current.relative_to(root)
        # Prune ignored top-level directories and any __pycache__/.git subdirs
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in {".git", "__pycache__", ".pytest_cache"}
            and not (rel_dir == Path(".") and d in NON_VAULT_TOP_LEVEL)
        )
        for filename in sorted(filenames):
            if filename.endswith(".pyc") or filename == ".DS_Store":
                continue
            full_path = current / filename
            if not full_path.is_file():
                continue
            rel_posix = full_path.relative_to(root).as_posix()
            raw = full_path.read_bytes()
            hashes[rel_posix] = sha256_bytes(raw)
            contents[rel_posix] = raw.decode("utf-8")

    return hashes, contents


def _chmod_readonly_tree(root: Path) -> None:
    """Make all files and directories under root read-only."""
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        for name in filenames:
            p = Path(dirpath) / name
            mode = p.stat().st_mode
            os.chmod(p, mode & ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH)
        for name in dirnames:
            p = Path(dirpath) / name
            mode = p.stat().st_mode
            os.chmod(p, mode & ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH)
    mode = root.stat().st_mode
    os.chmod(root, mode & ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH)


def _chmod_writable_tree(root: Path) -> None:
    """Restore owner write/exec bits so shutil.rmtree can remove read-only subtrees."""
    if not root.exists():
        return
    for dirpath, dirnames, filenames in os.walk(root, topdown=True):
        os.chmod(dirpath, stat.S_IRWXU)
        for name in dirnames:
            os.chmod(Path(dirpath) / name, stat.S_IRWXU)
        for name in filenames:
            os.chmod(Path(dirpath) / name, stat.S_IRUSR | stat.S_IWUSR)


@dataclass(frozen=True)
class WorkspaceDiff:
    """Vault file changes produced inside a staged workspace during a turn."""

    added: dict[str, str]
    modified: dict[str, str]
    deleted: tuple[str, ...]

    @property
    def is_empty(self) -> bool:
        return not self.added and not self.modified and not self.deleted

    @property
    def touched_paths(self) -> tuple[str, ...]:
        return tuple(sorted({*self.added.keys(), *self.modified.keys(), *self.deleted}))


@dataclass
class StagedWorkspace:
    """Per-turn ephemeral ICM workspace with frozen Vault snapshot metadata."""

    run_id: str
    stage: str
    staged_dir: Path
    base_rev: int
    base_hashes: dict[str, str]
    base_contents: dict[str, str]
    method_mounted_ro: bool = False

    def compute_diff(self) -> WorkspaceDiff:
        """Compare current staged Vault files against staging-time base hashes."""
        current_hashes, current_contents = snapshot_vault_tree(self.staged_dir)
        added: dict[str, str] = {}
        modified: dict[str, str] = {}
        deleted: list[str] = []

        for rel_path, cur_hash in current_hashes.items():
            if rel_path not in self.base_hashes:
                added[rel_path] = current_contents[rel_path]
            elif self.base_hashes[rel_path] != cur_hash:
                modified[rel_path] = current_contents[rel_path]

        for rel_path in sorted(self.base_hashes):
            if rel_path not in current_hashes:
                deleted.append(rel_path)

        return WorkspaceDiff(
            added=added,
            modified=modified,
            deleted=tuple(deleted),
        )

    def cleanup(self) -> None:
        """Remove the ephemeral staged workspace directory."""
        if not self.staged_dir.exists():
            return
        _chmod_writable_tree(self.staged_dir)
        shutil.rmtree(self.staged_dir, ignore_errors=False)


class WorkspaceAssembler:
    """Assembles ephemeral per-turn staged ICM workspaces from Method, Vault, and Postgres."""

    def __init__(
        self,
        *,
        vault_dir: Path | str,
        method_dir: Path | str,
        admin_dsn: str,
        staging_root: Path | str | None = None,
    ) -> None:
        self.vault_dir = Path(vault_dir).resolve()
        self.method_dir = Path(method_dir).resolve()
        self.admin_dsn = admin_dsn
        if staging_root is not None:
            self.staging_root: Path | None = Path(staging_root).resolve()
        else:
            run_dir = default_run_dir()
            self.staging_root = (run_dir / "workspaces") if run_dir is not None else None

    def stage(
        self,
        *,
        run_id: str,
        stage: str = "chat",
        ledger_context: dict[str, Any] | None = None,
        copy_method_readonly: bool = True,
    ) -> StagedWorkspace:
        """Snapshot Vault + Method + projected ledger context into an ephemeral workspace."""
        if self.staging_root is not None:
            self.staging_root.mkdir(parents=True, exist_ok=True)
            staged_dir = Path(
                tempfile.mkdtemp(prefix=f"icm-{run_id}-", dir=str(self.staging_root))
            )
        else:
            staged_dir = Path(tempfile.mkdtemp(prefix=f"icm-{run_id}-"))

        try:
            # Acquire Postgres advisory lock briefly to read consistent rev + Vault snapshot.
            with psycopg.connect(self.admin_dsn) as conn:
                with conn.transaction():
                    conn.execute(
                        "SELECT pg_advisory_xact_lock(%s)",
                        (VAULT_ADVISORY_LOCK_KEY,),
                    )
                    row = conn.execute(
                        "SELECT rev FROM vault_state WHERE id = 1"
                    ).fetchone()
                    base_rev = int(row[0]) if row is not None else 0

                    base_hashes, base_contents = snapshot_vault_tree(self.vault_dir)
                    for rel_path, content in base_contents.items():
                        dest = staged_dir / rel_path
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_text(content, encoding="utf-8")

            # Assemble read-only Method tree (either copied read-only or empty mountpoint for Docker)
            method_dest = staged_dir / "method"
            if copy_method_readonly:
                shutil.copytree(
                    self.method_dir,
                    method_dest,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
                )
                _chmod_readonly_tree(method_dest)
            else:
                method_dest.mkdir(parents=True, exist_ok=True)

            # Write projected ledger context with zero host paths
            context_dir = staged_dir / "context"
            context_dir.mkdir(parents=True, exist_ok=True)
            projected = {
                "run_id": run_id,
                "stage": stage,
                "vault_rev": base_rev,
                "ledger": ledger_context or {},
            }
            ctx_file = context_dir / "ledger_context.json"
            ctx_file.write_text(
                json.dumps(projected, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            _chmod_readonly_tree(context_dir)

            return StagedWorkspace(
                run_id=run_id,
                stage=stage,
                staged_dir=staged_dir,
                base_rev=base_rev,
                base_hashes=base_hashes,
                base_contents=base_contents,
                method_mounted_ro=not copy_method_readonly,
            )
        except Exception:
            _chmod_writable_tree(staged_dir)
            shutil.rmtree(staged_dir, ignore_errors=True)
            raise
