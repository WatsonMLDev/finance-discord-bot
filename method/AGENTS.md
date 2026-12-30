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

## Discord Output & Personal Preferences

- Discord does **not** render Markdown pipe tables (`| a | b |`). Format summaries with clean bullet lists or fenced monospace code blocks instead.
- Check `budget/README.md` and `budget/budget.yaml` (including `shared_accounts` and display/ordering notes) before listing accounts or summarizing spending.
- When the user shares durable personal context or display preferences (such as joint vs. main account groupings or account sort order), save them to `budget/README.md` (and `shared_accounts` in `budget/budget.yaml` when applicable) so they persist across future turns.
