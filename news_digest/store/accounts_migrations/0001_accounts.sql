-- Accounts for remote_access = "login" (architecture section 7). Times are ISO 8601 UTC strings
-- (YYYY-MM-DDTHH:MM:SS+00:00), so text order is time order. Tokens are never stored: only their SHA-256 (hex).
-- The tables are ready for many users (Option B): roles, identities other than "password", invites.

CREATE TABLE users (
    id            INTEGER PRIMARY KEY,
    email         TEXT NOT NULL UNIQUE,            -- lowercase
    password_hash TEXT,                            -- argon2id (PHC string); NULL for a user with no password
    role          TEXT NOT NULL CHECK (role IN ('admin', 'user')),
    status        TEXT NOT NULL CHECK (status IN ('active', 'disabled')),
    created_at    TEXT NOT NULL
);

-- How a user signs in. Only provider 'password' (subject = the email) is used today.
CREATE TABLE identities (
    id       INTEGER PRIMARY KEY,
    user_id  INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    subject  TEXT NOT NULL,
    UNIQUE (provider, subject)
);
CREATE INDEX identities_user ON identities (user_id);

CREATE TABLE sessions (
    id         INTEGER PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE,               -- SHA-256 of the session cookie value
    csrf_hash  TEXT NOT NULL,                      -- SHA-256 of this session's write token
    user_id    INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,                      -- rolling: moved forward while the session is used
    last_seen  TEXT NOT NULL,
    reauth_at  TEXT NOT NULL,                      -- last time the password was entered in this session
    user_agent TEXT NOT NULL DEFAULT ''
);
CREATE INDEX sessions_user ON sessions (user_id);
CREATE INDEX sessions_expires ON sessions (expires_at);

-- Invites (Option B). The table only: nothing makes or uses an invite yet.
CREATE TABLE invites (
    id         INTEGER PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE,
    created_by INTEGER REFERENCES users (id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_by    INTEGER REFERENCES users (id) ON DELETE SET NULL,
    used_at    TEXT
);
