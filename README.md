# Finance Discord Bot

Self-hosted personal finance and folder-agent Discord assistant powered by Plaid, PostgreSQL, Google Gemini, and an isolated per-turn container sandbox (`gVisor runsc` in production, `runc` fallback in dev/CI).

## Architecture & Repository Layout

- `src/finance_bot/`: Host Python runtime (Postgres migrations, Plaid sync & reconciliation, HTTP-over-UDS tool server, staged ICM workspace & 3-tier Vault commit gate, budget rollups, Recognition Pattern lifecycle & rollback, Gemini LLM adapter with 429 fallback, 4-channel Discord bot, CLI).
- `method/`: Public read-only `Method` tree (`CLAUDE.md`, stage `CONTEXT.md` playbooks, `check.md` validation rules, `_templates/` for `vault init`, and stdlib-only `_tools/*.py` CLI scripts).
- `examples/vault/`: Synthetic public `Vault` fixture for tests and local demos.
- External `Vault` (`FINANCE_VAULT_DIR`): Your private budget, rules, and `Recognition Patterns` stored **outside** this repository (zero credentials).

See [GLOSSARY.md](GLOSSARY.md) for canonical domain terminology and [docs/adr/](docs/adr/) for architecture decision records.

## Quickstart (Local Development)

1. Start local Postgres:
   ```bash
   docker compose up -d postgres
   ```
2. Install dependencies with `uv`:
   ```bash
   uv sync
   ```
3. Run migrations, initialize a temporary `Vault`, and verify health:
   ```bash
   export FINANCE_VAULT_DIR=/tmp/dev-finance-vault
   uv run finance-bot db migrate --ro-password finance_ro_dev_password
   uv run finance-bot vault init
   uv run finance-bot healthcheck
   ```
4. Run the test suite (including the Docker sandbox smoke tests):
   ```bash
   uv run pytest
   ```

## Production Single-VM Deployment

See [docs/deployment.md](docs/deployment.md) for full single-VM setup using `docker-compose.yml`, `.env.example`, external `FINANCE_VAULT_DIR`, gVisor `runsc` installation, sync/digest scheduling, and optional private Vault git backups.
