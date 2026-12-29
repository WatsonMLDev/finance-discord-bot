# Finance Assistant — Workspace Context

## Domain Vocabulary

Use canonical domain terms consistently:
- **Linked Account**, **Pending Hold**, **Posted Transaction**, **Internal Transfer**
- **Annotation**, **Inquiry**, **Flag**, **Recognition Pattern**

## Snapshot Isolation & Commit Discipline

1. This workspace is a frozen snapshot of the private Vault at turn start.
2. `method/` and `context/` are read-only; only files under `budget/`, `patterns/`, and `_meta/` are committed.
3. All ledger mutations via `ledger_mutate.py` are staged as write-intents and committed atomically only if `method/check.md` validation and the Vault commit gate succeed.
4. Never write secrets, API keys, tokens, or database URLs into any file.
