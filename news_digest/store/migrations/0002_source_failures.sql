-- Sources that fail run after run (spec 4.3, Settings > Sources). One row per source whose fetch failed in the
-- last runs in a row; a source that is read again without an error loses its row.

CREATE TABLE source_failures (
    source     TEXT PRIMARY KEY,           -- the source name in sources.json
    streak     INTEGER NOT NULL,           -- runs in a row whose fetch gave this source an error
    last_error TEXT NOT NULL,              -- the error of the last of those runs, without the source name
    last_run   TEXT NOT NULL               -- run_id of that run
);
