-- Initial schema (spec section 4.3). Times are ISO 8601 strings with an offset.

CREATE TABLE runs (
    id            TEXT PRIMARY KEY,                -- run_id, YYYY-MM-DD-HHMM
    created_at    TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('running', 'ok', 'failed', 'cancelled')),
    method        TEXT,
    model         TEXT,
    window_hours  INTEGER,
    items         INTEGER,
    feed_errors   INTEGER,
    input_tokens  INTEGER,
    output_tokens INTEGER,
    cost_usd      REAL,
    error         TEXT,
    has_radio     INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE jobs (
    id         INTEGER PRIMARY KEY,
    kind       TEXT NOT NULL CHECK (kind IN ('digest', 'radio')),
    run_id     TEXT,
    status     TEXT NOT NULL CHECK (status IN ('queued', 'running', 'ok', 'failed', 'cancelled')),
    trigger    TEXT NOT NULL CHECK (trigger IN ('manual', 'schedule', 'cli')),
    started_at TEXT,
    ended_at   TEXT,
    error      TEXT
);
CREATE INDEX jobs_status ON jobs (status);
CREATE INDEX jobs_trigger_started ON jobs (trigger, started_at);

CREATE TABLE feedback (
    id         INTEGER PRIMARY KEY,
    run_id     TEXT NOT NULL,
    item_key   TEXT NOT NULL,                      -- slug, or ref when there is no slug
    kind       TEXT NOT NULL CHECK (kind IN ('up', 'down', 'done')),
    area       TEXT,
    headline   TEXT,
    source     TEXT,
    created_at TEXT NOT NULL,
    undone_at  TEXT
);
CREATE INDEX feedback_item ON feedback (run_id, item_key);

CREATE TABLE tts_usage (
    id            INTEGER PRIMARY KEY,
    provider      TEXT NOT NULL,
    model         TEXT NOT NULL,
    day           TEXT NOT NULL,                   -- YYYY-MM-DD in the provider's quota zone
    job_id        INTEGER,
    ok            INTEGER,                         -- NULL while the request is in flight
    input_tokens  INTEGER,
    output_tokens INTEGER,
    cost_usd      REAL,
    created_at    TEXT NOT NULL,
    kind          TEXT NOT NULL DEFAULT 'request'  -- request: one attempt sent (failures count)
                  CHECK (kind IN ('request', 'day_exhausted'))  -- day_exhausted: a per-day 429, the day's count is the cap
);
CREATE INDEX tts_usage_day ON tts_usage (provider, model, day);

CREATE TABLE prefs (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL                            -- JSON value
);
