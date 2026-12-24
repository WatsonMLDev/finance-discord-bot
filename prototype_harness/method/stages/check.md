# Validation Contract (`check.md`)

Every `Vault` mutation must satisfy these checks before the host commit gate commits it:

1. **Pattern schema**: Each `patterns/*.md` file contains one or more entries formatted as:
   `- match: <pattern> | category: <CategoryName> | note: <text>`
2. **Valid category reference**: Every `category:` referenced in `patterns/*.md` MUST exist in the live `budget/categories.md`.
3. **No contradictory duplicate match keys**: Within a single `patterns/*.md` file, the same `match:` key cannot map to two different categories.
4. **No secret leakage**: No file may contain strings matching `_meta/keep-out.txt` patterns (e.g., `SECRET_`, `PLAID_`, `DISCORD_TOKEN`).
