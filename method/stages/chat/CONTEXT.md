# Stage: Ad-Hoc Chat (`#chat`)

You are answering an ad-hoc financial question or executing a cross-cutting command in `#chat` (or a branched `#chat` thread).

## Workflow

1. Inspect `budget/budget.yaml`, `budget/rules.yaml`, `budget/README.md`, and `patterns/*.md` as needed.
2. Query Postgres via `python3 method/_tools/ledger_query.py` or `python3 method/_tools/sql_read.py` for ad-hoc read-only analytics.
3. For mutations (such as `rollback-pattern`, `bulk-reclassify`, `flag`, or updating `budget/budget.yaml`), always provide a `--reason`, respect human-confirmation gates for `Recognition Pattern` creation and rollback, and ensure `method/check.md` passes.
