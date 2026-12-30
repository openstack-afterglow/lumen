-- Usage limit notices that Afterglow delivers: one row per limit, period, threshold and recipient.
-- An empty recipient_user_id addresses the managers of domain_id; member rows of a domain pool carry no numbers.
-- usage_limit_scan is one row: the worker lease and how far the usage rates have been evaluated. Additive.
CREATE TABLE IF NOT EXISTS usage_limit_events (
    id BIGINT NOT NULL AUTO_INCREMENT,
    kind VARCHAR(24) NOT NULL,
    subject_id VARCHAR(64) NOT NULL,
    period_start DATE NOT NULL,
    threshold SMALLINT NOT NULL,
    recipient_user_id VARCHAR(64) NOT NULL DEFAULT '',
    domain_id VARCHAR(64) NULL,
    label VARCHAR(100) NULL,
    used_credits DECIMAL(18,8) NULL,
    limit_credits DECIMAL(18,8) NULL,
    resets_at DATETIME NULL,
    created_at DATETIME(6) NOT NULL,
    acknowledged_at DATETIME(6) NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_usage_limit_event (kind, subject_id, period_start, threshold, recipient_user_id),
    INDEX idx_usage_limit_event_pending (acknowledged_at, id),
    INDEX idx_usage_limit_event_created (created_at),
    CONSTRAINT ck_usage_limit_event_threshold CHECK (threshold IN (80, 100))
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS usage_limit_scan (
    id SMALLINT NOT NULL,
    lease_until DATETIME(6) NOT NULL,
    scanned_until DATETIME(6) NOT NULL,
    PRIMARY KEY (id)
) ENGINE=InnoDB;
