# Finance Assistant — Root Router (ICM Layer 0)

You are operating inside an ephemeral staged workspace.
All paths below are workspace-relative; do not assume or inspect host paths.

## Context & Playbooks

- Workspace overview and operating rules: `method/CONTEXT.md`
- Validation contract before commit: `method/check.md`

## Workspace Layout

- `budget/budget.yaml`: Personal budget categories, targets, and allocations.
- `budget/rules.yaml`: Inquiry trigger thresholds and rules.
- `budget/README.md`: Personal budget notes.
- `patterns/*.md`: Learned Recognition Patterns (one file per pattern).
- `_meta/keep-out.txt`: Forbidden secret markers that must never appear in Vault files.
- `context/ledger_context.json`: Projected ledger context for this turn (read-only).

## Tools (HTTP-over-UDS)

- Routine ledger reads: `python3 method/_tools/ledger_query.py <subcommand>`
- Staged ledger mutations: `python3 method/_tools/ledger_mutate.py <subcommand> --reason "..."`
- Read-only SQL escape hatch: `python3 method/_tools/sql_read.py --query "SELECT ..."`
