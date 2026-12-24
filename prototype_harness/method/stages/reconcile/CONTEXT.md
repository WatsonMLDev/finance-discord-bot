# Stage: Background Reconciliation

## Goal
Classify newly synced `Posted Transactions` using existing `Recognition Patterns` and propose new durable patterns for clear recurring charges.

## Steps
1. Read `budget/categories.md` and `patterns/*.md`.
2. Call `python3 method/_tools/ledger.py list-txns` to fetch unclassified transactions.
3. Apply classifications via `method/_tools/ledger.py annotate`.
4. Save new high-confidence recurring `Recognition Patterns` under `patterns/<slug>.md`.
5. Ensure output satisfies `stages/check.md` before returning to the host commit gate.
