---
status: accepted
---

# Recognition Pattern Lifecycle, Conflict Detection, and Rollback Safety

Building on the staged `Vault` layout ([ADR 0001](./0001-public-method-private-vault-and-postgres-boundary.md)), three-tier commit gate ([ADR 0002](./0002-sandbox-runtime-and-vault-convergence.md)), immutable Plaid columns and `ledger_audit_log` ([ADR 0003](./0003-postgres-ledger-schema-and-cli-contract.md)), and `Vault/budget/` structure ([ADR 0004](./0004-budget-structure-inquiries-flags-and-discord-topology.md)), we govern `Recognition Patterns` around four decisions:

1. **Human-confirmed graduation from `Annotation` to `Recognition Pattern`**:
   - Never auto-create or auto-edit a `Recognition Pattern` silently.
   - Always propose a pattern (showing exact match predicates, target `category`, `merchant_display`, and the count/sample of historical entries that would match) and require explicit human confirmation before writing to `Vault/patterns/` or executing `bulk-reclassify`.
   - Propose proactively when a clarified charge looks recurring (subscription, utility, loan payment, or `>= 2` matching historical entries), and allow the user to promote any single `Annotation` on demand.

2. **One-file-per-pattern schema, match predicates, and precedence**:
   - Store each `Recognition Pattern` as its own Markdown file with YAML frontmatter at `Vault/patterns/<slug>.md` (preserving Tier 1 disjoint-file commits per [ADR 0002](./0002-sandbox-runtime-and-vault-convergence.md)), with prose notes below the frontmatter capturing *why* the rule exists.
   - **Match predicates** (ANDed; at least one text predicate required):
     - `original_description`, `plaid_name`, or `merchant_name` (`contains` or `regex`, case-insensitive)
     - `payment_channel` (exact)
     - `linked_account_id` or `account_mask` (exact)
     - `amount_min` / `amount_max` (optional range)
   - **Action fields**: `category` (canonical slug validated against `Vault/budget/budget.yaml`), `merchant_display`, optional `default_flag`, optional `treat_as_transfer`, integer `priority` (default `0`), and `status` (`active` | `disabled`).
   - **Precedence** when multiple `active` patterns match an entry:
     1. Highest explicit `priority` wins.
     2. Specificity tie-breaker (more non-null match predicates wins).
     3. If two top-ranked matches still disagree on `category`, do not guess silently—open an `Inquiry`.

3. **Conflict, drift, and staleness detection**:
   - **Hard errors in `check.md` (block the commit gate)**:
     - Invalid/missing YAML fields or malformed `regex`.
     - `category` slug missing from live `Vault/budget/budget.yaml` (cross-file validation against the live `Vault` tree).
     - Duplicate pattern `id` / slug.
     - Exact-duplicate or strictly contradictory active predicates mapping to different categories with equal `priority`.
   - **Non-blocking warnings (surfaced in monthly `#digests`)**:
     - Active patterns with **0 matches in the last 180 days**.
     - Patterns frequently overridden manually (`classified_by = 'user'` after a prior `pattern_ref`).
     - Noticeable shifts in match frequency or average transaction amount.

4. **Dry-run preview and transactional rollback via `ledger_audit_log`**:
   - Add a `rollback-pattern` operation (by `pattern_ref` or `batch_id`) to `ledger_mutate.py`, executed as a staged write-intent inside the Postgres advisory-lock commit gate.
   - Always present a **dry-run preview** (affected row count + sample rows) and require human confirmation in Discord before executing.
   - Inside one ACID transaction:
     1. Set the pattern file's `status: disabled` (preserving the file for audit history unless explicitly deleted).
     2. Select only `ledger_entries` with matching `pattern_ref` and `classified_by = 'pattern'`, leaving manual user overrides (`classified_by = 'user'`) untouched.
     3. Restore each row's previous classification from its `ledger_audit_log` snapshot (or fall back to Plaid's immutable `personal_finance_category`), appending a new `ledger_audit_log` entry recording the rollback.

## Considered Options

- **Automatic silent pattern creation after N annotations**: Rejected because an overly broad predicate can misclassify future and historical transactions without the user noticing.
- **Single monolithic `patterns.yaml` file**: Rejected because concurrent Discord turns creating separate rules would constantly hit same-file conflicts (Tier 2/3) instead of Tier 1 disjoint-file fast paths.
- **Last-write-wins precedence on overlapping patterns**: Rejected in favor of explicit `priority` → specificity → `Inquiry` on disagreement so ambiguous rules surface transparently.
- **Hard-deleting pattern files and audit rows on rollback**: Rejected to preserve full traceability of why a row was reclassified and allow safe re-enabling after narrowing a predicate.

## Consequences

- Concurrent pattern creation in separate Discord threads lands cleanly on Tier 1 disjoint-file commits.
- Every bad or overly broad rule can be previewed and reverted atomically without clobbering manual user corrections.
- `check.md` prevents orphaned category references and equal-priority contradictions before they enter the live `Vault`.
- Monthly `#digests` keep the `Vault/patterns/` shelf clean by flagging unused or frequently overridden rules.
