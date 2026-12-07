CREATE TABLE IF NOT EXISTS sessions (
    id            TEXT    PRIMARY KEY,
    interface     TEXT    NOT NULL CHECK (interface IN ('web', 'slack')),
    history       TEXT    NOT NULL DEFAULT '[]',
    turn_count    INTEGER NOT NULL DEFAULT 0,
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_sessions_updated ON sessions (updated_at);

-- Write-only by contract: Sherlock never reads this table back.
CREATE TABLE IF NOT EXISTS audit (
    id            TEXT    PRIMARY KEY DEFAULT (lower(hex(randomblob(16)))),
    ts            TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    session_id    TEXT    NOT NULL,
    interface     TEXT    NOT NULL DEFAULT 'web' CHECK (interface IN ('web', 'slack')),
    operator_id   TEXT    NOT NULL DEFAULT 'unknown',
    operator_name TEXT    NOT NULL DEFAULT '',
    channel       TEXT,
    kb_version    TEXT,
    question      TEXT    NOT NULL,
    response      TEXT    NOT NULL,
    tools_used    TEXT    NOT NULL DEFAULT '[]',
    model         TEXT,
    -- this question's share, not the conversation's running total
    cost_usd           REAL    NOT NULL DEFAULT 0,
    input_tokens       INTEGER NOT NULL DEFAULT 0,
    output_tokens      INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens  INTEGER NOT NULL DEFAULT 0,
    latency_ms    INTEGER NOT NULL DEFAULT 0,
    filter_hit    INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit (ts);
CREATE INDEX IF NOT EXISTS idx_audit_session ON audit (session_id);
CREATE INDEX IF NOT EXISTS idx_audit_operator ON audit (operator_id, ts);
