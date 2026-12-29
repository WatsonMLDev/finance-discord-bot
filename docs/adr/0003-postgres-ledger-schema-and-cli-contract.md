---
status: accepted
---

# Postgres Ledger Schema and Python CLI Contract

Building on the empirical PNC Bank payloads verified in [issue #3](https://github.com/WatsonMLDev/finance-discord-bot/issues/3) and the Postgres/UDS boundary from [ADR 0001](./0001-public-method-private-vault-and-postgres-boundary.md) and [ADR 0002](./0002-sandbox-runtime-and-vault-convergence.md), we define the relational ledger schema and `method/_tools/*.py` contract around five decisions:

1. **Surrogate identity and `Pending Hold` → `Posted Transaction` reconciliation**:
   - Store both holds and settled transactions in a single `ledger_entries` table keyed by a surrogate UUID `entry_id`, decoupled from `plaid_transaction_id` (`UNIQUE`), with `status` (`pending` | `posted` | `superseded` | `removed`), `superseded_by_entry_id` FK, `removed_at`, and `raw_payload jsonb`.
   - When a `Posted Transaction` arrives during sync, reconcile in priority order: (a) deterministic `pending_transaction_id` match, (b) bounded fuzzy match when `pending_transaction_id` is `null` (same `linked_account_id`, same sign, `authorized_date` within 0–5 days, matching card/merchant prefix, and amount drift within tolerance—e.g., ±25% for tip/restaurant or up to $150 for gas holds). Ambiguous candidates or out-of-tolerance drift leave the entries separate and open an `Inquiry`.
   - When a `Pending Hold` disappears via Plaid `removed` with no match, silently mark it `status = 'removed'` if bare; if it already carries an `Annotation`, `Flag`, or open `Inquiry`, open/keep an `Inquiry` noting the hold disappeared without settling.
   - Whenever a `Posted Transaction` supersedes a `Pending Hold` (automatically during sync or manually via `link-hold`), existing `Annotations`, `Flags`, and `Inquiries` automatically re-parent to the posted `entry_id` with a `ledger_audit_log` entry.

2. **Immutable Plaid text, active classification, and user context**:
   - Keep raw Plaid columns immutable on `ledger_entries`: `original_description` (requested via `options.include_original_description: true`; differs from `name` on 26.5% of PNC rows), `plaid_name`, `merchant_name`, `personal_finance_category_primary/detailed/confidence`, `payment_channel`, `transaction_code`, and `counterparties jsonb`. Index `original_description`, `plaid_name`, and `merchant_name` for search (`pg_trgm`/text index).
   - Store active classification directly on `ledger_entries` (`category`, `merchant_display`, `classified_by` [`plaid` | `pattern` | `user`], `pattern_ref`, `classified_at`), appending before/after snapshots to `ledger_audit_log` on every change so bad `Recognition Pattern` updates can be traced and reverted.
   - Store user context separately: append-only `entry_annotations` (multiple `Annotations` allowed per `entry_id`, latest treated as current summary) and multi-flag `entry_flags` (`status`: `active` | `resolved`, `resolved_at`).

3. **Multi-leg `Internal Transfer` pairing (`internal_transfers`)**:
   - Model pairs in a dedicated `internal_transfers` table (`transfer_id`, `out_entry_id`, `in_entry_id`, `match_method` [`mask_and_auth` | `mask_only` | `auth_datetime` | `fuzzy_window` | `manual`], `status` [`auto_matched` | `confirmed` | `rejected`], `paired_at`, `decided_by`).
   - Require exact opposite sign, same currency, distinct `linked_account_id`s, and posted-date gap `<= 3` days (87.3% of PNC pairs are same-day).
   - Auto-match (`auto_matched`) when `XXXXX<mask>` matches the counterparty's `linked_accounts.mask` or both legs share the exact same `authorized_datetime`. Otherwise open a candidate `Inquiry` rather than silently excluding the rows from spending.
   - Budget rollups exclude `auto_matched` and `confirmed` transfer pairs by default.

4. **Host-side Plaid sync and ingestion contract**:
   - The host sync job (outside the agent sandbox) always calls `/accounts/get` first to upsert all `linked_accounts` (`mask`, `type`, `subtype`, `current_balance`, `available_balance`, `iso_currency_code`, `last_synced_at`) so zero-transaction accounts are tracked.
   - It then calls `/transactions/sync` looping `has_more` with `options.include_original_description: true` and `count: 500`, committing each batch and advancing `plaid_items.cursor` atomically per batch alongside `consent_expiration_time`, `last_successful_update`, and a `sync_runs` log row.
   - Plaid ingestion writes directly to Postgres from the host job; all agent-initiated mutations remain staged DB write-intents committed atomically under the `Vault` commit lock (per [ADR 0002](./0002-sandbox-runtime-and-vault-convergence.md)).

5. **CLI tool surface (`method/_tools/*.py`)**:
   - Expose three thin, stdlib-only scripts talking HTTP-over-UDS to the host helper:
     - `ledger_query.py`: routine reads (`accounts`, `list`, `get`, `search`, `unexplained`, `transfers`, `flags`, `inquiries`, `audit`).
     - `ledger_mutate.py`: staged write-intents (`annotate`, `flag`, `unflag`, `classify`, `bulk-reclassify`, `link-hold`, `pair-transfer`, `unpair-transfer`, `open-inquiry`, `resolve-inquiry`), each requiring a `reason` (and optional `pattern_ref`) logged to `ledger_audit_log`.
     - `sql_read.py`: read-only ad-hoc SQL escape hatch executed under a dedicated read-only Postgres role with `SET TRANSACTION READ ONLY`, `5s` `statement_timeout`, and row cap (default `200`, max `1000`). Grant `SELECT` only on ledger tables/views, `sync_runs`, and a non-secret sync-status view over `plaid_items` (excluding opaque cursors).

## Considered Options

- **Using Plaid `transaction_id` as primary key**: Rejected because Plaid replaces `Pending Holds` with new `Posted Transaction` IDs and requires soft-retirement and re-parenting of `Annotations`/`Flags`/`Inquiries`.
- **Normalized `entry_counterparties` child table**: Rejected in favor of `counterparties jsonb` for personal-scale volume (~1k–10k rows/year) with sparse population (52.2% on PNC).
- **Nullable `paired_entry_id` columns on `ledger_entries`**: Rejected because a dedicated `internal_transfers` table cleanly tracks `match_method`, `status` (`auto_matched` | `confirmed` | `rejected`), and unpair/re-pair history without polluting every row.
- **Overwriting `plaid_name` or `merchant_name` with user edits**: Rejected to keep raw bank evidence immutable for `Recognition Pattern` matching and auditing.
- **Single-field `annotation` or single-enum `flag` column**: Rejected because charges accumulate follow-up clarifications and can carry concurrent `Flags` (e.g., reimbursable + one-off anomaly).

## Consequences

- `Annotations`, `Flags`, and `Inquiries` survive `Pending Hold` → `Posted Transaction` replacement without losing history.
- Every reclassification or bulk backfill is auditable and reversible via `ledger_audit_log`, while `original_description` remains preserved for matching.
- Zero-transaction `Linked Accounts` and `consent_expiration_time` are tracked reliably even when `/transactions/sync` omits them.
- The `method/_tools/` surface stays small (three scripts) while giving agents both safe structured operations and a guarded analytical SQL escape hatch.
