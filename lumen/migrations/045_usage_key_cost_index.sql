-- API key monthly/weekly caps sum credited cost per key while the payer lock is held. A key with a long history made
-- that sum take over a second, so concurrent calls queued on the lock (and other users of a shared domain pool waited
-- with them). The covering index lets the sum read the index only. Additive; the old indexes stay.
ALTER TABLE chat_usage_logs
    ADD INDEX IF NOT EXISTS idx_chat_usage_api_key_cost (api_key_id, created_at, source, credited_cost);
