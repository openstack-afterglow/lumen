-- Remember where an imported skill came from (skills.sh directory) and the digest of the imported SKILL.md.
-- NULL for skills written by hand. Additive; nothing reads these columns for authorization.
ALTER TABLE chat_skills
    ADD COLUMN IF NOT EXISTS source_ref VARCHAR(300) NULL AFTER managed_by_package,
    ADD COLUMN IF NOT EXISTS source_digest CHAR(64) NULL AFTER source_ref;
