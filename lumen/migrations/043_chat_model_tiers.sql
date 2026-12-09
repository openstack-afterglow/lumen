-- Administrator-defined model tiers (exp, slow, default, smol): each tier is an ordered fallback chain whose
-- first member is the tier's primary model, plus one default model per non-chat role. These supersede the 041
-- per-model recommendation columns, which stay in place unused; any 041 selection is carried into the default tier.
CREATE TABLE IF NOT EXISTS chat_model_tier_members (
    tier VARCHAR(8) NOT NULL,
    position INT NOT NULL,
    model_id BIGINT NOT NULL,
    PRIMARY KEY (tier, position),
    UNIQUE KEY uq_chat_model_tier_member (tier, model_id),
    KEY idx_chat_model_tier_model (model_id),
    CONSTRAINT fk_chat_model_tier_model FOREIGN KEY (model_id) REFERENCES llm_models (id) ON DELETE CASCADE,
    CONSTRAINT ck_chat_model_tier_name CHECK (tier IN ('exp', 'slow', 'default', 'smol')),
    CONSTRAINT ck_chat_model_tier_position CHECK (position >= 1)
);

CREATE TABLE IF NOT EXISTS chat_model_role_defaults (
    role VARCHAR(16) NOT NULL PRIMARY KEY,
    model_id BIGINT NOT NULL,
    KEY idx_chat_model_role_default_model (model_id),
    CONSTRAINT fk_chat_model_role_default_model FOREIGN KEY (model_id) REFERENCES llm_models (id) ON DELETE CASCADE,
    CONSTRAINT ck_chat_model_role_name CHECK (role IN ('search', 'image', 'tts', 'stt', 'realtime', 'embedding', 'decision'))
);

INSERT INTO chat_model_tier_members (tier, position, model_id)
SELECT 'default', ROW_NUMBER() OVER (ORDER BY is_default_chat DESC, recommend_rank), id
FROM llm_models
WHERE recommend_rank IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM chat_model_tier_members WHERE tier = 'default');
