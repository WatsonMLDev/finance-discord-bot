# Single-VM Docker Compose Deployment Guide

This guide covers self-hosting `finance-bot` on a single Linux VM using Docker Compose, with strict separation between the public `Method` tree, your private external `Vault`, Postgres, and host-only credentials (see [ADR 0001](adr/0001-public-method-private-vault-and-postgres-boundary.md) and [ADR 0002](adr/0002-sandbox-runtime-and-vault-convergence.md)).

## 1. Security Boundary & Host-Only Secrets

- **Zero credentials inside `Vault`**: Never put Plaid, Discord, Postgres, or Gemini secrets inside `FINANCE_VAULT_DIR`. The `check.md` validator (`_meta/keep-out.txt`) actively blocks commits containing forbidden secret markers.
- **Zero credentials inside sandbox containers**: Ephemeral agent sandbox containers run with `--network=none`, `--read-only`, `--cap-drop=ALL`, `--security-opt=no-new-privileges`, and an explicitly stripped environment (`FINANCE_TOOL_SOCKET` / `FINANCE_UDS_SOCK` only).
- **Host-only secrets**: All credentials live in a host-only `.env` file (`chmod 600 .env`) or Docker secrets on the VM.

### Preparing `.env`

```bash
cp .env.example .env
chmod 600 .env
```

Fill in:
- **Postgres**: `POSTGRES_PASSWORD`, `DATABASE_URL`, `FINANCE_RO_PASSWORD`, `DATABASE_RO_URL`
- **External Vault path**: `FINANCE_VAULT_DIR=/srv/finance-vault`
- **Shared sandbox run directory (Docker-out-of-Docker)**: `FINANCE_RUN_DIR=/tmp/finance-bot-run` (mounted at the exact same path on the host and inside the `bot` container so per-turn staged workspaces, copied read-only `method/`, and per-run UDS sockets resolve identically on the host Docker daemon; optionally set `FINANCE_HOST_METHOD_DIR` to bind-mount a host `method/` checkout directly)
- **Sandbox runtime**: `FINANCE_SANDBOX_RUNTIME=auto` (or `runsc` on a gVisor-enabled Linux VM; `runc` in dev/CI)
- **Plaid (host-only)**: `PLAID_CLIENT_ID`, `PLAID_SECRET`, `PLAID_ACCESS_TOKEN`, `PLAID_ITEM_ID`, `PLAID_ENV`
- **Discord 4-channel topology**: `DISCORD_BOT_TOKEN`, `DISCORD_INQUIRIES_CHANNEL_ID`, `DISCORD_VAULT_CONFLICTS_CHANNEL_ID`, `DISCORD_DIGESTS_CHANNEL_ID`, `DISCORD_CHAT_CHANNEL_ID`
- **Google Gemini LLM (host-only)**:
  - Primary key: `GEMINI_API_KEY` (e.g., free tier)
  - Optional automatic HTTP `429` / `RESOURCE_EXHAUSTED` fallback:
    - Paid API key: set `GEMINI_FALLBACK_API_KEY`
    - Or Vertex AI: set `GEMINI_FALLBACK_VERTEXAI=true`, `GOOGLE_CLOUD_PROJECT`, and `GOOGLE_CLOUD_LOCATION`
  - Tuning: `GEMINI_MODEL`, `GEMINI_FALLBACK_MODEL`, `GEMINI_FALLBACK_COOLDOWN_SECONDS`

## 2. External Private `Vault` & Optional Git Backup

Keep your private `Vault` **outside** this public repository (for example `/srv/finance-vault`):

```bash
sudo mkdir -p /srv/finance-vault
sudo chown "$USER":"$USER" /srv/finance-vault
```

Bootstrap it idempotently from `method/_templates/` (either locally via `uv run finance-bot vault init` or automatically via the Compose `migrate` service):

```bash
FINANCE_VAULT_DIR=/srv/finance-vault uv run finance-bot vault init
```

This creates `_meta/keep-out.txt`, `budget/budget.yaml`, `budget/rules.yaml`, `budget/README.md`, and `patterns/` without ever overwriting existing files on re-run.

### Optional Private Git Backup for `Vault`

Because your `Vault` is plain Markdown and YAML, you can back it up in its own **private** git repository:

```bash
cd /srv/finance-vault
git init -b main
git add .
git commit -m "Initialize private finance Vault"
git remote add origin git@github.com:<your-user>/finance-vault-private.git
git push -u origin main
```

Never push your `Vault` to a public repository.

## 3. Installing gVisor (`runsc`) vs. `runc` Fallback

For production on a Linux VM, install gVisor (`runsc`) so each ephemeral agent sandbox turn runs inside a user-space kernel:

```bash
# Ubuntu / Debian (see https://gvisor.dev/docs/user_guide/install/ for latest repo instructions)
curl -fsSL https://gvisor.dev/archive.key | sudo gpg --dearmor -o /usr/share/keyrings/gvisor-archive-keyring.gpg
echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/gvisor-archive-keyring.gpg] https://storage.googleapis.com/gvisor/releases release main" \
  | sudo tee /etc/apt/sources.list.d/gvisor.list > /dev/null
sudo apt-get update && sudo apt-get install -y runsc
sudo runsc install
sudo systemctl reload docker
```

Verify Docker sees `runsc`:

```bash
docker info --format '{{.Runtimes}}'
```

Runtime selection via `FINANCE_SANDBOX_RUNTIME`:
- `auto` (default): auto-detects `runsc` from `docker info` and falls back to `runc` if `runsc` is not installed.
- `runsc`: explicitly pins gVisor `runsc` (fails fast if unavailable).
- `runc`: explicitly pins standard Docker `runc` (useful for dev/CI).
- `local`: sanitized local subprocess fallback (no Docker).

### Optional Custom Sandbox Image

By default, `DockerSandboxRuntime` uses `python:3.12-slim`. To build the hardened non-root sandbox image (`Dockerfile.sandbox`):

```bash
FINANCE_SANDBOX_IMAGE=finance-bot-sandbox:local docker compose --profile build-sandbox build sandbox-image
```

Then set `FINANCE_SANDBOX_IMAGE=finance-bot-sandbox:local` in `.env`.

## 4. Starting the Stack & Verifying Health

```bash
docker compose up -d --build
```

Startup order:
1. `postgres` starts and passes `pg_isready`.
2. `migrate` runs `finance-bot db migrate` (applying SQL migrations and configuring the SELECT-only `finance_ro` role) and `finance-bot vault init`.
3. `bot` starts the host orchestrator and 4-channel Discord bot.

Run the built-in health check at any time:

```bash
docker compose exec bot finance-bot healthcheck
# Or machine-readable JSON:
docker compose exec bot finance-bot healthcheck --json
```

`finance-bot healthcheck` verifies:
- `postgres_connectivity`
- `migrations_applied`
- `readonly_role` (confirms `SELECT` on `plaid_sync_status` and zero access to `plaid_items` or writes to `ledger_entries`)
- `vault_validation` (existence + full `check.md` validation including keep-out hygiene and pattern/budget cross-checks)
- `method_dir` (read-only `Method` prompts and stdlib CLI tools present)

## 5. Sync & Digest Scheduling

### Option A: Docker Compose `scheduler` Profile

Enable the built-in periodic sync loop (`FINANCE_SYNC_INTERVAL_SECONDS`, default `3600`):

```bash
docker compose --profile scheduler up -d
```

### Option B: Host `systemd` Timers (Recommended for Weekly/Monthly `#digests`)

Run one-shot commands against the running stack via systemd timers (or `cron`):

```bash
# Hourly sync reconciliation (Plaid sync + pattern matching + inquiry triggers + #inquiries threads)
docker compose exec -T bot finance-bot sync --vault-dir /vault --post-discord

# Weekly spending snapshot (e.g. Sundays 18:00)
docker compose exec -T bot finance-bot digest weekly --vault-dir /vault --post-discord

# Monthly close-out digest (e.g. 1st of month)
docker compose exec -T bot finance-bot digest monthly --vault-dir /vault --year "$(date -d 'yesterday' +%Y)" --month "$(date -d 'yesterday' +%m)" --post-discord
```

## 6. Running the Docker Sandbox Smoke Suite

On any Linux host with Docker and Postgres running:

```bash
uv run pytest tests/test_docker_smoke.py
```

This verifies `runsc`/`runc` runtime detection, ephemeral container-per-turn lifecycle (`--network=none`, `--read-only`, zero ambient credentials, all three HTTP-over-UDS tools against real Postgres, clean teardown), and fresh startup from empty Postgres + `vault init` + synthetic fixture (`examples/vault`) + `finance-bot healthcheck`.
