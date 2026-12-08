-- The cache of stage A of the two-stage digest (pipeline/understand.py): one profile independent note per
-- article. `cache_key` is the hash of canonical URL, content hash, output language and prompt version. Rows
-- hold no profile text and no user id; articles of private sources are never written here.
CREATE TABLE article_understandings (
    cache_key TEXT PRIMARY KEY,
    url TEXT NOT NULL,             -- canonical URL (tracking parameters, fragment and trailing slash removed)
    content_hash TEXT NOT NULL,    -- sha256 of the article text as read
    language TEXT NOT NULL,        -- output language of the note
    prompt_version TEXT NOT NULL,
    note TEXT NOT NULL,            -- JSON: language, summary, key_facts, entities, topics
    method TEXT NOT NULL,
    model TEXT NOT NULL,           -- the model asked for
    answered_model TEXT,           -- the model the answer named, when the method gives it
    created_at TEXT NOT NULL,      -- UTC, ISO 8601
    input_tokens INTEGER NOT NULL,  -- this note's share of its call (see batch_size)
    output_tokens INTEGER NOT NULL,
    cost_usd REAL,                 -- this note's share of its call, NULL when the cost is unknown
    batch_size INTEGER NOT NULL    -- notes written by the same call
);
CREATE INDEX article_understandings_created ON article_understandings (created_at);
