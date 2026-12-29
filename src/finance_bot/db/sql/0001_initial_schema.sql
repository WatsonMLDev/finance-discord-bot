-- 0001_initial_schema.sql
-- Core Postgres ledger, Plaid sync, and folder-agent harness schema (ADRs 0001-0005)

CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- 1. Plaid sync state per connected Item (cursor is opaque and excluded from RO view)
CREATE TABLE plaid_items (
    item_id text PRIMARY KEY,
    institution_id text,
    institution_name text,
    cursor text,
    consent_expiration_time timestamptz,
    last_successful_update timestamptz,
    status text NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'login_required', 'error', 'revoked')),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- 2. Sync execution log (one row per sync run/batch)
CREATE TABLE sync_runs (
    sync_run_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    item_id text NOT NULL REFERENCES plaid_items(item_id),
    status text NOT NULL
        CHECK (status IN ('running', 'succeeded', 'failed')),
    added_count integer NOT NULL DEFAULT 0,
    modified_count integer NOT NULL DEFAULT 0,
    removed_count integer NOT NULL DEFAULT 0,
    error_detail text,
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz
);

CREATE INDEX idx_sync_runs_item_started ON sync_runs (item_id, started_at DESC);

-- 3. Linked Accounts (upserted via /accounts/get before /transactions/sync)
CREATE TABLE linked_accounts (
    linked_account_id text PRIMARY KEY,
    item_id text NOT NULL REFERENCES plaid_items(item_id),
    name text NOT NULL,
    official_name text,
    mask text,
    type text NOT NULL,
    subtype text,
    current_balance numeric(14, 2),
    available_balance numeric(14, 2),
    iso_currency_code text NOT NULL DEFAULT 'USD',
    last_synced_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX idx_linked_accounts_item_id ON linked_accounts (item_id);

-- 4. Ledger Entries (Pending Holds and Posted Transactions)
CREATE TABLE ledger_entries (
    entry_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    plaid_transaction_id text NOT NULL UNIQUE,
    linked_account_id text NOT NULL REFERENCES linked_accounts(linked_account_id),
    status text NOT NULL
        CHECK (status IN ('pending', 'posted', 'superseded', 'removed')),
    superseded_by_entry_id uuid REFERENCES ledger_entries(entry_id),
    removed_at timestamptz,

    -- Financial & date fields
    amount numeric(14, 2) NOT NULL,
    iso_currency_code text NOT NULL DEFAULT 'USD',
    date date NOT NULL,
    authorized_date date,
    authorized_datetime timestamptz,
    datetime timestamptz,

    -- Immutable raw Plaid evidence columns
    original_description text,
    plaid_name text,
    merchant_name text,
    personal_finance_category_primary text,
    personal_finance_category_detailed text,
    personal_finance_category_confidence text,
    payment_channel text,
    transaction_code text,
    counterparties jsonb,
    raw_payload jsonb NOT NULL DEFAULT '{}'::jsonb,

    -- Active classification columns
    category text,
    merchant_display text,
    classified_by text
        CHECK (classified_by IS NULL OR classified_by IN ('plaid', 'pattern', 'user')),
    pattern_ref text,
    classified_at timestamptz,

    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX idx_ledger_entries_account_date ON ledger_entries (linked_account_id, date DESC);
CREATE INDEX idx_ledger_entries_status ON ledger_entries (status);
CREATE INDEX idx_ledger_entries_category ON ledger_entries (category);
CREATE INDEX idx_ledger_entries_pattern_ref ON ledger_entries (pattern_ref);
CREATE INDEX idx_ledger_entries_superseded_by ON ledger_entries (superseded_by_entry_id);

-- Trigram GIN indexes for text search across immutable Plaid text columns
CREATE INDEX idx_ledger_entries_original_desc_trgm
    ON ledger_entries USING gin (original_description gin_trgm_ops);
CREATE INDEX idx_ledger_entries_plaid_name_trgm
    ON ledger_entries USING gin (plaid_name gin_trgm_ops);
CREATE INDEX idx_ledger_entries_merchant_name_trgm
    ON ledger_entries USING gin (merchant_name gin_trgm_ops);

-- 5. Append-only Annotations (multiple per entry; latest is current summary)
CREATE TABLE entry_annotations (
    annotation_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    entry_id uuid NOT NULL REFERENCES ledger_entries(entry_id),
    body text NOT NULL,
    created_by text NOT NULL DEFAULT 'user',
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX idx_entry_annotations_entry_created
    ON entry_annotations (entry_id, created_at DESC);

-- 6. Multi-flag markers (open text flag_type per ADR 0004)
CREATE TABLE entry_flags (
    flag_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    entry_id uuid NOT NULL REFERENCES ledger_entries(entry_id),
    flag_type text NOT NULL,
    status text NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'resolved')),
    reason text,
    resolution text,
    created_at timestamptz NOT NULL DEFAULT now(),
    resolved_at timestamptz
);

CREATE INDEX idx_entry_flags_entry_status ON entry_flags (entry_id, status);
CREATE INDEX idx_entry_flags_type_status ON entry_flags (flag_type, status);

-- 7. Multi-leg Internal Transfer pairings
CREATE TABLE internal_transfers (
    transfer_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    out_entry_id uuid NOT NULL REFERENCES ledger_entries(entry_id),
    in_entry_id uuid NOT NULL REFERENCES ledger_entries(entry_id),
    match_method text NOT NULL
        CHECK (match_method IN ('mask_and_auth', 'mask_only', 'auth_datetime', 'fuzzy_window', 'manual')),
    status text NOT NULL DEFAULT 'auto_matched'
        CHECK (status IN ('auto_matched', 'confirmed', 'rejected')),
    paired_at timestamptz NOT NULL DEFAULT now(),
    decided_by text,
    CHECK (out_entry_id <> in_entry_id),
    UNIQUE (out_entry_id, in_entry_id)
);

CREATE INDEX idx_internal_transfers_out_entry ON internal_transfers (out_entry_id);
CREATE INDEX idx_internal_transfers_in_entry ON internal_transfers (in_entry_id);
CREATE INDEX idx_internal_transfers_status ON internal_transfers (status);

-- 8. Assistant-initiated Inquiries and Discord thread mapping
CREATE TABLE inquiries (
    inquiry_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    entry_id uuid REFERENCES ledger_entries(entry_id),
    transfer_id uuid REFERENCES internal_transfers(transfer_id),
    kind text NOT NULL,
    reason text NOT NULL,
    status text NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'resolved', 'dismissed')),
    discord_channel_id text,
    discord_thread_id text,
    discord_message_id text,
    created_at timestamptz NOT NULL DEFAULT now(),
    resolved_at timestamptz,
    CHECK (entry_id IS NOT NULL OR transfer_id IS NOT NULL)
);

CREATE INDEX idx_inquiries_status ON inquiries (status);
CREATE INDEX idx_inquiries_entry_id ON inquiries (entry_id);
CREATE INDEX idx_inquiries_transfer_id ON inquiries (transfer_id);
CREATE INDEX idx_inquiries_discord_thread ON inquiries (discord_thread_id);

-- 9. Append-only Ledger Audit Log (for traceability and rollback-pattern)
CREATE TABLE ledger_audit_log (
    audit_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    batch_id uuid,
    run_id text,
    entry_id uuid REFERENCES ledger_entries(entry_id),
    action text NOT NULL,
    reason text NOT NULL,
    pattern_ref text,
    before_snapshot jsonb,
    after_snapshot jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX idx_ledger_audit_log_entry_created ON ledger_audit_log (entry_id, created_at DESC);
CREATE INDEX idx_ledger_audit_log_batch_id ON ledger_audit_log (batch_id);
CREATE INDEX idx_ledger_audit_log_pattern_ref ON ledger_audit_log (pattern_ref);

-- 10. Single-row Vault revision counter (updated under PG advisory lock)
CREATE TABLE vault_state (
    id integer PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    rev bigint NOT NULL DEFAULT 0,
    updated_at timestamptz NOT NULL DEFAULT now()
);

INSERT INTO vault_state (id, rev) VALUES (1, 0) ON CONFLICT (id) DO NOTHING;

-- 11. Tier 3 Vault conflict proposals (parked for Discord HITL resolution)
CREATE TABLE vault_conflict_proposals (
    proposal_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id text NOT NULL,
    base_rev bigint NOT NULL,
    live_rev bigint NOT NULL,
    file_path text NOT NULL,
    reason text NOT NULL,
    diff_text text NOT NULL,
    proposed_content text,
    discord_thread_payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    discord_thread_id text,
    status text NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'kept_live', 'applied_proposed', 'edited_manually', 'dismissed')),
    created_at timestamptz NOT NULL DEFAULT now(),
    resolved_at timestamptz
);

CREATE INDEX idx_vault_conflict_proposals_status ON vault_conflict_proposals (status);

-- 12. Stateless host LLM loop sessions & turns
CREATE TABLE agent_sessions (
    session_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    stage text NOT NULL,
    discord_channel_id text,
    discord_thread_id text,
    inquiry_id uuid REFERENCES inquiries(inquiry_id),
    proposal_id uuid REFERENCES vault_conflict_proposals(proposal_id),
    status text NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'completed', 'parked', 'failed')),
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX idx_agent_sessions_discord_thread ON agent_sessions (discord_thread_id);

CREATE TABLE agent_turns (
    turn_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    session_id uuid NOT NULL REFERENCES agent_sessions(session_id) ON DELETE CASCADE,
    turn_index integer NOT NULL,
    role text NOT NULL
        CHECK (role IN ('user', 'assistant', 'system', 'tool')),
    content text,
    tool_calls jsonb,
    tool_results jsonb,
    vault_base_rev bigint,
    vault_committed_rev bigint,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (session_id, turn_index)
);

CREATE INDEX idx_agent_turns_session_idx ON agent_turns (session_id, turn_index);
