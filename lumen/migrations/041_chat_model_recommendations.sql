ALTER TABLE llm_models
    ADD COLUMN recommend_rank INT NULL,
    ADD COLUMN fallback_group VARCHAR(64) NULL,
    ADD COLUMN is_default_chat BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN default_chat_slot INT GENERATED ALWAYS AS (CASE WHEN is_default_chat THEN 1 ELSE NULL END) STORED,
    ADD CONSTRAINT chk_llm_models_recommend_rank CHECK (recommend_rank >= 1),
    ADD UNIQUE KEY uq_llm_models_recommend_rank (recommend_rank),
    ADD UNIQUE KEY uq_llm_models_default_chat (default_chat_slot);
