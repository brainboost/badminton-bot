-- Chat history and user memory (docs/superpowers/specs/2026-10-28-chat-history-design.md).
-- One consent gates everything: without memory_consent = true nothing below is written or read.
ALTER TABLE users ADD COLUMN IF NOT EXISTS memory_consent BOOLEAN;  -- NULL = not asked yet
ALTER TABLE users ADD COLUMN IF NOT EXISTS preferred_name TEXT;
ALTER TABLE users ADD COLUMN IF NOT EXISTS level SMALLINT CHECK (level BETWEEN 1 AND 5);
ALTER TABLE users ADD COLUMN IF NOT EXISTS onboarding TEXT;          -- 'name' while waiting for it

CREATE TABLE IF NOT EXISTS user_activity (
    id       BIGSERIAL PRIMARY KEY,
    user_id  BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    chat_id  BIGINT NOT NULL,
    kind     TEXT NOT NULL CHECK (kind IN ('chat', 'command')),
    content  TEXT NOT NULL,                  -- the question, or the command line
    reply    TEXT,                           -- the bot's answer (chat only)
    created  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS user_activity_user_chat_idx
    ON user_activity (user_id, chat_id, created DESC);
