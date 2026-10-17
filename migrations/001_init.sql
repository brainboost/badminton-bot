CREATE TABLE IF NOT EXISTS users (
    id         BIGINT PRIMARY KEY,           -- Telegram user id
    chat_id    BIGINT UNIQUE,                -- private chat id; NULL until the user writes privately
    user_name  TEXT,
    full_name  TEXT,
    phone      TEXT,                         -- future BLIK settlements
    lang       TEXT NOT NULL DEFAULT 'en',
    created    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS club_schedules (
    club_id      TEXT NOT NULL,
    sport        TEXT,
    date         DATE NOT NULL,
    court        TEXT NOT NULL,                -- location_name, e.g. 'Badminton 1'
    location_id  TEXT NOT NULL,
    time_slot    TIME NOT NULL,
    is_available BOOLEAN NOT NULL,
    updated      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (club_id, date, location_id, time_slot)
);

CREATE TABLE IF NOT EXISTS reservations (
    id             BIGSERIAL PRIMARY KEY,
    reservation_id TEXT NOT NULL UNIQUE,       -- TwojTenis booking id
    user_id        BIGINT NOT NULL REFERENCES users(id),
    club_id        TEXT NOT NULL,
    sport          TEXT NOT NULL DEFAULT 'badminton',
    location_id    TEXT,
    date           DATE NOT NULL,
    time_start     TIME NOT NULL,
    time_end       TIME NOT NULL,
    court          TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'active',
    created        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS reservations_date_idx ON reservations (date);

CREATE TABLE IF NOT EXISTS match_registrations (
    id             BIGSERIAL PRIMARY KEY,
    reservation_id BIGINT NOT NULL REFERENCES reservations(id) ON DELETE CASCADE,
    player_id      BIGINT NOT NULL REFERENCES users(id),
    status         TEXT NOT NULL DEFAULT 'confirmed' CHECK (status IN ('confirmed', 'cancelled')),
    registered_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (reservation_id, player_id)
);
