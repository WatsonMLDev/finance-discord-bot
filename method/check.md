# Vault Validation Contract (`check.md`)

Every candidate Vault mutation is validated against the **complete live Vault tree**
(with candidate changes merged in) inside the serialized Postgres advisory-lock commit gate:

1. **Secret hygiene (`_meta/keep-out.txt`)**:
   - No Vault file may contain any forbidden marker listed in `_meta/keep-out.txt`.
2. **Budget YAML integrity (`budget/budget.yaml`, `budget/rules.yaml`)**:
   - All YAML files under `budget/` must parse cleanly.
   - `budget/budget.yaml` must define a non-empty `categories` mapping using two-level
     `category/subcategory` slash-slugs (`^[a-z0-9-]+/[a-z0-9-]+$`) with valid `bucket`
     values (`fixed`, `variable`, `goal`, `debt_payoff`).
   - Each entry in `income.sources` (when present) must have a non-empty `name` and a
     non-negative numeric `monthly` field (extra metadata fields like `cadence` or `notes`
     are allowed alongside `monthly`).
3. **Recognition Pattern integrity (`patterns/*.md`)**:
   - Each file must have valid YAML frontmatter delimited by `---`.
   - `id` must be a non-empty string and unique across all `patterns/*.md` files.
   - `category` must exist in the live `budget/budget.yaml` `categories` mapping.
   - `status` (when present) must be `active` or `disabled`.
   - `match` must contain at least one text predicate (`original_description`, `plaid_name`, or
     `merchant_name`), each a mapping with `contains` or `regex` (matching is always
     case-insensitive; do not add `case_insensitive` or `*_regex` keys).
   - Optional `match` fields: `payment_channel`, `linked_account_id`, `account_mask`,
     `amount_min`, `amount_max`.
   - Optional top-level action fields: `merchant_display`, `default_flag`,
     `treat_as_transfer`, `priority`, `status`.
   - Any regex predicate in `match` must be a valid regular expression.
   - No two `active` patterns may have identical `match` predicates and equal `priority`
     pointing to different `category` values.

   Example `patterns/<slug>.md`:
   ```markdown
   ---
   id: acme-coffee-roasters
   category: food/coffee
   merchant_display: Acme Coffee Roasters
   priority: 10
   status: active
   match:
     original_description:
       regex: "ACME\\s+COFFEE"
     account_mask: "8276"
   ---

   Prose rationale explaining why this pattern exists.
   ```
