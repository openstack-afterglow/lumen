-- Request and token rates per minute and per hour (UTC), including refused calls that never reach the usage ledger.
-- Empty strings and api_key_id 0 stand for "none" because the dimensions form the upsert key. Additive.
CREATE TABLE IF NOT EXISTS chat_usage_rates (
    grain VARCHAR(6) NOT NULL,
    bucket_start DATETIME NOT NULL,
    user_id VARCHAR(64) NOT NULL DEFAULT '',
    payer_domain_id VARCHAR(64) NOT NULL DEFAULT '',
    project_id VARCHAR(64) NOT NULL DEFAULT '',
    api_key_id BIGINT NOT NULL DEFAULT 0,
    model_name VARCHAR(190) NOT NULL DEFAULT '',
    source VARCHAR(10) NOT NULL,
    outcome VARCHAR(16) NOT NULL,
    requests BIGINT NOT NULL DEFAULT 0,
    input_tokens BIGINT NOT NULL DEFAULT 0,
    cached_input_tokens BIGINT NOT NULL DEFAULT 0,
    output_tokens BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (grain, bucket_start, user_id, payer_domain_id, project_id, api_key_id, model_name, source, outcome),
    INDEX idx_usage_rates_user (user_id, grain, bucket_start),
    INDEX idx_usage_rates_payer_domain (payer_domain_id, grain, bucket_start),
    INDEX idx_usage_rates_api_key (api_key_id, grain, bucket_start),
    CONSTRAINT ck_usage_rates_grain CHECK (grain IN ('minute', 'hour')),
    CONSTRAINT ck_usage_rates_outcome CHECK (outcome IN ('success', 'lumen_limited', 'provider_limited', 'error'))
) ENGINE=InnoDB;
