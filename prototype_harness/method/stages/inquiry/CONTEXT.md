# Stage: Discord Inquiry

## Goal
Resolve an ambiguous `Posted Transaction` or `Pending Hold` using the user's `Annotation`, update the ledger via `method/_tools/ledger.py`, and optionally add or refine a `Recognition Pattern` in `patterns/`.

## Steps
1. Read `budget/categories.md` to confirm valid categories.
2. Call `python3 method/_tools/ledger.py list-txns` to inspect target transactions.
3. Record the `Annotation` (and any bulk reclassification) via `method/_tools/ledger.py`.
4. Write or update a `Recognition Pattern` file under `patterns/<slug>.md`.
5. Ensure output satisfies `stages/check.md` before returning to the host commit gate.
