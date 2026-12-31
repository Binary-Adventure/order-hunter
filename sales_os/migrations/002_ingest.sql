-- Sales OS unified ingestion, migration 002: listing.url_key dedupe key and
-- per-source cursor/health state for the ingest loop.

ALTER TABLE listing ADD COLUMN url_key TEXT;
CREATE INDEX idx_listing_url_key ON listing (url_key);

CREATE TABLE source_state (
    source               TEXT PRIMARY KEY,
    cursor               TEXT,
    cursor_at            TEXT,
    cursor_json          TEXT,
    overlap_seconds      INTEGER NOT NULL DEFAULT 21600,
    last_run_at          TEXT,
    last_ok_at           TEXT,
    last_error_at        TEXT,
    last_error           TEXT,
    last_note            TEXT,
    last_status          TEXT NOT NULL DEFAULT '',
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_fetched         INTEGER NOT NULL DEFAULT 0,
    last_new             INTEGER NOT NULL DEFAULT 0,
    total_runs           INTEGER NOT NULL DEFAULT 0,
    total_errors         INTEGER NOT NULL DEFAULT 0,
    total_fetched        INTEGER NOT NULL DEFAULT 0,
    total_new            INTEGER NOT NULL DEFAULT 0,
    updated_at           TEXT NOT NULL
);
