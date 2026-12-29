-- 0002_readonly_role_and_views.sql
-- Non-secret sync-status view over plaid_items (explicitly excludes opaque cursor)

CREATE OR REPLACE VIEW plaid_sync_status AS
SELECT
    item_id,
    institution_id,
    institution_name,
    consent_expiration_time,
    last_successful_update,
    status,
    created_at,
    updated_at
FROM plaid_items;
