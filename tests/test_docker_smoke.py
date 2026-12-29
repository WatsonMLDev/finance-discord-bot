"""Docker sandbox isolation smoke tests and fresh-startup healthcheck suite (#20)."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

import psycopg
import pytest

from finance_bot.cli import main as cli_main
from finance_bot.db.migrations import apply_migrations
from finance_bot.sandbox import (
    DockerSandboxRuntime,
    LocalSubprocessRuntime,
    detect_docker_oci_runtime,
    resolve_sandbox_runtime,
)
from finance_bot.uds import HostToolServer
from finance_bot.workspace import WorkspaceAssembler

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_VAULT = REPO_ROOT / "examples" / "vault"
METHOD_DIR = REPO_ROOT / "method"


def test_resolve_sandbox_runtime_supports_auto_runsc_runc_and_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Explicit runsc / runc
    rt_runsc = resolve_sandbox_runtime("runsc")
    assert isinstance(rt_runsc, DockerSandboxRuntime)
    assert rt_runsc.oci_runtime == "runsc"
    assert rt_runsc.name == "docker-runsc"

    rt_runc = resolve_sandbox_runtime("runc")
    assert isinstance(rt_runc, DockerSandboxRuntime)
    assert rt_runc.oci_runtime == "runc"
    assert rt_runc.name == "docker-runc"

    # Explicit local fallback
    rt_local = resolve_sandbox_runtime("local")
    assert isinstance(rt_local, LocalSubprocessRuntime)

    # auto (and legacy 'docker') delegates to detect_docker_oci_runtime()
    detected = detect_docker_oci_runtime()
    rt_auto = resolve_sandbox_runtime("auto")
    assert isinstance(rt_auto, DockerSandboxRuntime)
    assert rt_auto.oci_runtime == detected

    rt_docker = resolve_sandbox_runtime("docker")
    assert isinstance(rt_docker, DockerSandboxRuntime)
    assert rt_docker.oci_runtime == detected

    # Reads FINANCE_SANDBOX_RUNTIME & FINANCE_SANDBOX_IMAGE when mode is omitted
    monkeypatch.setenv("FINANCE_SANDBOX_RUNTIME", "runc")
    monkeypatch.setenv("FINANCE_SANDBOX_IMAGE", "finance-bot-sandbox:local")
    rt_env = resolve_sandbox_runtime()
    assert isinstance(rt_env, DockerSandboxRuntime)
    assert rt_env.oci_runtime == "runc"
    assert rt_env.image == "finance-bot-sandbox:local"

    with pytest.raises(ValueError, match="FINANCE_SANDBOX_RUNTIME"):
        resolve_sandbox_runtime("podman-unknown")


def test_fresh_startup_empty_postgres_vault_init_synthetic_fixture_and_healthcheck(
    isolated_pg_db,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    vault_init_dir = tmp_path / "fresh_vault"

    # 1. Before migrations and vault init, healthcheck must fail
    rc_before = cli_main(
        [
            "healthcheck",
            "--database-url",
            isolated_pg_db.admin_dsn,
            "--ro-database-url",
            isolated_pg_db.ro_dsn,
            "--vault-dir",
            str(vault_init_dir),
            "--json",
        ]
    )
    assert rc_before == 1
    before_payload = json.loads(capsys.readouterr().out)
    assert before_payload["ok"] is False
    checks_before = {c["name"]: c["ok"] for c in before_payload["checks"]}
    assert checks_before["postgres_connectivity"] is True
    assert checks_before["migrations_applied"] is False
    assert checks_before["vault_validation"] is False

    # 2. Run fresh db migrate + vault init via CLI
    assert (
        cli_main(
            [
                "db",
                "migrate",
                "--database-url",
                isolated_pg_db.admin_dsn,
                "--ro-role",
                isolated_pg_db.ro_role,
                "--ro-password",
                isolated_pg_db.ro_password,
            ]
        )
        == 0
    )
    assert cli_main(["vault", "init", "--vault-dir", str(vault_init_dir)]) == 0
    capsys.readouterr()

    # 3. Healthcheck passes on freshly initialized Vault + migrated Postgres + RO role
    rc_init = cli_main(
        [
            "healthcheck",
            "--database-url",
            isolated_pg_db.admin_dsn,
            "--ro-database-url",
            isolated_pg_db.ro_dsn,
            "--vault-dir",
            str(vault_init_dir),
            "--json",
        ]
    )
    assert rc_init == 0
    init_payload = json.loads(capsys.readouterr().out)
    assert init_payload["ok"] is True
    checks_init = {c["name"]: c["ok"] for c in init_payload["checks"]}
    assert checks_init == {
        "postgres_connectivity": True,
        "migrations_applied": True,
        "readonly_role": True,
        "vault_validation": True,
        "method_dir": True,
    }

    # 4. Healthcheck also passes with the synthetic fixture (examples/vault)
    fixture_vault = tmp_path / "fixture_vault"
    shutil.copytree(EXAMPLE_VAULT, fixture_vault)
    rc_fixture = cli_main(
        [
            "healthcheck",
            "--database-url",
            isolated_pg_db.admin_dsn,
            "--ro-database-url",
            isolated_pg_db.ro_dsn,
            "--vault-dir",
            str(fixture_vault),
            "--json",
        ]
    )
    assert rc_fixture == 0
    fixture_payload = json.loads(capsys.readouterr().out)
    assert fixture_payload["ok"] is True

    # 5. Keep-out secret violation in Vault causes healthcheck to fail
    (fixture_vault / "budget" / "README.md").write_text(
        "Oops PLAID_SECRET=leaked-value\n",
        encoding="utf-8",
    )
    rc_bad = cli_main(
        [
            "healthcheck",
            "--database-url",
            isolated_pg_db.admin_dsn,
            "--ro-database-url",
            isolated_pg_db.ro_dsn,
            "--vault-dir",
            str(fixture_vault),
            "--json",
        ]
    )
    assert rc_bad == 1
    bad_payload = json.loads(capsys.readouterr().out)
    assert bad_payload["ok"] is False
    checks_bad = {c["name"]: c["ok"] for c in bad_payload["checks"]}
    assert checks_bad["vault_validation"] is False


def _docker_image_available(image: str = "python:3.12-slim") -> bool:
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


@pytest.mark.skipif(
    not _docker_image_available("python:3.12-slim"),
    reason="Docker daemon or python:3.12-slim image not available",
)
def test_docker_sandbox_full_isolation_and_all_uds_tools_smoke(
    isolated_pg_db,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Smoke test ephemeral Docker container-per-turn lifecycle (runsc if available, else runc).

    Verifies:
    - Auto-detected OCI runtime (runsc on Linux VM when installed, runc in CI/dev)
    - --network=none (outbound TCP blocked)
    - --read-only rootfs (writes to / and /workspace/method fail; /tmp and /workspace succeed)
    - Zero ambient host credentials inside sandbox env
    - Working HTTP-over-UDS tool calls (ledger_query.py, ledger_mutate.py, sql_read.py)
      against real HostToolServer + real Postgres (including RO role enforcement)
    - Clean container teardown after session exit
    """
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )

    # Seed a Plaid item, Linked Account, and Posted Transaction
    with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
        conn.execute(
            "INSERT INTO plaid_items (item_id, cursor) VALUES (%s, %s)",
            ("item-smoke-1", "opaque-secret-cursor-xyz"),
        )
        conn.execute(
            """
            INSERT INTO linked_accounts (
                linked_account_id, item_id, name, mask, type, subtype,
                current_balance, iso_currency_code
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            ("acc-smoke-1", "item-smoke-1", "Main Checking", "4242", "depository", "checking", 1250.00, "USD"),
        )
        entry_id = str(
            conn.execute(
                """
                INSERT INTO ledger_entries (
                    plaid_transaction_id, linked_account_id, status, amount,
                    iso_currency_code, date, original_description, plaid_name, merchant_name
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING entry_id
                """,
                (
                    "tx-smoke-1",
                    "acc-smoke-1",
                    "posted",
                    6.75,
                    "USD",
                    "2026-04-10",
                    "ACME COFFEE ROASTERS #12",
                    "Acme Coffee",
                    "Acme Coffee Roasters",
                ),
            ).fetchone()[0]
        )
        conn.commit()

    vault_dir = tmp_path / "vault"
    shutil.copytree(EXAMPLE_VAULT, vault_dir)

    # Inject canary host secrets into the host process environment
    canary_secrets = {
        "GEMINI_API_KEY": "canary-gemini-primary-123",
        "GEMINI_FALLBACK_API_KEY": "canary-gemini-fallback-456",
        "PLAID_CLIENT_ID": "canary-plaid-client-789",
        "PLAID_SECRET": "canary-plaid-secret-012",
        "DISCORD_BOT_TOKEN": "canary-discord-token-345",
        "DATABASE_URL": "postgresql://canary:secret@localhost:5432/db",
        "DATABASE_RO_URL": "postgresql://canary_ro:secret@localhost:5432/db",
        "FINANCE_RO_PASSWORD": "canary-ro-password-678",
    }
    for k, v in canary_secrets.items():
        monkeypatch.setenv(k, v)

    assembler = WorkspaceAssembler(
        vault_dir=vault_dir,
        method_dir=METHOD_DIR,
        admin_dsn=isolated_pg_db.admin_dsn,
        staging_root=tmp_path / "staging",
    )
    staged = assembler.stage(
        run_id="run-smoke-docker-1",
        stage="chat",
        copy_method_readonly=False,
    )
    sock_path = tmp_path / "sock" / "tool.sock"

    detected_oci = detect_docker_oci_runtime()
    runtime = resolve_sandbox_runtime("auto", image="python:3.12-slim")
    assert isinstance(runtime, DockerSandboxRuntime)
    assert runtime.oci_runtime == detected_oci

    container_id: str | None = None
    try:
        with HostToolServer(
            socket_path=sock_path,
            admin_dsn=isolated_pg_db.admin_dsn,
            ro_dsn=isolated_pg_db.ro_dsn,
            run_id="run-smoke-docker-1",
        ) as tool_server:
            with runtime.open_session(
                staged.staged_dir,
                sock_path,
                method_dir=METHOD_DIR,
            ) as session:
                container_id = getattr(session, "container_id", None)
                assert container_id

                # 1. Single container per turn
                h1 = session.exec(["hostname"])
                h2 = session.exec(["hostname"])
                assert h1.returncode == 0 and h2.returncode == 0
                assert h1.stdout.strip() == h2.stdout.strip()

                # 2. Zero ambient credentials
                env_res = session.exec(
                    ["python3", "-c", "import os, json; print(json.dumps(dict(os.environ)))"]
                )
                assert env_res.returncode == 0
                sandbox_env = json.loads(env_res.stdout)
                for secret_key, secret_val in canary_secrets.items():
                    assert secret_key not in sandbox_env
                    assert all(secret_val not in v for v in sandbox_env.values())

                # 3. --read-only rootfs and read-only method/ mount, while /tmp & /workspace work
                ro_root = session.exec(
                    ["python3", "-c", "open('/ro-root-test.txt', 'w').write('x')"]
                )
                assert ro_root.returncode != 0

                ro_method = session.exec(
                    ["python3", "-c", "open('/workspace/method/CLAUDE.md', 'a').write('x')"]
                )
                assert ro_method.returncode != 0

                rw_tmp_and_ws = session.exec(
                    [
                        "python3",
                        "-c",
                        (
                            "open('/tmp/ok.txt', 'w').write('tmp-ok'); "
                            "open('/workspace/patterns/smoke-scratch.md', 'w').write('ws-ok'); "
                            "print('rw-ok')"
                        ),
                    ]
                )
                assert rw_tmp_and_ws.returncode == 0, rw_tmp_and_ws.stderr
                assert rw_tmp_and_ws.stdout.strip() == "rw-ok"

                # 4. --network=none blocks outbound TCP
                net_res = session.exec(
                    [
                        "python3",
                        "-c",
                        "import socket; socket.create_connection(('1.1.1.1', 80), timeout=1)",
                    ]
                )
                assert net_res.returncode != 0

                # 5. HTTP-over-UDS: ledger_query.py
                q_acc = session.exec(
                    ["python3", "method/_tools/ledger_query.py", "accounts"]
                )
                assert q_acc.returncode == 0, q_acc.stderr
                accounts = json.loads(q_acc.stdout)["accounts"]
                assert len(accounts) == 1
                assert accounts[0]["linked_account_id"] == "acc-smoke-1"

                q_list = session.exec(
                    ["python3", "method/_tools/ledger_query.py", "list"]
                )
                assert q_list.returncode == 0, q_list.stderr
                entries = json.loads(q_list.stdout)["entries"]
                assert len(entries) == 1
                assert entries[0]["entry_id"] == entry_id

                # 6. HTTP-over-UDS: ledger_mutate.py stages intent without premature DB commit
                m_ann = session.exec(
                    [
                        "python3",
                        "method/_tools/ledger_mutate.py",
                        "annotate",
                        "--entry-id",
                        entry_id,
                        "--body",
                        "Morning coffee with team",
                        "--reason",
                        "Docker smoke test",
                    ]
                )
                assert m_ann.returncode == 0, m_ann.stderr
                ann_payload = json.loads(m_ann.stdout)
                assert ann_payload["staged"] is True
                assert ann_payload["pending_count"] == 1
                assert len(tool_server.staged_intents()) == 1

                # Verify annotation was NOT prematurely written to Postgres
                with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
                    ann_count = conn.execute("SELECT count(*) FROM entry_annotations").fetchone()[0]
                    assert ann_count == 0

                # 7. HTTP-over-UDS: sql_read.py allows SELECT under RO role, blocks writes & plaid_items
                sql_ok = session.exec(
                    [
                        "python3",
                        "method/_tools/sql_read.py",
                        "SELECT linked_account_id, name FROM linked_accounts",
                    ]
                )
                assert sql_ok.returncode == 0, sql_ok.stderr
                sql_rows = json.loads(sql_ok.stdout)["rows"]
                assert sql_rows == [{"linked_account_id": "acc-smoke-1", "name": "Main Checking"}]

                sql_delete = session.exec(
                    [
                        "python3",
                        "method/_tools/sql_read.py",
                        "DELETE FROM ledger_entries",
                    ]
                )
                assert sql_delete.returncode != 0

                sql_secret_cursor = session.exec(
                    [
                        "python3",
                        "method/_tools/sql_read.py",
                        "SELECT * FROM plaid_items",
                    ]
                )
                assert sql_secret_cursor.returncode != 0

        # 8. Clean container teardown verified via `docker inspect`
        inspect = subprocess.run(
            ["docker", "inspect", container_id],
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert inspect.returncode != 0
    finally:
        staged.cleanup()


def test_deployment_artifacts_compose_env_example_and_docs() -> None:
    import yaml

    # 1. Required files exist and are non-empty
    for rel in (
        "docker-compose.yml",
        "Dockerfile",
        "Dockerfile.sandbox",
        ".env.example",
        "docs/deployment.md",
        "README.md",
    ):
        path = REPO_ROOT / rel
        assert path.is_file(), f"missing {rel}"
        assert path.read_text(encoding="utf-8").strip(), f"empty {rel}"

    # 2. .env.example documents all required host-only env vars
    env_text = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    required_vars = (
        "DATABASE_URL",
        "DATABASE_RO_URL",
        "FINANCE_VAULT_DIR",
        "FINANCE_SANDBOX_RUNTIME",
        "PLAID_CLIENT_ID",
        "PLAID_SECRET",
        "PLAID_ENV",
        "DISCORD_BOT_TOKEN",
        "DISCORD_INQUIRIES_CHANNEL_ID",
        "DISCORD_VAULT_CONFLICTS_CHANNEL_ID",
        "DISCORD_DIGESTS_CHANNEL_ID",
        "DISCORD_CHAT_CHANNEL_ID",
        "GEMINI_API_KEY",
        "GEMINI_FALLBACK_API_KEY",
        "GEMINI_FALLBACK_VERTEXAI",
        "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_CLOUD_LOCATION",
        "GEMINI_MODEL",
        "GEMINI_FALLBACK_MODEL",
        "GEMINI_FALLBACK_COOLDOWN_SECONDS",
    )
    for var in required_vars:
        assert f"{var}=" in env_text, f"{var} missing from .env.example"

    # 3. docker-compose.yml defines postgres, migrate, bot, and scheduler services
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    assert "postgres" in services
    assert "migrate" in services
    assert "bot" in services
    assert "scheduler" in services
    assert "healthcheck" in services["postgres"]
    assert "healthcheck" in services["bot"]

    # Validate external Vault mount and runtime env wiring on bot
    bot_volumes = services["bot"].get("volumes", [])
    assert any("FINANCE_VAULT_DIR" in str(v) for v in bot_volumes)
    bot_env = services["bot"].get("environment", {})
    assert "FINANCE_SANDBOX_RUNTIME" in bot_env

    # 4. If docker compose plugin is installed, validate syntax with `docker compose config`
    check_plugin = subprocess.run(
        ["docker", "compose", "version"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    if check_plugin.returncode == 0:
        cfg = subprocess.run(
            ["docker", "compose", "--env-file", str(REPO_ROOT / ".env.example"), "config", "--quiet"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert cfg.returncode == 0, cfg.stderr
