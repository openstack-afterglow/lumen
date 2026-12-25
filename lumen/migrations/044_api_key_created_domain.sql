-- Record the Keystone domain of the project that was active when an API key was created, so administrators
-- can tell which domain a key was created in. NULL means the origin is unknown (keys created before this column);
-- ownership and billing are unchanged (personal keys stay owner_user_id keys, service keys stay domain-owned).
ALTER TABLE chat_api_keys
    ADD COLUMN IF NOT EXISTS created_domain_id VARCHAR(64) NULL AFTER created_by_user_id,
    ADD INDEX IF NOT EXISTS idx_chat_api_keys_created_domain (created_domain_id);
