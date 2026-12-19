-- Controller-only, non-secret Drover create identity. Pool leases remain authoritative.
-- No credentials, canonical request bodies, kubeconfigs or provider messages are stored.
CREATE TABLE IF NOT EXISTS chat_runtime_environments (
    deployment_id VARCHAR(64) NOT NULL,
    pool_name VARCHAR(64) NOT NULL,
    pool_id CHAR(36) NOT NULL,
    active_generation INT NULL,
    owner_fence BIGINT NOT NULL DEFAULT 0,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
    PRIMARY KEY (deployment_id, pool_name),
    UNIQUE KEY uq_runtime_environment_pool (pool_id),
    CONSTRAINT fk_runtime_environment_pool FOREIGN KEY (pool_id) REFERENCES chat_runtime_pools (id) ON DELETE RESTRICT,
    CONSTRAINT ck_runtime_environment_fence CHECK (owner_fence >= 0),
    CONSTRAINT ck_runtime_environment_active CHECK (active_generation IS NULL OR active_generation > 0)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS chat_environment_generations (
    deployment_id VARCHAR(64) NOT NULL,
    pool_name VARCHAR(64) NOT NULL,
    generation INT NOT NULL,
    intent_digest CHAR(64) NOT NULL,
    idempotency_key CHAR(36) NOT NULL,
    owner_project_id VARCHAR(64) NOT NULL,
    state VARCHAR(20) NOT NULL DEFAULT 'prepared',
    cluster_id VARCHAR(190) NULL,
    operation_id VARCHAR(190) NULL,
    submitting_fence BIGINT NULL,
    submitted_at DATETIME(6) NULL,
    observed_at DATETIME(6) NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
    PRIMARY KEY (deployment_id, pool_name, generation),
    UNIQUE KEY uq_environment_generation_key (deployment_id, pool_name, idempotency_key),
    CONSTRAINT fk_environment_generation_environment FOREIGN KEY (deployment_id, pool_name)
        REFERENCES chat_runtime_environments (deployment_id, pool_name) ON DELETE RESTRICT,
    CONSTRAINT ck_environment_generation_number CHECK (generation > 0),
    CONSTRAINT ck_environment_generation_fence CHECK (submitting_fence IS NULL OR submitting_fence > 0),
    CONSTRAINT ck_environment_generation_state CHECK (
        state IN ('prepared','submitting','observing','qualified','active','draining','deleted','failed','unknown')
    )
) ENGINE=InnoDB;
