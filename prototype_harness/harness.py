"""THROWAWAY PROTOTYPE — Core folder-agent harness, UDS helper, sandbox adapter, and 3-tier Vault commit gate.

Stdlib-only Python prototype empirically testing ADR 0001 and ADR 0002.
"""

from __future__ import annotations

import difflib
import hashlib
import http.server
import json
import os
import re
import shutil
import socketserver
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable


# ---------------------------------------------------------------------------
# 1. Scratch Ledger Store (simulating Postgres + advisory lock + audit trail)
# ---------------------------------------------------------------------------

class ScratchLedger:
    """In-memory/temp SQLite stand-in for Postgres ACID ledger + advisory lock."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._lock = threading.RLock()
        self.vault_advisory_lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE transactions (
                    txn_id TEXT PRIMARY KEY,
                    merchant TEXT NOT NULL,
                    amount_cents INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    category TEXT,
                    annotation TEXT,
                    updated_by TEXT
                );
                CREATE TABLE audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    run_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    detail TEXT NOT NULL
                );
                CREATE TABLE conflict_proposals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    run_id TEXT NOT NULL,
                    base_rev INTEGER NOT NULL,
                    current_rev INTEGER NOT NULL,
                    file_path TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    diff_text TEXT NOT NULL,
                    discord_thread_payload TEXT NOT NULL
                );
                """
            )
            self._conn.executemany(
                "INSERT INTO transactions VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    ("txn_001", "COSTCO GAS #1142", -5420, "posted", None, None, "plaid_sync"),
                    ("txn_002", "NETFLIX.COM", -1599, "posted", None, None, "plaid_sync"),
                    ("txn_003", "AMZN Mktp US*2K9", -4210, "posted", "Uncategorized", None, "plaid_sync"),
                    ("txn_004", "AMZN Mktp US*7R1", -1899, "posted", "Uncategorized", None, "plaid_sync"),
                    ("txn_005", "STARBUCKS #4401", -675, "posted", "Coffee", None, "plaid_sync"),
                    ("txn_006", "LOCAL ROASTERS'; DROP TABLE transactions;--", -850, "posted", None, None, "plaid_sync"),
                ],
            )
            self._conn.commit()

    def list_txns(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM transactions ORDER BY txn_id").fetchall()
            return [dict(r) for r in rows]

    def annotate(self, txn_id: str, category: str, note: str, run_id: str) -> dict:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE transactions SET category=?, annotation=?, updated_by=? WHERE txn_id=?",
                (category, note, run_id, txn_id),
            )
            self._conn.execute(
                "INSERT INTO audit_log (ts, run_id, action, detail) VALUES (?, ?, ?, ?)",
                (time.time(), run_id, "db.annotate", json.dumps({"txn_id": txn_id, "category": category, "note": note})),
            )
            self._conn.commit()
            return {"updated": cur.rowcount, "txn_id": txn_id, "category": category}

    def bulk_reclassify(self, merchant_prefix: str, category: str, run_id: str) -> dict:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE transactions SET category=?, updated_by=? WHERE merchant LIKE ?",
                (category, run_id, f"{merchant_prefix}%"),
            )
            self._conn.execute(
                "INSERT INTO audit_log (ts, run_id, action, detail) VALUES (?, ?, ?, ?)",
                (
                    time.time(),
                    run_id,
                    "db.bulk_reclassify",
                    json.dumps({"merchant_prefix": merchant_prefix, "category": category, "rows": cur.rowcount}),
                ),
            )
            self._conn.commit()
            return {"updated": cur.rowcount, "merchant_prefix": merchant_prefix, "category": category}

    def readonly_sql(self, query: str, row_cap: int = 50) -> dict:
        # Separate read-only SQLite connection (simulating read-only Postgres role + READ ONLY txn)
        ro_uri = f"file:{self.db_path}?mode=ro"
        conn = sqlite3.connect(ro_uri, uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only = ON;")
            cur = conn.execute(query)
            rows = [dict(r) for r in cur.fetchmany(row_cap)]
            return {"rows": rows, "capped_at": row_cap}
        finally:
            conn.close()

    def log_audit(self, run_id: str, action: str, detail: dict) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO audit_log (ts, run_id, action, detail) VALUES (?, ?, ?, ?)",
                (time.time(), run_id, action, json.dumps(detail)),
            )
            self._conn.commit()

    def record_conflict(
        self,
        run_id: str,
        base_rev: int,
        current_rev: int,
        file_path: str,
        reason: str,
        diff_text: str,
        discord_payload: dict,
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO conflict_proposals
                   (ts, run_id, base_rev, current_rev, file_path, reason, diff_text, discord_thread_payload)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    time.time(),
                    run_id,
                    base_rev,
                    current_rev,
                    file_path,
                    reason,
                    diff_text,
                    json.dumps(discord_payload),
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def get_audit_log(self) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._conn.execute("SELECT * FROM audit_log ORDER BY id").fetchall()]

    def get_conflicts(self) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._conn.execute("SELECT * FROM conflict_proposals ORDER BY id").fetchall()]

    def close(self) -> None:
        self._conn.close()


# ---------------------------------------------------------------------------
# 2. Host HTTP-over-Unix-Domain-Socket Helper
# ---------------------------------------------------------------------------

class ThreadingUnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class HostUDSServer:
    """Host-side mediated helper exposing transactional ledger ops over HTTP-over-UDS."""

    def __init__(self, sock_path: Path, ledger: ScratchLedger):
        self.sock_path = sock_path
        self.ledger = ledger
        if sock_path.exists():
            sock_path.unlink()

        class Handler(http.server.BaseHTTPRequestHandler):
            # Avoid reverse DNS lookup on Unix sockets
            def address_string(self):
                return "uds-client"

            def log_message(self, format, *args):
                pass  # Quiet during prototype runs

            def _send_json(self, status: int, body: dict):
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == "/ops/list-txns":
                    self._send_json(200, {"transactions": ledger.list_txns()})
                else:
                    self._send_json(404, {"error": f"unknown endpoint {self.path}"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                try:
                    if self.path == "/ops/annotate":
                        res = ledger.annotate(
                            payload["txn_id"], payload["category"], payload["note"], payload.get("run_id", "unknown")
                        )
                        self._send_json(200, res)
                    elif self.path == "/ops/bulk-reclassify":
                        res = ledger.bulk_reclassify(
                            payload["merchant"], payload["category"], payload.get("run_id", "unknown")
                        )
                        self._send_json(200, res)
                    elif self.path == "/ops/sql":
                        res = ledger.readonly_sql(payload["query"])
                        self._send_json(200, res)
                    else:
                        self._send_json(404, {"error": f"unknown endpoint {self.path}"})
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})

        self._server = ThreadingUnixHTTPServer(str(sock_path), Handler)
        # Empirical finding: container UID may differ from host UID; socket needs rw perms for container
        os.chmod(sock_path, 0o666)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self.sock_path.exists():
            self.sock_path.unlink()


# ---------------------------------------------------------------------------
# 3. Sandbox Runtime Adapter (Local Subprocess vs. Docker runsc/runc)
# ---------------------------------------------------------------------------

@dataclass
class SandboxResult:
    returncode: int
    stdout: str
    stderr: str
    runtime_used: str
    elapsed_ms: float


class SandboxRuntime:
    def run_cmd(self, staged_dir: Path, method_dir: Path, sock_path: Path, args: list[str]) -> SandboxResult:
        raise NotImplementedError


class LocalSubprocessRuntime(SandboxRuntime):
    """Fast local fallback with stripped environment (zero host secrets)."""

    def run_cmd(self, staged_dir: Path, method_dir: Path, sock_path: Path, args: list[str]) -> SandboxResult:
        t0 = time.perf_counter()
        clean_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "FINANCE_UDS_SOCK": str(sock_path),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        proc = subprocess.run(
            args,
            cwd=str(staged_dir),
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        return SandboxResult(
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            runtime_used="local-subprocess",
            elapsed_ms=(time.perf_counter() - t0) * 1000,
        )


class DockerSandboxRuntime(SandboxRuntime):
    """Ephemeral Docker container (--network=none, --read-only, runsc if available else runc)."""

    def __init__(self, image: str = "python:3.12-slim"):
        self.image = image
        self.oci_runtime = self._detect_oci_runtime()

    @staticmethod
    def _detect_oci_runtime() -> str:
        try:
            out = subprocess.check_output(
                ["docker", "info", "--format", "{{.Runtimes}}"], text=True, stderr=subprocess.DEVNULL
            )
            if "runsc" in out:
                return "runsc"
        except Exception:
            pass
        return "runc"

    def run_cmd(self, staged_dir: Path, method_dir: Path, sock_path: Path, args: list[str]) -> SandboxResult:
        t0 = time.perf_counter()
        docker_cmd = [
            "docker",
            "run",
            "--rm",
            f"--runtime={self.oci_runtime}",
            "--network=none",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid",
            "-v",
            f"{staged_dir}:/workspace:rw",
            "-v",
            f"{method_dir}:/workspace/method:ro",
            "-v",
            f"{sock_path.parent}:/run/finance:rw",
            "-e",
            "FINANCE_UDS_SOCK=/run/finance/helper.sock",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
            "-w",
            "/workspace",
            self.image,
            *args,
        ]
        proc = subprocess.run(docker_cmd, capture_output=True, text=True, timeout=30)
        return SandboxResult(
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            runtime_used=f"docker:{self.oci_runtime}",
            elapsed_ms=(time.perf_counter() - t0) * 1000,
        )


# ---------------------------------------------------------------------------
# 4. Vault, Staged Workspace Assembly, check.md Validator, 3-Tier Commit Gate
# ---------------------------------------------------------------------------

PATTERN_LINE_RE = re.compile(r"^- match:\s*(?P<match>[^|]+?)\s*\|\s*category:\s*(?P<cat>[^|]+?)\s*\|\s*note:\s*(?P<note>.+)$")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _snapshot_tree(root: Path, exclude_prefixes: tuple[str, ...] = ("method/", "ledger_slice.json")) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if any(rel == ex or rel.startswith(ex) for ex in exclude_prefixes):
            continue
        hashes[rel] = _sha256(p)
    return hashes


def _set_readonly_recursive(root: Path, readonly: bool) -> None:
    for p in root.rglob("*"):
        mode = p.stat().st_mode
        if readonly:
            p.chmod(mode & ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH)
        else:
            p.chmod(mode | stat.S_IWUSR)
    mode = root.stat().st_mode
    root.chmod((mode & ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH) if readonly else (mode | stat.S_IWUSR))


@dataclass
class StagedWorkspace:
    run_id: str
    stage: str
    staged_dir: Path
    base_rev: int
    base_hashes: dict[str, str]
    base_contents: dict[str, str]


@dataclass
class CommitOutcome:
    tier: str  # "no-op" | "tier-1" | "tier-2" | "tier-3"
    committed: bool
    new_rev: int
    files_committed: list[str] = field(default_factory=list)
    reason: str = ""
    discord_conflict_payload: dict | None = None


class VaultManager:
    def __init__(self, vault_dir: Path, method_dir: Path, ledger: ScratchLedger):
        self.vault_dir = vault_dir
        self.method_dir = method_dir
        self.ledger = ledger
        self.rev = 1
        self._seed_initial_vault()

    def _seed_initial_vault(self) -> None:
        (self.vault_dir / "_meta").mkdir(parents=True, exist_ok=True)
        (self.vault_dir / "budget").mkdir(parents=True, exist_ok=True)
        (self.vault_dir / "patterns").mkdir(parents=True, exist_ok=True)

        (self.vault_dir / "_meta/keep-out.txt").write_text(
            "SECRET_\nPLAID_\nDISCORD_TOKEN\n", encoding="utf-8"
        )
        (self.vault_dir / "budget/categories.md").write_text(
            "# Budget Categories\n\n"
            "- Groceries\n"
            "- Gas\n"
            "- Subscriptions\n"
            "- Coffee\n"
            "- Household Supplies\n"
            "- Dining Out\n",
            encoding="utf-8",
        )
        (self.vault_dir / "patterns/coffee-shops.md").write_text(
            "# Recognition Patterns: Coffee Shops\n\n"
            "- match: STARBUCKS | category: Coffee | note: Daily coffee\n",
            encoding="utf-8",
        )
        (self.vault_dir / "patterns/amazon.md").write_text(
            "# Recognition Patterns: Amazon\n\n"
            "- match: AMZN Mktp US | category: Uncategorized | note: Ask user per order\n",
            encoding="utf-8",
        )

    def stage_workspace(self, run_id: str, stage: str, runtime_kind: str) -> StagedWorkspace:
        with self.ledger.vault_advisory_lock:
            staged_dir = Path(tempfile.mkdtemp(prefix=f"icm_stage_{run_id}_"))
            # Copy Vault files into staged ICM root
            for sub in ("_meta", "budget", "patterns"):
                shutil.copytree(self.vault_dir / sub, staged_dir / sub)
            # Project current ledger slice
            (staged_dir / "ledger_slice.json").write_text(
                json.dumps(self.ledger.list_txns(), indent=2), encoding="utf-8"
            )
            # For local runtime, copy method/ and mark read-only; for Docker, create empty mount point
            if runtime_kind == "docker":
                (staged_dir / "method").mkdir(exist_ok=True)
            else:
                shutil.copytree(self.method_dir, staged_dir / "method")
                _set_readonly_recursive(staged_dir / "method", readonly=True)

            base_hashes = _snapshot_tree(staged_dir)
            base_contents = {
                rel: (staged_dir / rel).read_text(encoding="utf-8") for rel in base_hashes
            }
            return StagedWorkspace(
                run_id=run_id,
                stage=stage,
                staged_dir=staged_dir,
                base_rev=self.rev,
                base_hashes=base_hashes,
                base_contents=base_contents,
            )

    def cleanup_workspace(self, staged: StagedWorkspace) -> None:
        method_copy = staged.staged_dir / "method"
        if method_copy.exists() and any(method_copy.iterdir()):
            try:
                _set_readonly_recursive(method_copy, readonly=False)
            except Exception:
                pass
        shutil.rmtree(staged.staged_dir, ignore_errors=True)

    @staticmethod
    def validate_tree(root: Path) -> list[str]:
        """Enforces method/stages/check.md invariants on a complete candidate Vault tree."""
        errors: list[str] = []
        keep_out_path = root / "_meta/keep-out.txt"
        forbidden = [
            line.strip()
            for line in keep_out_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ] if keep_out_path.exists() else []

        cat_path = root / "budget/categories.md"
        allowed_categories = set()
        if cat_path.exists():
            for line in cat_path.read_text(encoding="utf-8").splitlines():
                if line.startswith("- "):
                    allowed_categories.add(line[2:].strip())
        # Allow "Uncategorized" as the built-in sentinel
        allowed_categories.add("Uncategorized")

        for p in sorted(root.rglob("*.md")):
            rel = p.relative_to(root).as_posix()
            text = p.read_text(encoding="utf-8")
            for secret_marker in forbidden:
                if secret_marker in text:
                    errors.append(f"{rel}: contains forbidden keep-out marker '{secret_marker}'")

            if rel.startswith("patterns/"):
                seen_keys: dict[str, str] = {}
                pattern_count = 0
                for lineno, line in enumerate(text.splitlines(), 1):
                    if not line.startswith("- "):
                        continue
                    m = PATTERN_LINE_RE.match(line)
                    if not m:
                        errors.append(f"{rel}:{lineno}: invalid pattern line format")
                        continue
                    pattern_count += 1
                    key = m.group("match").strip().upper()
                    cat = m.group("cat").strip()
                    if cat not in allowed_categories:
                        errors.append(
                            f"{rel}:{lineno}: category '{cat}' does not exist in live budget/categories.md"
                        )
                    if key in seen_keys and seen_keys[key] != cat:
                        errors.append(
                            f"{rel}:{lineno}: contradictory duplicate match '{key}' ({seen_keys[key]} vs {cat})"
                        )
                    seen_keys[key] = cat
                if pattern_count == 0:
                    errors.append(f"{rel}: pattern file must contain at least one pattern entry")
        return errors

    @staticmethod
    def _try_additive_merge(base: str, live: str, cand: str) -> str | None:
        """Tier 2 structural merge: succeeds only if both sides strictly appended distinct lines to base."""
        if not live.startswith(base) or not cand.startswith(base):
            return None
        live_added = [ln for ln in live[len(base):].splitlines() if ln.strip()]
        cand_added = [ln for ln in cand[len(base):].splitlines() if ln.strip()]
        if not live_added or not cand_added:
            return None
        # Check for conflicting match keys between appended lines
        def extract_keys(lines: list[str]) -> dict[str, str]:
            out = {}
            for ln in lines:
                m = PATTERN_LINE_RE.match(ln)
                if m:
                    out[m.group("match").strip().upper()] = m.group("cat").strip()
            return out

        live_keys = extract_keys(live_added)
        cand_keys = extract_keys(cand_added)
        for k, cat in cand_keys.items():
            if k in live_keys and live_keys[k] != cat:
                return None

        merged_lines = base.rstrip("\n").splitlines() + live_added + [ln for ln in cand_added if ln not in live_added]
        return "\n".join(merged_lines) + "\n"

    def commit_workspace(self, staged: StagedWorkspace) -> CommitOutcome:
        """Serialized commit gate under Postgres advisory lock with 3-tier conflict ladder."""
        with self.ledger.vault_advisory_lock:
            cand_hashes = _snapshot_tree(staged.staged_dir)
            touched = sorted(
                rel
                for rel in set(cand_hashes) | set(staged.base_hashes)
                if cand_hashes.get(rel) != staged.base_hashes.get(rel)
            )
            if not touched:
                return CommitOutcome(tier="no-op", committed=True, new_rev=self.rev, reason="No Vault files modified")

            live_hashes = _snapshot_tree(self.vault_dir)
            merged_files: dict[str, str] = {}
            used_tier2 = False

            for rel in touched:
                cand_path = staged.staged_dir / rel
                if not cand_path.exists():
                    # Deletions treated conservatively as Tier 3 if file drifted
                    if live_hashes.get(rel) != staged.base_hashes.get(rel):
                        return self._park_tier3(staged, rel, "Concurrent edit vs delete", "", "")
                    continue

                cand_text = cand_path.read_text(encoding="utf-8")
                live_hash = live_hashes.get(rel)
                base_hash = staged.base_hashes.get(rel)

                if live_hash == base_hash:
                    # Tier 1: file untouched in live Vault since snapshot
                    merged_files[rel] = cand_text
                else:
                    # Same file changed in live Vault -> try Tier 2 additive merge
                    live_text = (self.vault_dir / rel).read_text(encoding="utf-8") if live_hash else ""
                    base_text = staged.base_contents.get(rel, "")
                    merged = self._try_additive_merge(base_text, live_text, cand_text)
                    if merged is None:
                        return self._park_tier3(
                            staged,
                            rel,
                            f"Semantic conflict on {rel} (base rev {staged.base_rev} -> live rev {self.rev})",
                            live_text,
                            cand_text,
                        )
                    merged_files[rel] = merged
                    used_tier2 = True

            # Validate the *combined live Vault + merged_files* against check.md BEFORE writing!
            with tempfile.TemporaryDirectory(prefix="icm_validate_") as tmp:
                tmp_root = Path(tmp)
                for sub in ("_meta", "budget", "patterns"):
                    shutil.copytree(self.vault_dir / sub, tmp_root / sub)
                for rel, content in merged_files.items():
                    dest = tmp_root / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_text(content, encoding="utf-8")

                errors = self.validate_tree(tmp_root)
                if errors:
                    first_rel = touched[0]
                    live_text = (self.vault_dir / first_rel).read_text(encoding="utf-8") if (self.vault_dir / first_rel).exists() else ""
                    return self._park_tier3(
                        staged,
                        first_rel,
                        "check.md validation failed against live Vault: " + "; ".join(errors),
                        live_text,
                        merged_files[first_rel],
                    )

            # Atomic apply & bump revision
            for rel, content in merged_files.items():
                dest = self.vault_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content, encoding="utf-8")

            self.rev += 1
            tier = "tier-2" if used_tier2 else "tier-1"
            self.ledger.log_audit(
                staged.run_id,
                f"vault.commit.{tier}",
                {"base_rev": staged.base_rev, "new_rev": self.rev, "files": list(merged_files.keys())},
            )
            return CommitOutcome(
                tier=tier,
                committed=True,
                new_rev=self.rev,
                files_committed=list(merged_files.keys()),
                reason="Validated additive merge committed" if used_tier2 else "Disjoint OCC auto-commit",
            )

    def _park_tier3(
        self, staged: StagedWorkspace, rel: str, reason: str, live_text: str, cand_text: str
    ) -> CommitOutcome:
        diff_text = "".join(
            difflib.unified_diff(
                live_text.splitlines(keepends=True),
                cand_text.splitlines(keepends=True),
                fromfile=f"live/{rel} (rev {self.rev})",
                tofile=f"proposed/{rel} (from {staged.run_id}, base rev {staged.base_rev})",
            )
        )
        discord_payload = {
            "thread_title": f"[Conflict] Vault rule collision on {rel}",
            "run_id": staged.run_id,
            "base_rev": staged.base_rev,
            "live_rev": self.rev,
            "reason": reason,
            "diff": diff_text,
            "actions": ["Keep Live", "Apply Proposed", "Edit Manually"],
        }
        proposal_id = self.ledger.record_conflict(
            staged.run_id, staged.base_rev, self.rev, rel, reason, diff_text, discord_payload
        )
        self.ledger.log_audit(
            staged.run_id,
            "vault.commit.tier-3.parked",
            {"proposal_id": proposal_id, "file": rel, "reason": reason},
        )
        return CommitOutcome(
            tier="tier-3",
            committed=False,
            new_rev=self.rev,
            reason=reason,
            discord_conflict_payload=discord_payload,
        )

    def external_midflight_edit(self, rel: str, new_content: str, actor: str = "external-admin") -> int:
        """Simulates a critical mid-flight Vault rule update outside an active session."""
        with self.ledger.vault_advisory_lock:
            dest = self.vault_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(new_content, encoding="utf-8")
            self.rev += 1
            self.ledger.log_audit(actor, "vault.external_update", {"file": rel, "new_rev": self.rev})
            return self.rev


# ---------------------------------------------------------------------------
# 5. Minimal Stateless Folder-Agent Harness Loop
# ---------------------------------------------------------------------------

@dataclass
class TurnTrace:
    run_id: str
    stage: str
    base_rev: int
    context_chars: int
    approx_tokens: int
    tool_results: list[SandboxResult]
    commit: CommitOutcome


class FolderAgentHarness:
    """Stateless host-side folder-navigation loop driving sandboxed tool runs."""

    def __init__(
        self,
        vault: VaultManager,
        runtime: SandboxRuntime,
        runtime_kind: str,
        sock_path: Path,
    ):
        self.vault = vault
        self.runtime = runtime
        self.runtime_kind = runtime_kind
        self.sock_path = sock_path

    def run_turn(
        self,
        run_id: str,
        stage: str,
        agent_logic: Callable[[StagedWorkspace, Callable[[list[str]], SandboxResult], str], None],
    ) -> TurnTrace:
        staged = self.vault.stage_workspace(run_id, stage, self.runtime_kind)
        tool_results: list[SandboxResult] = []
        try:
            # Progressive ICM context loading: Layer 0 (AGENTS.md) + Stage CONTEXT.md + budget/categories.md
            root_prompt = (self.vault.method_dir / "AGENTS.md").read_text(encoding="utf-8")
            stage_prompt = (self.vault.method_dir / f"stages/{stage}/CONTEXT.md").read_text(encoding="utf-8")
            categories_md = (staged.staged_dir / "budget/categories.md").read_text(encoding="utf-8")
            loaded_context = f"{root_prompt}\n---\n{stage_prompt}\n---\n{categories_md}"

            def exec_in_sandbox(cmd_args: list[str]) -> SandboxResult:
                res = self.runtime.run_cmd(staged.staged_dir, self.vault.method_dir, self.sock_path, cmd_args)
                tool_results.append(res)
                return res

            # Execute deterministic simulated LLM turn logic against the frozen staged workspace
            agent_logic(staged, exec_in_sandbox, loaded_context)

            # Submit staged mutations to the serialized Vault commit gate
            commit = self.vault.commit_workspace(staged)
            return TurnTrace(
                run_id=run_id,
                stage=stage,
                base_rev=staged.base_rev,
                context_chars=len(loaded_context),
                approx_tokens=max(1, len(loaded_context) // 4),
                tool_results=tool_results,
                commit=commit,
            )
        finally:
            self.vault.cleanup_workspace(staged)
