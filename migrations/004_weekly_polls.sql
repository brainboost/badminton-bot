-- Weekly attendance poll (docs/superpowers/specs/2026-11-29-weekly-poll-design.md).
-- One row per posted poll; (poll_id, slot_date) makes posting idempotent.
CREATE TABLE IF NOT EXISTS weekly_polls (
    id         BIGSERIAL PRIMARY KEY,
    poll_id    TEXT NOT NULL,                -- template id, e.g. 'sat-badminton'
    slot_date  DATE NOT NULL,                -- the game day
    chat_id    BIGINT NOT NULL,
    message_id BIGINT NOT NULL,
    players    INT,                          -- tally at close; NULL until closed or if no tally
    closed_at  TIMESTAMPTZ,
    created    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (poll_id, slot_date)
);
