# Plaid Transactions Sync, Pending Holds, Internal Transfers, and PNC Bank Personal-Tier Coverage

Primary-source technical investigation for [Research Plaid transactions sync, pending holds, and PNC Bank personal-tier coverage](https://github.com/WatsonMLDev/finance-discord-bot/issues/5), evaluating Plaid's Transactions Sync lifecycle, `Pending Hold` to `Posted Transaction` settlement behavior, multi-account `Internal Transfer` fields, PNC Bank OAuth access on personal developer tiers, and personal-use fallback providers (**Teller** and **SimpleFIN Bridge**).

Domain terminology follows [`GLOSSARY.md`](../../GLOSSARY.md) (`Linked Account`, `Pending Hold`, `Posted Transaction`, `Internal Transfer`, `Annotation`, `Inquiry`, `Flag`, `Recognition Pattern`).

---

## 1. `/transactions/sync` & `Pending Hold` → `Posted Transaction` Lifecycle

### 1.1 Cursor-Based Diff Model (`added`, `modified`, `removed`)

Plaid's `/transactions/sync` endpoint delivers incremental state transitions relative to a stored `cursor` string (`""` on initial sync, then `next_cursor` from the last completed batch) across three arrays ([Plaid `/transactions/sync` API Reference](https://plaid.com/docs/api/products/transactions/#transactionssync); [Plaid OpenAPI Specification](https://github.com/plaid/plaid-openapi)):

- **`added`**: Newly observed transaction objects on a `Linked Account` since the previous cursor—including brand-new `Pending Holds` (`pending: true`) **and** newly settled `Posted Transactions` (`pending: false`).
- **`modified`**: In-place mutations to an existing transaction whose `transaction_id` and lifecycle phase (`pending` boolean) have **not** transitioned—for example, Plaid updating an enriched `merchant_name`, re-scoring `personal_finance_category`, or a bank adjusting an active `Pending Hold` in place.
- **`removed`**: Array of `{ "transaction_id": "...", "account_id": "..." }` tombstones for records removed from the bank feed—most commonly because a `Pending Hold` either settled into a new `Posted Transaction` or expired/dropped without settling (e.g., a canceled hotel or fuel pre-authorization).

#### How a Gas-Pump or Restaurant `Pending Hold` Settles

When a `Pending Hold` (such as a $1.00 or $150.00 fuel dispenser pre-authorization, or a restaurant tab prior to tip settlement) clears into a `Posted Transaction` with a final settled dollar amount (e.g., $43.82) and updated clearing descriptor, Plaid **does not** emit the change in `modified` ([Plaid Transactions Data Guide](https://plaid.com/docs/transactions/transactions-data/)). Instead:

1. The original `Pending Hold`'s `transaction_id` is emitted in **`removed`**.
2. A **new** transaction object with a **new `transaction_id`**, `pending: false`, the settled `amount`, the posting `date` (plus `authorized_date` if supplied by the bank), and settled merchant strings is emitted in **`added`**.
3. When Plaid's internal matching engine links the two records, the newly `added` `Posted Transaction` populates **`pending_transaction_id`** with the `transaction_id` of the `removed` `Pending Hold` ([Plaid Transactions Data Guide](https://plaid.com/docs/transactions/transactions-data/); [Plaid `/transactions/sync` API Reference](https://plaid.com/docs/api/products/transactions/#transactionssync)).

#### Pagination Safety & `TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION`

`/transactions/sync` paginates via `has_more` and `next_cursor` (default `count: 100`, maximum `count: 500`). If underlying bank data mutates mid-pagination, Plaid returns HTTP `400` with `error_code: "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION"` ([Plaid Transactions Errors Reference](https://plaid.com/docs/errors/transactions/#transactions_sync_mutation_during_pagination)):

- The caller **must discard staged pages from the in-flight loop and restart from the original pre-loop cursor**, not the intermediate `next_cursor`.
- Using `count: 500` minimizes page count and shrinks the race window, and updates must only be committed atomically once `has_more` reaches `false` ([Plaid `/transactions/sync` API Reference](https://plaid.com/docs/api/products/transactions/#transactionssync); [Plaid Transactions Errors Reference](https://plaid.com/docs/errors/transactions/#transactions_sync_mutation_during_pagination)).

---

### 1.2 `pending_transaction_id: null` Edge Cases & `Annotation` Preservation

Plaid explicitly documents that `pending_transaction_id` is a `nullable string` and is **not guaranteed** to be populated on every `Posted Transaction` ([Plaid `/transactions/sync` API Reference](https://plaid.com/docs/api/products/transactions/#transactionssync); [Plaid Transactions Data Guide](https://plaid.com/docs/transactions/transactions-data/)). Documented causes include:

1. **Unmatched `Pending Hold` → `Posted Transaction` transitions**: When amount, date, or raw bank text drifts substantially between authorization and settlement—classic examples being $1.00 / $100.00 / $150.00 automated fuel dispenser holds settling to an arbitrary pump total, restaurant checks settling days later with tips added, split merchant shipments, or weekend authorizations posting multiple business days later under a corporate clearing descriptor—Plaid's internal matcher may abstain to avoid false-positive links. Plaid still emits the old `Pending Hold` in `removed` and the new `Posted Transaction` in `added`, **but `pending_transaction_id` is `null`** ([Plaid Transactions Data Guide](https://plaid.com/docs/transactions/transactions-data/)).
2. **Direct-to-posted feeds**: Some financial feeds (Plaid specifically cites institutions such as Capital One and USAA in its transactions documentation, as well as certain ACH debits/credits that never stage as card holds) post directly with `pending: false` and `pending_transaction_id: null` ([Plaid Transactions Data Guide](https://plaid.com/docs/transactions/transactions-data/)).
3. **Expired or reversed authorizations**: A `Pending Hold` appears in `removed` with **no** corresponding `Posted Transaction` ever arriving in `added` (e.g., voided pre-authorizations or temporary $1.00 card-verification holds).

#### Why Naive Reconciliation Corrupts Budgets and Loses `Annotations`

- **Double-counting trap**: If local storage only retires a `Pending Hold` when a `Posted Transaction` references its `pending_transaction_id` (while ignoring `removed`), any unmatched transition leaves a permanent ghost `Pending Hold` alongside the settled `Posted Transaction`.
- **Lost `Annotation` / `Flag` trap**: Conversely, if processing `removed` hard-deletes the `Pending Hold` row and cascades or orphans user metadata, any `Annotation`, `Flag`, or answered `Inquiry` recorded by the user right after making the purchase disappears whenever `pending_transaction_id` comes back `null`!

#### Required Reconciliation Strategy

1. **Stable internal entry identity**: Decouple the bot's canonical ledger ID from Plaid's `transaction_id`, attaching `Annotations`, `Flags`, and `Inquiries` to the internal ID while tracking provider `transaction_id` history.
2. **Tier 1 — Exact link**: When an `added` `Posted Transaction` carries a non-null `pending_transaction_id` matching an active or just-`removed` `Pending Hold`, promote that internal entry to a `Posted Transaction`, update `amount`/`date`/descriptors, and preserve all attached `Annotations` and `Flags` (triggering a follow-up `Inquiry` only if the settled `amount` diverged unexpectedly from what the user annotated).
3. **Tier 2 — Bounded candidate matching on `pending_transaction_id: null`**: Always process `removed` by transitioning unlinked `Pending Holds` into a short-lived `removed_unmatched` state rather than deleting them. When an `added` `Posted Transaction` arrives with `pending_transaction_id: null` on the same `account_id`, search `removed_unmatched` (and still-active) `Pending Holds` within a rolling 1–14 day window matching on `authorized_date` proximity, shared `counterparties[].entity_id` / normalized `original_description` tokens, and either exact/tip-adjusted amount proximity or known pre-authorization sentinels ($1.00, $100.00, $125.00, $150.00, $175.00).
4. **Tier 3 — Conversational `Inquiry` disambiguation**: If an unmatched `removed` `Pending Hold` **had a user `Annotation` or `Flag`** and a candidate `Posted Transaction` is plausible but uncertain, emit an `Inquiry` asking the user to confirm whether the settled charge supersedes their annotated `Pending Hold` so user context is never silently dropped.

---

### 1.3 Vendor & Description Fields for Garbled Bank Strings

Plaid exposes four distinct merchant/text fields on each transaction object ([Plaid `/transactions/sync` API Reference](https://plaid.com/docs/api/products/transactions/#transactionssync); [Plaid Transactions Data Guide](https://plaid.com/docs/transactions/transactions-data/); [Plaid OpenAPI Specification](https://github.com/plaid/plaid-openapi)):

| Field | Request Requirement | Type | What It Contains & Behavior on Garbled Strings |
| :--- | :--- | :--- | :--- |
| **`original_description`** | Must set `options.include_original_description: true` in `/transactions/sync` request | `string \| null` | **Verbatim, unedited institution string** (e.g., `"SQ *BLUE BOTTLE COFFEE 0412 PITTSBURGH PA"` or `"ACH WEB-INIT PNC CARD PYMT 94812"`). Omitted/`null` unless `include_original_description: true` is passed. Essential for `Recognition Patterns` when enrichment fails or strips store numbers/ACH IDs. |
| **`name`** | Always returned | `string` | Plaid's lightly cleaned display description derived from the institution string; falls back to raw-like text when no merchant entity is recognized. |
| **`merchant_name`** | Always returned | `string \| null` | Plaid's standardized, canonical merchant brand (e.g., `"Blue Bottle Coffee"`). Returns **`null`** for transactions without a retail merchant counterpart (such as `Internal Transfers`, ACH credits, ATM activity, checks, or unrecognized local vendors). |
| **`counterparties`** | Always returned | `Counterparty[]` | Structured array of extracted entities (`merchant`, `financial_institution`, `payment_app`, `marketplace`, `payment_terminal`, `income_source`), each carrying `name`, `type`, `entity_id`, `website`, `logo_url`, and `confidence_level` (`VERY_HIGH`, `HIGH`, `MEDIUM`, `LOW`, `UNKNOWN`). Separates a payment processor (`Square`, `Toast`, `PayPal`) from the underlying merchant when both appear in the bank string. |

> **Implication for `Recognition Patterns` and `Inquiries`**: Always pass `"options": { "include_original_description": true, "personal_finance_category_version": "v2" }` (or current PFC version in `plaid-openapi`) on `/transactions/sync` ([Plaid `/transactions/sync` API Reference](https://plaid.com/docs/api/products/transactions/#transactionssync); [Plaid OpenAPI Specification](https://github.com/plaid/plaid-openapi)). `Recognition Patterns` should be able to anchor on `counterparties[].entity_id` when `confidence_level` is `VERY_HIGH`/`HIGH`, while falling back to substring patterns against `original_description` when `merchant_name` is `null` or payment-app wrappers (`Zelle`, `Venmo`, `SQ *`, `TST*`) obscure the counterparty.

---

### 1.4 Webhooks (`SYNC_UPDATES_AVAILABLE`) & Realistic Refresh Latency

- **Primary webhook**: For `/transactions/sync` integrations, Plaid dispatches `{ "webhook_type": "TRANSACTIONS", "webhook_code": "SYNC_UPDATES_AVAILABLE", "item_id": "...", "initial_update_complete": true, "historical_update_complete": true }` whenever new `added`, `modified`, or `removed` entries are detected ([Plaid Transactions Webhooks Reference](https://plaid.com/docs/api/products/transactions/#sync_updates_available)).
- **Background refresh cadence (not real-time card-swipe streaming)**: Plaid polls/refreshes financial institutions automatically **1 to 4 times per day** (roughly every 6–24 hours depending on the institution's upstream connection and throttling rules) ([Plaid Transactions Webhooks & Refresh Guide](https://plaid.com/docs/transactions/webhooks/); [Plaid `/item/get` Status Reference](https://plaid.com/docs/api/items/#itemget)). Last refresh timestamps are exposed on `/item/get` at `item.status.transactions.last_successful_update`.
- **What this means for user experience**: Unlike native PNC mobile push notifications (which fire within seconds of a card network authorization), a Plaid-driven Discord `Inquiry` will typically arrive **several hours after a purchase** during the next scheduled extraction window.
- **On-demand `/transactions/refresh`**: Plaid offers `/transactions/refresh` to request an immediate institution pull (which subsequently emits `SYNC_UPDATES_AVAILABLE` if new transactions exist), **but `/transactions/refresh` is an add-on per-call billed product** and not intended for high-frequency background polling ([Plaid `/transactions/refresh` API Reference](https://plaid.com/docs/api/products/transactions/#transactionsrefresh); [Plaid Account Billing Docs](https://plaid.com/docs/account/billing/)). It should only be wired, if enabled at all, to an explicit user-triggered Discord command (e.g., `/sync-now`).

---

## 2. Multi-Account `Internal Transfer` Detection Fields

### 2.1 Fields Provided by Plaid

When funds move between two `Linked Accounts` owned by the user (for example, PNC Virtual Wallet Spend → Reserve/Growth savings, or PNC Checking → an external/internal credit card), each side of the movement is ingested independently under its own `account_id` ([Plaid `/transactions/sync` API Reference](https://plaid.com/docs/api/products/transactions/#transactionssync)):

1. **Unified `amount` sign convention**:
   - **`amount > 0`**: Outflow from that `account_id` (money leaving a checking account, or a purchase increasing credit card balance).
   - **`amount < 0`**: Inflow into that `account_id` (money deposited into a savings account, or a payment reducing a credit card balance).
   - This sign rule is uniform across depository and credit account types ([Plaid `/transactions/sync` API Reference](https://plaid.com/docs/api/products/transactions/#transactionssync)). Therefore, an `Internal Transfer` of `$500.00` always appears as **`+500.00` on the source `Linked Account`** and **`-500.00` on the destination `Linked Account`**.
2. **`personal_finance_category` (PFC)**:
   Plaid's two-level taxonomy (`primary`, `detailed`, plus `confidence_level`) includes transfer- and repayment-specific categories ([Plaid Personal Finance Category Taxonomy CSV](https://plaid.com/documents/transactions-personal-finance-category-taxonomy.csv); [Plaid Transactions Data Guide](https://plaid.com/docs/transactions/transactions-data/)):
   - `TRANSFER_OUT`: `TRANSFER_OUT_ACCOUNT_TRANSFER`, `TRANSFER_OUT_SAVINGS`, `TRANSFER_OUT_INVESTMENT_AND_RETIREMENT_FUNDS`, `TRANSFER_OUT_WITHDRAWAL`, `TRANSFER_OUT_OTHER_TRANSFER_OUT`.
   - `TRANSFER_IN`: `TRANSFER_IN_ACCOUNT_TRANSFER`, `TRANSFER_IN_SAVINGS`, `TRANSFER_IN_DEPOSIT`, `TRANSFER_IN_CASH_ADVANCES_AND_LOANS`, `TRANSFER_IN_INVESTMENT_AND_RETIREMENT_FUNDS`, `TRANSFER_IN_OTHER_TRANSFER_IN`.
   - `LOAN_PAYMENTS`: `LOAN_PAYMENTS_CREDIT_CARD_PAYMENT` (critical because paying a linked credit card from a linked checking account is often categorized under `LOAN_PAYMENTS_CREDIT_CARD_PAYMENT` on one or both legs rather than `TRANSFER_OUT_ACCOUNT_TRANSFER`!), alongside car, student loan, personal loan, and mortgage payment subcategories.
3. **`payment_meta` object**:
   Always returned as a container object with nullable subfields: `reference_number`, `ppd_id` (ACH Prearranged Payment and Deposit ID), `payee`, `payer`, `by_order_of`, `payment_method`, `payment_processor`, and `reason` ([Plaid `/transactions/sync` API Reference](https://plaid.com/docs/api/products/transactions/#transactionssync)).
4. **Dates, channel, and counterparties**:
   `date` (ISO-8601 posting date), `authorized_date`, `payment_channel` (`"online"` or `"other"`), `original_description`, and `counterparties` (which may identify the opposing `financial_institution` or `payment_app` such as Zelle/Venmo) ([Plaid `/transactions/sync` API Reference](https://plaid.com/docs/api/products/transactions/#transactionssync)).

### 2.2 Bank-Payload Ambiguities Requiring Cross-Account Matching & `Inquiries`

Plaid **does not** link the two legs of an `Internal Transfer` across accounts—even when both `Linked Accounts` belong to the same PNC `Item` ([Plaid Transactions Data Guide](https://plaid.com/docs/transactions/transactions-data/)). Real-world bank payloads leave four concrete ambiguities:

1. **Sparse `payment_meta`**: On consumer bank feeds (including OAuth/FDX bank APIs), `payment_meta.reference_number`, `ppd_id`, `payer`, and `payee` are predominantly `null`; trace numbers or partial last-4 account masks (e.g., `"ONLINE TRANSFER TO XXXXX1234"`) appear inside `original_description` rather than structured `payment_meta` fields ([Plaid `/transactions/sync` API Reference](https://plaid.com/docs/api/products/transactions/#transactionssync)).
2. **Asymmetric ACH settlement lag**: An inter-bank ACH transfer or credit card payment commonly debits the source `Linked Account` (`+amount`) 1–3 business days before or after the credit (`-amount`) posts on the destination `Linked Account`. During the intermediate window, only one leg exists in the database.
3. **External P2P / unlinked-account collisions**: Plaid categorizes Zelle, Venmo, Cash App, and ACH transfers to *other people* or *unlinked external accounts* under `TRANSFER_OUT` / `TRANSFER_IN` as well ([Plaid Personal Finance Category Taxonomy CSV](https://plaid.com/documents/transactions-personal-finance-category-taxonomy.csv)). Treating every `TRANSFER_OUT` as an `Internal Transfer` would silently hide real external spending (e.g., paying rent or splitting dinner via Zelle); treating every `TRANSFER_OUT` as spending would double-count credit card payments and savings sweeps.
4. **Identical recurring dollar amounts**: Multiple transfers of the exact same round amount (e.g., `$200.00`) within the same week can create ambiguous candidate pairings across `Linked Accounts`.

> **Design Implication**: Classify a transaction as a confirmed `Internal Transfer` **only** when either (a) an opposing leg (`amount_a == -amount_b`, `account_id_a != account_id_b`, posting `date` within ±4 business days) is matched across two `Linked Accounts`, or (b) an explicit user-confirmed `Recognition Pattern` identifies a specific unlinked destination (or internal account mask in `original_description`). When a `TRANSFER_IN` / `TRANSFER_OUT` / `LOAN_PAYMENTS_CREDIT_CARD_PAYMENT` leg remains unmatched after a grace window (or looks like Zelle/Venmo), fire an `Inquiry` so the user can supply an `Annotation` (e.g., external spending vs. transfer) and optionally establish a `Recognition Pattern`.

---

## 3. Personal-Use Access, PNC Bank Coverage, & Fallback Providers

### 3.1 Plaid Developer Tiers: Legacy "Limited Production" vs. Current "Trial Plan"

Plaid restructured pre-commercial production access, which materially affects personal-use developers connecting US OAuth institutions like PNC Bank:

- **Legacy Limited Production restriction**: Historically, Plaid's *Limited Production* environment blocked connections to US OAuth financial institutions (including PNC, Chase, Bank of America, Wells Fargo, Citi, and Capital One) until the developer completed full commercial Production approval and company OAuth registration ([Plaid OAuth Guide](https://plaid.com/docs/link/oauth/); [Plaid Sandbox & Environments Docs](https://plaid.com/docs/sandbox/)).
- **Current free Trial plan**: For newer US and Canadian developer accounts, Plaid replaced Limited Production with a free **Trial plan** providing live Production access capped at **10 Production Items lifetime** with **no time-based expiration** ([Plaid Account Billing & Plans](https://plaid.com/docs/account/billing/); [Plaid Launch Checklist](https://plaid.com/docs/launch-checklist/)).
- **Immediate US OAuth access on Trial plans**: Plaid documents that the **Trial plan includes immediate out-of-the-box access to almost all US OAuth institutions**—allowing personal/hobby exploration with real bank accounts without completing full corporate OAuth registration or signing a paid commercial contract ([Plaid OAuth Guide](https://plaid.com/docs/link/oauth/); [Plaid Account Billing & Plans](https://plaid.com/docs/account/billing/)). *(Exception: a tiny subset of institutions with separate bespoke approval rules—historically Charles Schwab—may still require full Production registration, whereas PNC Bank is included in standard OAuth access).*
- **Critical 10-Item lifetime quota caveat**: On the Trial plan, calling `/item/remove` **does not restore or refund** any of the 10 Production Item slots ([Plaid Account Billing & Plans](https://plaid.com/docs/account/billing/)). Every fresh Plaid Link flow that exchanges a public token for a new `Item` consumes 1 of the 10 lifetime slots; re-authenticating an *existing* `Item` via **Plaid Link update mode** does **not** consume a new slot. Moving beyond 10 lifetime Items requires upgrading to a paid Production plan (Pay-as-you-go or Growth) and completing full company OAuth registration (privacy policy, business details, security questionnaire, and app branding metadata) ([Plaid OAuth Guide](https://plaid.com/docs/link/oauth/); [Plaid Account Billing & Plans](https://plaid.com/docs/account/billing/)).

### 3.2 PNC Bank Specifics on Plaid

- **OAuth via Akoya / FDX (no credential scraping)**: PNC Bank (`ins_13`) authenticates exclusively through an OAuth redirect backed by PNC's bilateral open-banking integration with **Akoya** (FDX API standard), rather than legacy username/password scraping ([PNC Account Linking & Third-Party Security](https://www.pnc.com/en/customer-service/account-linking.html); [Plaid OAuth Guide](https://plaid.com/docs/link/oauth/)). A single PNC `Item` can grant access to multiple PNC `Linked Accounts` (e.g., Virtual Wallet Spend, Reserve, Growth, and PNC credit cards selected during consent) while consuming only **1** Plaid `Item` slot.
- **Annual OAuth consent expiration (`ITEM_LOGIN_REQUIRED`)**: Per Plaid's institution-specific OAuth documentation, **PNC OAuth consent expires once every 12 months** ([Plaid OAuth Guide — Institution-Specific Behaviors](https://plaid.com/docs/link/oauth/)). Upon expiration, the `Item` transitions to `ITEM_LOGIN_REQUIRED` (emitting an `ITEM` `ERROR` / `PENDING_EXPIRATION` / `PENDING_DISCONNECT` webhook), requiring the user to re-authorize through **Plaid Link update mode** (which preserves the existing `item_id`, `account_id`s, `/transactions/sync` cursor, and Trial-plan Item quota) ([Plaid Link Update Mode Docs](https://plaid.com/docs/link/update-mode/); [Plaid OAuth Guide](https://plaid.com/docs/link/oauth/)).
- **Tokenized Account Numbers (TANs)**: For Auth/Transfer endpoints, PNC issues non-expiring Tokenized Account Numbers rather than raw routing/account numbers; for `/transactions/sync`, `account_id` and 4-digit `mask` remain stable across the life of the `Item` ([Plaid OAuth Guide](https://plaid.com/docs/link/oauth/)). Users can also inspect or revoke Plaid's token at any time inside the PNC Mobile App under *Profile → Security → Apps with Access* ([PNC Account Linking & Third-Party Security](https://www.pnc.com/en/customer-service/account-linking.html)).

---

### 3.3 Personal-Use Fallback APIs (Teller & SimpleFIN Bridge)

If Plaid's irreversible 10-Item Trial ceiling becomes restrictive over years of personal use—or if Plaid tightens Trial-plan OAuth eligibility—two developer-accessible alternatives exist:

| Capability | Plaid (Trial Plan) | Teller (`teller.io`) | SimpleFIN Bridge (`beta-bridge.simplefin.org`) |
| :--- | :--- | :--- | :--- |
| **Personal-Tier Cost & Quota** | **$0**, **10 Production Items** lifetime (`/item/remove` does not reclaim slots) ([Plaid Billing](https://plaid.com/docs/account/billing/)) | **$0 Development tier**, up to **100 live enrollments**; requires client **mTLS** certificate (`certificate.pem` + `private_key.pem`) ([Teller Pricing](https://teller.io/pricing); [Teller Authentication Docs](https://teller.io/docs/api/authentication)) | **$1.50/mo or $15.00/yr** flat consumer subscription; up to **25 institutions** and **25 apps** ([SimpleFIN Bridge](https://beta-bridge.simplefin.org/)) |
| **PNC Bank Coverage** | Official bilateral OAuth via Akoya/FDX; 12-month consent lifecycle ([Plaid OAuth Guide](https://plaid.com/docs/link/oauth/); [PNC Account Linking](https://www.pnc.com/en/customer-service/account-linking.html)) | Direct API integration, though developer reports note intermittent friction on certain PNC sub-accounts/MFA challenges compared to FDX OAuth aggregators ([Teller Docs](https://teller.io/docs/api)) | Supported via **MX** commercial aggregator backend ([SimpleFIN Bridge Developer Info](https://beta-bridge.simplefin.org/info/developers)) |
| **`Pending Hold` Support** | Full (`pending: true/false`) via `/transactions/sync` `added`/`modified`/`removed` ([Plaid `/transactions/sync`](https://plaid.com/docs/api/products/transactions/#transactionssync)) | `GET /accounts/:id/transactions` returns `status: "pending" \| "posted"` ([Teller Transactions API](https://teller.io/docs/api/account/transactions/)) | Opt-in via `GET /accounts?version=2&pending=1`; returns `pending: true` and `posted: 0` ([SimpleFIN Protocol Spec](https://www.simplefin.org/protocol.html)) |
| **Pending → Posted Link ID** | `pending_transaction_id` provided when matched (`null` on heavy drift) ([Plaid Transactions Data](https://plaid.com/docs/transactions/transactions-data/)) | **No static ID guarantee**—transaction ID can change on settlement; requires date-window re-fetch + fuzzy matching ([Teller Transactions API](https://teller.io/docs/api/account/transactions/)) | **No link ID**—returns point-in-time snapshot within `start-date`/`end-date`; requires local snapshot diffing + fuzzy matching ([SimpleFIN Protocol Spec](https://www.simplefin.org/protocol.html)) |
| **Webhooks & Refresh Cadence** | `SYNC_UPDATES_AVAILABLE` webhook; 1–4× daily background refresh ([Plaid Webhooks](https://plaid.com/docs/transactions/webhooks/)) | Enrollment/transaction webhooks supported; live pull on API request ([Teller Webhooks Docs](https://teller.io/docs/api/webhooks)) | **No webhooks**; designed for ~1× daily scheduled HTTP Basic Auth polling ([SimpleFIN Bridge Developer Info](https://beta-bridge.simplefin.org/info/developers)) |
| **Sign Convention** | `amount > 0` outflow, `amount < 0` inflow ([Plaid `/transactions/sync`](https://plaid.com/docs/api/products/transactions/#transactionssync)) | Signed numeric string (institution/account-type dependent; verify per account type) ([Teller Transactions API](https://teller.io/docs/api/account/transactions/)) | Numeric string: **`amount > 0` deposit/inflow, `amount < 0` outflow** (opposite of Plaid!) ([SimpleFIN Protocol Spec](https://www.simplefin.org/protocol.html)) |

---

## 4. Architectural Summary for `finance-discord-bot`

1. **Primary Provider Choice**: Start with **Plaid (Trial plan)** for PNC Bank because it uses PNC's official FDX/Akoya OAuth flow, supports webhooks (`SYNC_UPDATES_AVAILABLE`), provides `original_description` + `counterparties` + `personal_finance_category`, and supplies `pending_transaction_id` for common `Pending Hold` settlements—while strictly protecting the 10-Item lifetime quota by implementing **Plaid Link update mode** for PNC's annual `ITEM_LOGIN_REQUIRED` consent renewal and never using `/item/remove` as a troubleshooting reset.
2. **Provider-Agnostic Ingestion Boundary**: Normalize provider payloads (inverting signs where needed, e.g., Plaid outflow `+` vs. SimpleFIN outflow `-`) behind a clean repository/adapter boundary so **SimpleFIN Bridge** ($15/yr via MX) or **Teller** (100 free live mTLS enrollments) can be plugged in without rewriting domain logic for `Pending Holds`, `Posted Transactions`, `Internal Transfers`, `Annotations`, `Inquiries`, `Flags`, or `Recognition Patterns`.
3. **Mandatory Two-Phase Reconciliation**: Never assume `pending_transaction_id` is non-null, and never cascade-delete user `Annotations` or `Flags` when `/transactions/sync` emits a `Pending Hold` in `removed`. Pair deterministic `pending_transaction_id` promotion with bounded fuzzy settlement matching and conversational `Inquiry` fallback.

---

## Primary Sources

- Plaid `/transactions/sync` API Reference: <https://plaid.com/docs/api/products/transactions/#transactionssync>
- Plaid `/transactions/refresh` API Reference: <https://plaid.com/docs/api/products/transactions/#transactionsrefresh>
- Plaid `SYNC_UPDATES_AVAILABLE` Webhook Reference: <https://plaid.com/docs/api/products/transactions/#sync_updates_available>
- Plaid Transactions Data & Pending-to-Posted Lifecycle Guide: <https://plaid.com/docs/transactions/transactions-data/>
- Plaid Transactions Webhooks & Background Refresh Guide: <https://plaid.com/docs/transactions/webhooks/>
- Plaid Transactions Error Reference (`TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION`): <https://plaid.com/docs/errors/transactions/#transactions_sync_mutation_during_pagination>
- Plaid `/item/get` API Reference: <https://plaid.com/docs/api/items/#itemget>
- Plaid Personal Finance Category Taxonomy CSV: <https://plaid.com/documents/transactions-personal-finance-category-taxonomy.csv>
- Plaid Official OpenAPI Specification Repository: <https://github.com/plaid/plaid-openapi>
- Plaid OAuth Guide & Institution-Specific Behaviors (PNC Bank): <https://plaid.com/docs/link/oauth/>
- Plaid Link Update Mode Documentation: <https://plaid.com/docs/link/update-mode/>
- Plaid Account Billing, Trial Plan Limits, & Pricing Documentation: <https://plaid.com/docs/account/billing/>
- Plaid Sandbox & Development Environments Overview: <https://plaid.com/docs/sandbox/>
- Plaid Launch Checklist: <https://plaid.com/docs/launch-checklist/>
- PNC Bank Third-Party Account Linking & Akoya Open-Banking Overview: <https://www.pnc.com/en/customer-service/account-linking.html>
- Teller API Reference Overview: <https://teller.io/docs/api>
- Teller Authentication & mTLS Documentation: <https://teller.io/docs/api/authentication>
- Teller Account Transactions Endpoint Reference: <https://teller.io/docs/api/account/transactions/>
- Teller Webhooks Documentation: <https://teller.io/docs/api/webhooks>
- Teller Pricing & Developer Tiers: <https://teller.io/pricing>
- SimpleFIN Protocol Specification: <https://www.simplefin.org/protocol.html>
- SimpleFIN Bridge Overview & Pricing: <https://beta-bridge.simplefin.org/>
- SimpleFIN Bridge Developer Guide: <https://beta-bridge.simplefin.org/info/developers>
