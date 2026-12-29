---
status: accepted
---

# Budget Structure, Inquiry Triggers, Flag Semantics, and Discord Topology

Building on the `Method`/`Vault` split ([ADR 0001](./0001-public-method-private-vault-and-postgres-boundary.md)), Tier 3 conflict threads ([ADR 0002](./0002-sandbox-runtime-and-vault-convergence.md)), and Postgres ledger schema ([ADR 0003](./0003-postgres-ledger-schema-and-cli-contract.md)), we define the personal budgeting structure, `Inquiry` gating, `Flag` rollup rules, and Discord interaction topology around five decisions:

1. **Top-down `Vault/budget/` structure (`budget.yaml` + `README.md`)**:
   - Store the budget definition in `Vault/budget/budget.yaml` alongside free-form personal notes in `Vault/budget/README.md`.
   - Use a **two-level `category/subcategory` hierarchy** referenced by canonical slash-slug in `ledger_entries.category` and `Recognition Patterns`. `check.md` validates that every `Recognition Pattern` points to an existing slug in `budget.yaml`.
   - Model the cashflow flow top-down:
     - `income`: expected monthly income target(s).
     - `categories`: each tagged with a `bucket` (`fixed` | `variable` | `goal` | `debt_payoff`), monthly target, optional `annual` target, optional `autopay: true`, optional `rollover: true` (for irregular/sinking-fund categories computed dynamically from the budget start date with no extra mutable ledger table), and optional `shared_split` metadata.
     - `allocations`: optional percentage or dollar rules splitting **Net Income** (`income - fixed`) into `goal`, `debt_payoff`, and `variable` buckets.
   - Keep monitoring **single-user** (no multi-user/household tenancy). Optional **joint-account context** (`shared_accounts` keyed in the private `Vault` by account metadata/mask, never hardcoded in the public repo) informs how the assistant interprets shared bills and `Internal Transfers` without tracking a second user's separate finances.

2. **`Inquiry` triggers vs. silent auto-classification (`Vault/budget/rules.yaml`)**:
   - `Recognition Pattern` match → classify silently (unless a `Pending Hold` drifted outside tolerance).
   - Unmatched `Posted Transaction` → classify silently if Plaid `personal_finance_category_confidence_level` is `VERY_HIGH` or `HIGH` **and** `|amount|` is below the configured threshold (default `$100`); otherwise open an `Inquiry`.
   - `Pending Hold` → wait for settlement before asking unless `|amount|` exceeds the hold threshold (default `$250`) or the hold disappears via Plaid `removed` while already carrying an `Annotation`, `Flag`, or open `Inquiry`.
   - Ambiguous `Pending Hold` drift (multiple fuzzy candidates or out-of-tolerance drift) and unpaired candidate `Internal Transfers` → always open an `Inquiry`.

3. **Default `Flag` types and side-by-side rollup semantics**:
   - Every budget rollup reports both **Core Budget Spend** and **Actual Total Cashflow** (all posted entries except `auto_matched` and `confirmed` `Internal Transfers`).
   - Four default `Flag` types (stored as open text in `entry_flags`, not a rigid Postgres enum, so custom types remain possible):
     - `dispute`: while `active`, excluded from Core Budget (shown in an "Under Dispute" line); when `resolved`, stays excluded if refunded/removed or returns to spending if accepted.
     - `reimbursable`: while `active`, excluded from Core Budget (shown in a "Pending Reimbursement" line); when `resolved`, stays excluded if reimbursed or returns to spending if written off.
     - `one-off-anomaly`: stays included in raw/total spending and YTD cashflow, but excluded from recurring baseline averages so it does not skew monthly run-rate forecasts.
     - `cancel-subscription`: stays included in spending totals and surfaced in digests as an action item until `resolved`.

4. **Discord server channel and thread topology**:
   - Use four channels in a private Discord server:
     - **`#inquiries`**: one message + dedicated **thread** per active `Inquiry` posted immediately after sync (capped at `5` new threads per sync with a summary notice if a backfill produces more).
     - **`#vault-conflicts`**: dedicated **thread** per Tier 3 `Vault` conflict (per [ADR 0002](./0002-sandbox-runtime-and-vault-convergence.md)) presenting both diffs for human resolution.
     - **`#digests`**: **weekly** snapshot (spending vs. pace, open `Inquiries`, active `Flags`, Plaid consent/sync health) and **monthly** close-out summary (`Income - Fixed = Net Income`, surplus allocation progress, and sinking-fund balances).
     - **`#chat`**: ad-hoc financial Q&A and cross-cutting commands (branching into threads for multi-turn dives).

5. **Debt balance/avalanche tracking deferred**:
   - In v1, loan payments are tracked as `fixed` / `debt_payoff` categories in `ledger_entries`. Full debt-balance, interest-rate, and payoff-order tracking (e.g., an optional `debts.yaml` or Plaid Liabilities integration) is deferred to a future iteration.

## Considered Options

- **Flat or arbitrarily nested categories**: Rejected in favor of two-level `category/subcategory` slugs—structured enough for rollups and `check.md` validation without over-engineering trees.
- **Mutable rollover/sinking-fund balance table in Postgres**: Rejected because computing `rollover: true` balances dynamically from `ledger_entries` and `budget.yaml` prevents drift when historical transactions are reclassified or re-parented.
- **Opening `Inquiries` immediately on every `Pending Hold`**: Rejected because holds frequently change amount/description on settlement (especially gas/tip charges) and create noisy double-prompts.
- **Single-channel Discord bot feed**: Rejected because routine `Inquiries` and ad-hoc Q&A would bury Tier 3 `Vault` conflicts and recurring digests.
- **Multi-user/household tenancy or full debt-avalanche engine in v1**: Rejected to keep v1 scoped to single-user monitoring and budget accuracy; joint-account metadata in the private `Vault` captures the essential shared-account context without multiplying architecture complexity.

## Consequences

- `Vault/budget/budget.yaml` and `Vault/budget/rules.yaml` become the single private source of truth for categories, targets, surplus allocations, joint-account hints, and `Inquiry` thresholds.
- Rollup queries remain pure projections over `ledger_entries`, `entry_flags`, `internal_transfers`, and `Vault/budget/budget.yaml`, staying consistent after bulk reclassifications.
- Each active `Inquiry` and Tier 3 conflict has its own Discord thread mapped cleanly to Postgres session state, preventing alert fatigue during backfills.
- Personal debt tracking can be layered on later without changing the core ledger schema.
