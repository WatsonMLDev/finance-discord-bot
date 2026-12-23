---
status: accepted
---

# Public Method, Private Vault, Staged Workspace Assembly, and Postgres Boundary

To keep the repository open-sourceable while isolating personal financial context and preserving a clean Interpretable Context Methodology (ICM) folder hierarchy, we split the system into four distinct boundaries:

1. **Public repository split (`src/` vs. `method/`)**: Developer scaffolding (repo root `AGENTS.md`, docs) and the Python runtime (`src/`) stay separate from the read-only runtime ICM tree (`method/`, containing the assistant's own `AGENTS.md`, stage `CONTEXT.md` files, `_templates/`, and `_tools/*.py`). A synthetic `examples/vault/` fixture ships in the public repo for tests and demos.
2. **External private `Vault` (`FINANCE_VAULT_DIR`)**: Durable personal context lives outside the public git checkout in an external directory containing `_meta/keep-out.txt`, `budget/`, and `patterns/` (bootstrapped idempotently via `vault init` from `method/_templates/`). Users may optionally back their `Vault` with a separate private git repository. Credentials (Plaid, Discord, Postgres, LLM keys) never enter the `Vault` or agent workspace—they live strictly in host environment / Docker secrets.
3. **Staged per-run workspace assembly**: Before each agent run, a workspace builder in the Python harness materializes an ideal, self-contained ICM directory from read-only `method/` files, copied `Vault` files, and projected Postgres slices. The agent has no knowledge of host storage layout or the `Method`/`Vault` split. Approved mutations (such as newly created `Recognition Patterns`) are committed back to the durable `Vault` only after passing stage validation (`check.md`), after which the staged directory is discarded.
4. **Postgres-first ledger behind a mediated host tool helper**: PostgreSQL (`psycopg` v3 + plain SQL migrations, with `docker-compose.yml` for open-source users) is the ACID source of truth for `Linked Accounts`, `Pending Holds`, `Posted Transactions`, `Internal Transfers`, `Annotations`, `Flags`, `Inquiries`, and Plaid sync state. `method/_tools/*.py` are thin stdlib-only CLI scripts that talk to a local helper in the host Python harness (which holds the Postgres DSN):
   - **All writes (single-record and bulk/backfill updates) and routine reads** use premade, transactional operations with locking and an audit trail.
   - **One-off analytical questions** may use a strictly read-only ad-hoc SQL escape hatch enforced by a read-only Postgres role, `READ ONLY` transaction mode, row cap, and statement timeout.

## Considered Options

- **Gitignored `instance/` inside the public repo**: Rejected because it risks accidental commits of personal financial data and couples host container mounts to a git checkout.
- **Direct bind-mounting `Vault` into `/workspace/vault` inside the agent**: Rejected because exposing a `vault/` prefix leaks host storage concerns into the ICM sequence and allows a misbehaving run to mutate live `Vault` files before validation.
- **SQLite-first or dual Postgres/SQLite layer**: Rejected because concurrent writers/readers (background Plaid sync + live Discord turns + bulk backfills) benefit from Postgres ACID/locking, the target host VM already runs Postgres, and maintaining a dual-dialect test matrix adds unnecessary complexity.
- **Direct Postgres connections from `_tools/*.py` or arbitrary write SQL**: Rejected to keep credentials out of the agent sandbox, prevent unconstrained `UPDATE`/`DELETE` mistakes, and avoid wasting reasoning tokens rewriting routine queries.

## Consequences

- Agents always navigate a pure ICM folder structure independent of how files are persisted on the host.
- Concurrent agent runs cannot corrupt live `Vault` files mid-flight, and every `Vault` write passes through a single commit/validation gate (to be detailed in the concurrency/convergence design).
- Open-source users need Postgres (provided via `docker-compose.yml`) rather than zero-dependency SQLite.
- Bulk transaction reclassifications triggered from Discord must run as ACID transactions in the host helper; multi-conversation conflict handling will be addressed alongside sandbox convergence.
