-- Existing image runs remain private; publishing is explicit.
ALTER TABLE chat_runs
    ADD COLUMN IF NOT EXISTS image_share_domain_id VARCHAR(64) NULL,
    ADD COLUMN IF NOT EXISTS image_owner_name VARCHAR(255) NULL,
    ADD INDEX IF NOT EXISTS idx_chat_runs_image_shared (image_share_domain_id, run_kind, status, created_at, id),
    ADD INDEX IF NOT EXISTS idx_chat_runs_image_mine (project_id, user_id, run_kind, status, created_at, id);
