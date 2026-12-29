"""Sandbox runtime adapters (LocalSubprocessRuntime and DockerSandboxRuntime)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class ExecResult:
    """Result of a single command execution inside a sandbox session."""

    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False
    duration_ms: float = 0.0


@runtime_checkable
class SandboxSession(Protocol):
    """Per-turn sandbox execution session."""

    def exec(self, command: Sequence[str] | str, *, timeout: float = 30.0) -> ExecResult: ...

    def close(self) -> None: ...

    def __enter__(self) -> SandboxSession: ...

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None: ...


@runtime_checkable
class SandboxRuntime(Protocol):
    """Factory for per-turn sandbox sessions."""

    @property
    def name(self) -> str: ...

    def open_session(
        self,
        workspace_dir: Path,
        uds_socket_path: Path,
        *,
        method_dir: Path | None = None,
    ) -> SandboxSession: ...


def _build_sanitized_local_env(workspace_dir: Path, uds_socket_path: Path) -> dict[str, str]:
    """Return a minimal environment with zero host secrets."""
    py_bin = str(Path(sys.executable).resolve().parent)
    safe_path = f"{py_bin}:/usr/local/bin:/usr/bin:/bin"
    sock_str = str(uds_socket_path)
    return {
        "PATH": safe_path,
        "HOME": str(workspace_dir),
        "FINANCE_TOOL_SOCKET": sock_str,
        "FINANCE_UDS_SOCK": sock_str,
        "PYTHONDONTWRITEBYTECODE": "1",
    }


class LocalSubprocessSession:
    """Fast local subprocess session for CI/unit/integration tests."""

    def __init__(self, *, workspace_dir: Path, uds_socket_path: Path) -> None:
        self.workspace_dir = workspace_dir
        self.uds_socket_path = uds_socket_path
        self._env = _build_sanitized_local_env(workspace_dir, uds_socket_path)
        self._closed = False

    def exec(self, command: Sequence[str] | str, *, timeout: float = 30.0) -> ExecResult:
        if self._closed:
            raise RuntimeError("sandbox session is closed")
        start = time.monotonic()
        use_shell = isinstance(command, str)
        cmd_arg: str | list[str] = command if isinstance(command, str) else list(command)
        try:
            proc = subprocess.run(
                cmd_arg,
                cwd=str(self.workspace_dir),
                env=self._env,
                shell=use_shell,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            return ExecResult(
                returncode=proc.returncode,
                stdout=proc.stdout,
                stderr=proc.stderr,
                timed_out=False,
                duration_ms=(time.monotonic() - start) * 1000.0,
            )
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            return ExecResult(
                returncode=124,
                stdout=stdout,
                stderr=stderr,
                timed_out=True,
                duration_ms=(time.monotonic() - start) * 1000.0,
            )

    def close(self) -> None:
        self._closed = True

    def __enter__(self) -> LocalSubprocessSession:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class LocalSubprocessRuntime:
    """SandboxRuntime using sanitized local subprocesses inside workspace_dir."""

    @property
    def name(self) -> str:
        return "local-subprocess"

    def open_session(
        self,
        workspace_dir: Path,
        uds_socket_path: Path,
        *,
        method_dir: Path | None = None,
    ) -> LocalSubprocessSession:
        return LocalSubprocessSession(
            workspace_dir=Path(workspace_dir).resolve(),
            uds_socket_path=Path(uds_socket_path).resolve(),
        )


def detect_docker_oci_runtime(
    *,
    docker_bin: str = "docker",
    runtimes_output: str | None = None,
) -> str:
    """Auto-detect gVisor (`runsc`) via `docker info`, falling back to `runc`."""
    output = runtimes_output
    if output is None:
        try:
            proc = subprocess.run(
                [docker_bin, "info", "--format", "{{.Runtimes}}"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            output = proc.stdout if proc.returncode == 0 else ""
        except Exception:
            output = ""

    if re.search(r"\brunsc\b", output or ""):
        return "runsc"
    return "runc"


class DockerSandboxSession:
    """One-container-per-turn Docker sandbox session (`docker create/start/exec/rm -f`)."""

    def __init__(
        self,
        *,
        container_id: str,
        docker_bin: str = "docker",
    ) -> None:
        self.container_id = container_id
        self._docker_bin = docker_bin
        self._closed = False

    def exec(self, command: Sequence[str] | str, *, timeout: float = 30.0) -> ExecResult:
        if self._closed:
            raise RuntimeError("sandbox session is closed")
        start = time.monotonic()
        if isinstance(command, str):
            exec_cmd = [self._docker_bin, "exec", self.container_id, "sh", "-c", command]
        else:
            exec_cmd = [self._docker_bin, "exec", self.container_id, *list(command)]

        try:
            proc = subprocess.run(
                exec_cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            return ExecResult(
                returncode=proc.returncode,
                stdout=proc.stdout,
                stderr=proc.stderr,
                timed_out=False,
                duration_ms=(time.monotonic() - start) * 1000.0,
            )
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            return ExecResult(
                returncode=124,
                stdout=stdout,
                stderr=stderr,
                timed_out=True,
                duration_ms=(time.monotonic() - start) * 1000.0,
            )

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        subprocess.run(
            [self._docker_bin, "rm", "-f", self.container_id],
            capture_output=True,
            text=True,
            timeout=15,
        )

    def __enter__(self) -> DockerSandboxSession:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class DockerSandboxRuntime:
    """SandboxRuntime spawning one ephemeral hardened Docker container per turn."""

    def __init__(
        self,
        *,
        image: str = "python:3.12-slim",
        oci_runtime: str | None = None,
        docker_bin: str = "docker",
        memory_limit: str = "512m",
        pids_limit: int = 128,
        user: str | None = None,
    ) -> None:
        self.image = image
        self.docker_bin = docker_bin
        self.oci_runtime = oci_runtime or detect_docker_oci_runtime(docker_bin=docker_bin)
        self.memory_limit = memory_limit
        self.pids_limit = pids_limit
        self.user = user if user is not None else f"{os.getuid()}:{os.getgid()}"

    @property
    def name(self) -> str:
        return f"docker-{self.oci_runtime}"

    def open_session(
        self,
        workspace_dir: Path,
        uds_socket_path: Path,
        *,
        method_dir: Path | None = None,
    ) -> DockerSandboxSession:
        ws_dir = Path(workspace_dir).resolve()
        sock_path = Path(uds_socket_path).resolve()
        sock_dir = sock_path.parent

        # Ensure socket permissions allow container processes to connect (ADR 0002).
        if sock_path.exists():
            os.chmod(sock_path, 0o666)
        if sock_dir.exists() and self.user is not None:
            os.chmod(sock_dir, 0o711)

        container_sock = f"/run/finance-tools/{sock_path.name}"
        create_cmd = [
            self.docker_bin,
            "create",
            f"--runtime={self.oci_runtime}",
            "--network=none",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=64m",
            "--memory",
            self.memory_limit,
            "--pids-limit",
            str(self.pids_limit),
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "-v",
            f"{ws_dir}:/workspace:rw",
            "-v",
            f"{sock_dir}:/run/finance-tools:rw",
            "-e",
            f"FINANCE_TOOL_SOCKET={container_sock}",
            "-e",
            f"FINANCE_UDS_SOCK={container_sock}",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
            "-e",
            "HOME=/tmp",
            "-w",
            "/workspace",
        ]
        if method_dir is not None:
            create_cmd.extend(["-v", f"{Path(method_dir).resolve()}:/workspace/method:ro"])
        if self.user is not None:
            create_cmd.extend(["--user", self.user])

        create_cmd.extend([self.image, "sleep", "infinity"])

        create_proc = subprocess.run(
            create_cmd,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if create_proc.returncode != 0:
            raise RuntimeError(f"docker create failed: {create_proc.stderr.strip()}")

        container_id = create_proc.stdout.strip()
        try:
            start_proc = subprocess.run(
                [self.docker_bin, "start", container_id],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if start_proc.returncode != 0:
                raise RuntimeError(f"docker start failed: {start_proc.stderr.strip()}")
        except Exception:
            subprocess.run(
                [self.docker_bin, "rm", "-f", container_id],
                capture_output=True,
                text=True,
                timeout=15,
            )
            raise

        return DockerSandboxSession(container_id=container_id, docker_bin=self.docker_bin)


VALID_SANDBOX_MODES: tuple[str, ...] = ("auto", "runsc", "runc", "docker", "local")


def resolve_sandbox_runtime(
    mode: str | None = None,
    *,
    image: str | None = None,
    docker_bin: str = "docker",
) -> SandboxRuntime:
    """Resolve SandboxRuntime from mode or FINANCE_SANDBOX_RUNTIME env var.

    Supported modes:
    - ``auto`` (or legacy ``docker``): Docker with auto-detected ``runsc`` -> ``runc``
    - ``runsc``: Docker explicitly pinned to gVisor ``runsc``
    - ``runc``: Docker explicitly pinned to standard ``runc``
    - ``local``: Sanitized local subprocess fallback (dev/CI without Docker)
    """
    raw_mode = (mode if mode is not None else os.environ.get("FINANCE_SANDBOX_RUNTIME", "auto")).strip().lower()
    if raw_mode not in VALID_SANDBOX_MODES:
        raise ValueError(
            f"Unsupported FINANCE_SANDBOX_RUNTIME={raw_mode!r}; "
            f"expected one of {', '.join(VALID_SANDBOX_MODES)}"
        )

    if raw_mode == "local":
        return LocalSubprocessRuntime()

    resolved_image = image or os.environ.get("FINANCE_SANDBOX_IMAGE", "python:3.12-slim")
    if raw_mode in {"auto", "docker"}:
        return DockerSandboxRuntime(image=resolved_image, docker_bin=docker_bin)
    return DockerSandboxRuntime(
        image=resolved_image,
        oci_runtime=raw_mode,
        docker_bin=docker_bin,
    )
