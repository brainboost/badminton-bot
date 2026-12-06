-- Per-booking attendance polls (docs/superpowers/specs/2026-12-06-play-noshow-polls-design.md).
-- One poll per booking request; reservation_id is the session's anchor row (lowest id).
-- Registrations themselves live in match_registrations (001_init.sql).
CREATE TABLE IF NOT EXISTS booking_polls (
    id               BIGSERIAL PRIMARY KEY,
    telegram_poll_id TEXT NOT NULL UNIQUE,    -- the id poll_answer updates carry
    reservation_id   BIGINT NOT NULL UNIQUE REFERENCES reservations(id) ON DELETE CASCADE,
    organizer_id     BIGINT NOT NULL,
    chat_id          BIGINT NOT NULL,
    message_id       BIGINT NOT NULL,
    club_id          TEXT NOT NULL,
    sport            TEXT NOT NULL,
    close_at         TIMESTAMPTZ NOT NULL,    -- cancel deadline minus the margin
    closed_at        TIMESTAMPTZ,
    players          INT,                     -- headcount at close
    created          TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS booking_polls_due_idx ON booking_polls (close_at) WHERE closed_at IS NULL;

CREATE TABLE IF NOT EXISTS poll_votes (
    poll_id    BIGINT NOT NULL REFERENCES booking_polls(id) ON DELETE CASCADE,
    voter_id   BIGINT NOT NULL,
    voter_name TEXT NOT NULL,
    option_ids INT[] NOT NULL,                -- indexes into the poll's options
    updated    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (poll_id, voter_id)
);
