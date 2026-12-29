"""Tests for the SandboxRuntime adapter (LocalSubprocessRuntime and DockerSandboxRuntime)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from finance_bot.db.migrations import apply_migrations
from finance_bot.sandbox import (
    DockerSandboxRuntime,
    ExecResult,
    LocalSubprocessRuntime,
    SandboxRuntime,
    detect_docker_oci_runtime,
)
from finance_bot.uds import HostToolServer
from finance_bot.workspace import WorkspaceAssembler

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_VAULT = REPO_ROOT / "examples" / "vault"
METHOD_DIR = REPO_ROOT / "method"


def _docker_python_image_available(image: str = "python:3.12-slim") -> bool:
    try:
        res = subprocess.run(
            ["docker", "image", "inspect", image],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return res.returncode == 0
    except Exception:
        return False


def test_local_subprocess_runtime_strips_host_secrets_and_calls_uds_tool(
    isolated_pg_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    vault_dir = tmp_path / "vault"
    shutil.copytree(EXAMPLE_VAULT, vault_dir)

    monkeypatch.setenv("PLAID_SECRET", "canary-plaid-secret-xyz")
    monkeypatch.setenv("GEMINI_API_KEY", "canary-gemini-key-xyz")
    monkeypatch.setenv("DATABASE_URL", "postgresql://secret:secret@host/db")

    assembler = WorkspaceAssembler(
        vault_dir=vault_dir,
        method_dir=METHOD_DIR,
        admin_dsn=isolated_pg_db.admin_dsn,
        staging_root=tmp_path / "staging",
    )
    staged = assembler.stage(run_id="run-local-1", stage="chat")
    sock_path = tmp_path / "sock" / "tool.sock"
    runtime: SandboxRuntime = LocalSubprocessRuntime()

    try:
        with HostToolServer(
            socket_path=sock_path,
            admin_dsn=isolated_pg_db.admin_dsn,
            ro_dsn=isolated_pg_db.ro_dsn,
            run_id="run-local-1",
        ):
            with runtime.open_session(staged.staged_dir, sock_path) as session:
                env_res = session.exec(
                    [sys.executable, "-c", "import os, json; print(json.dumps(dict(os.environ)))"]
                )
                assert isinstance(env_res, ExecResult)
                assert env_res.returncode == 0
                env_dump = json.loads(env_res.stdout)
                assert "PLAID_SECRET" not in env_dump
                assert "GEMINI_API_KEY" not in env_dump
                assert "DATABASE_URL" not in env_dump
                assert env_dump["FINANCE_TOOL_SOCKET"] == str(sock_path)
                assert env_dump["HOME"] == str(staged.staged_dir)

                # Call stdlib CLI tool over UDS from inside workspace
                tool_res = session.exec(
                    [sys.executable, "method/_tools/ledger_query.py", "accounts"]
                )
                assert tool_res.returncode == 0, tool_res.stderr
                payload = json.loads(tool_res.stdout)
                assert payload["accounts"] == []

                # Timeout handling
                to_res = session.exec(
                    [sys.executable, "-c", "import time; time.sleep(5)"],
                    timeout=0.2,
                )
                assert to_res.timed_out is True
                assert to_res.returncode == 124
    finally:
        staged.cleanup()


def test_detect_docker_oci_runtime_prefers_runsc_and_falls_back_to_runc() -> None:
    assert detect_docker_oci_runtime(runtimes_output="map[runc:{} runsc:{}]") == "runsc"
    assert detect_docker_oci_runtime(runtimes_output="map[io.containerd.runc.v2:{} runc:{}]") == "runc"
    assert detect_docker_oci_runtime(runtimes_output="") == "runc"


@pytest.mark.skipif(
    not _docker_python_image_available("python:3.12-slim"),
    reason="Docker daemon or python:3.12-slim image not available",
)
def test_docker_sandbox_runtime_container_per_turn_isolation_and_uds_access(
    isolated_pg_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    vault_dir = tmp_path / "vault"
    shutil.copytree(EXAMPLE_VAULT, vault_dir)

    monkeypatch.setenv("PLAID_SECRET", "canary-docker-secret")

    assembler = WorkspaceAssembler(
        vault_dir=vault_dir,
        method_dir=METHOD_DIR,
        admin_dsn=isolated_pg_db.admin_dsn,
        staging_root=tmp_path / "staging",
    )
    staged = assembler.stage(
        run_id="run-docker-1",
        stage="chat",
        copy_method_readonly=False,
    )
    sock_dir = tmp_path / "sock"
    sock_path = sock_dir / "tool.sock"
    runtime = DockerSandboxRuntime(image="python:3.12-slim")

    container_id: str | None = None
    try:
        with HostToolServer(
            socket_path=sock_path,
            admin_dsn=isolated_pg_db.admin_dsn,
            ro_dsn=isolated_pg_db.ro_dsn,
            run_id="run-docker-1",
        ):
            with runtime.open_session(
                staged.staged_dir,
                sock_path,
                method_dir=METHOD_DIR,
            ) as session:
                container_id = getattr(session, "container_id", None)
                assert container_id

                # Two exec calls share the exact same ephemeral container (one container per turn)
                h1 = session.exec(["hostname"])
                h2 = session.exec(["hostname"])
                assert h1.returncode == 0 and h2.returncode == 0
                assert h1.stdout.strip() == h2.stdout.strip()

                # Host secrets are not leaked
                env_res = session.exec(
                    ["python3", "-c", "import os; print('PLAID_SECRET' in os.environ)"]
                )
                assert env_res.returncode == 0
                assert env_res.stdout.strip() == "False"

                # Read-only method/ bind mount prevents tampering
                ro_res = session.exec(
                    [
                        "python3",
                        "-c",
                        "open('/workspace/method/AGENTS.md', 'a').write('x')",
                    ]
                )
                assert ro_res.returncode != 0

                # --network=none blocks outbound TCP connections
                net_res = session.exec(
                    [
                        "python3",
                        "-c",
                        "import socket; s=socket.create_connection(('1.1.1.1', 80), timeout=1)",
                    ]
                )
                assert net_res.returncode != 0

                # UDS tool call succeeds over bind-mounted socket
                uds_res = session.exec(
                    ["python3", "method/_tools/ledger_query.py", "accounts"]
                )
                assert uds_res.returncode == 0, uds_res.stderr
                assert json.loads(uds_res.stdout)["accounts"] == []

        # Container is cleaned up on session exit
        inspect = subprocess.run(
            ["docker", "inspect", container_id],
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert inspect.returncode != 0
    finally:
        staged.cleanup()
