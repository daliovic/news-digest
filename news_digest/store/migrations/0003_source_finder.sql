-- The source finder (spec sections 4.3 and 10): a new job kind and the proposals table.

-- SQLite cannot change a CHECK constraint, so the jobs table is made again with the new kind.
CREATE TABLE jobs_new (
    id         INTEGER PRIMARY KEY,
    kind       TEXT NOT NULL CHECK (kind IN ('digest', 'radio', 'source_finder')),
    run_id     TEXT,
    status     TEXT NOT NULL CHECK (status IN ('queued', 'running', 'ok', 'failed', 'cancelled')),
    trigger    TEXT NOT NULL CHECK (trigger IN ('manual', 'schedule', 'cli')),
    started_at TEXT,
    ended_at   TEXT,
    error      TEXT
);
INSERT INTO jobs_new (id, kind, run_id, status, trigger, started_at, ended_at, error)
    SELECT id, kind, run_id, status, trigger, started_at, ended_at, error FROM jobs;
DROP TABLE jobs;
ALTER TABLE jobs_new RENAME TO jobs;
CREATE INDEX jobs_status ON jobs (status);
CREATE INDEX jobs_trigger_started ON jobs (trigger, started_at);

-- One row per candidate URL the source finder returned. A URL is stored once: a rejected one is never proposed
-- again; a failed one (the app check refused it) may be checked again in a later search.
CREATE TABLE source_proposals (
    id           INTEGER PRIMARY KEY,
    url          TEXT NOT NULL UNIQUE,      -- the candidate URL, normalized (finder.candidates.url_key)
    feed_url     TEXT,                      -- the URL that answered, after redirects (added on accept)
    title        TEXT,                      -- the feed's own title, if it has one
    site_name    TEXT NOT NULL,             -- from the model
    area         TEXT NOT NULL,
    section      TEXT NOT NULL,
    language     TEXT NOT NULL,
    reason       TEXT NOT NULL,             -- from the model, shown as escaped text
    check_ok     INTEGER NOT NULL,          -- 1: the app check passed
    check_detail TEXT NOT NULL,             -- what the check found, or why it refused the feed
    items        INTEGER,                   -- items in the feed
    recent_items INTEGER,                   -- items in the last 14 days
    status       TEXT NOT NULL CHECK (status IN ('proposed', 'accepted', 'rejected', 'failed')),
    job_id       INTEGER,
    created_at   TEXT NOT NULL,
    decided_at   TEXT
);
CREATE INDEX source_proposals_status ON source_proposals (status);
