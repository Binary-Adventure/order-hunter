-- Sales OS shadow-import schema, migration 001.
-- WAL and foreign_keys are enabled per-connection in db.connect(), not here.

CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE opportunity (
    id             INTEGER PRIMARY KEY,
    title          TEXT,
    vertical       TEXT,
    created_at     TEXT NOT NULL,
    policy_version TEXT
);

CREATE TABLE listing (
    id             INTEGER PRIMARY KEY,
    opportunity_id INTEGER NOT NULL REFERENCES opportunity (id),
    source         TEXT NOT NULL,
    external_id    TEXT NOT NULL,
    url            TEXT,
    title          TEXT,
    text           TEXT,
    budget_text    TEXT,
    category       TEXT,
    published_at   TEXT,
    deadline_at    TEXT,
    state          TEXT NOT NULL DEFAULT 'unknown'
                   CHECK (state IN ('open', 'closed', 'expired', 'unknown')),
    review_state   TEXT NOT NULL DEFAULT 'new'
                   CHECK (review_state IN ('new', 'needs_detail', 'triaged', 'skipped')),
    vertical       TEXT,
    extra_fit      INTEGER NOT NULL DEFAULT 0 CHECK (extra_fit IN (0, 1)),
    policy_version TEXT,
    legacy_status  TEXT,
    note           TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    UNIQUE (source, external_id)
);

CREATE TABLE sighting (
    id           INTEGER PRIMARY KEY,
    listing_id   INTEGER NOT NULL REFERENCES listing (id),
    seen_via     TEXT NOT NULL,
    external_ref TEXT,
    first_seen   TEXT,
    last_seen    TEXT,
    raw_json     TEXT,
    created_at   TEXT NOT NULL,
    UNIQUE (seen_via, external_ref)
);

CREATE TABLE duplicate_link (
    id           INTEGER PRIMARY KEY,
    listing_a_id INTEGER NOT NULL REFERENCES listing (id),
    listing_b_id INTEGER NOT NULL REFERENCES listing (id),
    kind         TEXT NOT NULL
                 CHECK (kind IN ('cross_post', 'probable', 'same_opportunity')),
    confidence   TEXT NOT NULL DEFAULT 'probable',
    reason       TEXT,
    created_at   TEXT NOT NULL,
    UNIQUE (listing_a_id, listing_b_id)
);

CREATE TABLE assessment (
    id                          INTEGER PRIMARY KEY,
    listing_id                  INTEGER NOT NULL REFERENCES listing (id),
    policy_version              TEXT NOT NULL,
    vertical                    TEXT,
    decision                    TEXT NOT NULL
                                CHECK (decision IN ('allow', 'skip', 'extra_fit', 'ambiguous')),
    fit                         REAL,
    allowed_to_respond          INTEGER NOT NULL DEFAULT 0,
    acceptance_template_required INTEGER NOT NULL DEFAULT 0,
    review_required             INTEGER NOT NULL DEFAULT 0,
    reason_codes                TEXT,
    notes                       TEXT,
    source                      TEXT NOT NULL,
    created_at                  TEXT NOT NULL,
    UNIQUE (listing_id, policy_version, source)
);

CREATE TABLE proposal (
    id         INTEGER PRIMARY KEY,
    listing_id INTEGER NOT NULL REFERENCES listing (id),
    version    INTEGER NOT NULL DEFAULT 1,
    price      INTEGER,
    currency   TEXT,
    text       TEXT,
    notes      TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (listing_id, version)
);

CREATE TABLE response (
    id          INTEGER PRIMARY KEY,
    listing_id  INTEGER NOT NULL REFERENCES listing (id),
    proposal_id INTEGER REFERENCES proposal (id),
    channel     TEXT,
    status      TEXT NOT NULL
                CHECK (status IN ('draft', 'ready', 'sending', 'sent', 'failed',
                                  'replied', 'qualified', 'won', 'lost')),
    is_offer    INTEGER NOT NULL DEFAULT 1 CHECK (is_offer IN (0, 1)),
    sent_at     TEXT,
    note        TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    UNIQUE (listing_id)
);

CREATE TABLE event (
    id             INTEGER PRIMARY KEY,
    entity_type    TEXT NOT NULL
                   CHECK (entity_type IN ('listing', 'opportunity', 'listing_assessment',
                                          'proposal', 'response')),
    entity_id      INTEGER NOT NULL,
    type           TEXT NOT NULL
                   CHECK (type IN ('discovered', 'assessed', 'drafted', 'sent', 'viewed',
                                   'replied', 'qualified', 'won', 'lost', 'skipped',
                                   'closed', 'reassessed', 'status_changed')),
    occurred_at    TEXT NOT NULL,
    actor          TEXT NOT NULL,
    policy_version TEXT,
    data           TEXT,
    dedupe_key     TEXT UNIQUE,
    created_at     TEXT NOT NULL
);

-- Events are the audit trail: no updates, no deletes, ever.
CREATE TRIGGER event_no_update
BEFORE UPDATE ON event
BEGIN
    SELECT RAISE(ABORT, 'events are append-only');
END;

CREATE TRIGGER event_no_delete
BEFORE DELETE ON event
BEGIN
    SELECT RAISE(ABORT, 'events are append-only');
END;

CREATE TABLE followup (
    id          INTEGER PRIMARY KEY,
    listing_id  INTEGER NOT NULL REFERENCES listing (id),
    response_id INTEGER REFERENCES response (id),
    due_at      TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done', 'cancelled')),
    note        TEXT,
    created_at  TEXT NOT NULL
);

CREATE TABLE ingestion_run (
    id          INTEGER PRIMARY KEY,
    source      TEXT NOT NULL,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    status      TEXT NOT NULL,
    fetched     INTEGER NOT NULL DEFAULT 0,
    imported    INTEGER NOT NULL DEFAULT 0,
    skipped     INTEGER NOT NULL DEFAULT 0,
    errors      INTEGER NOT NULL DEFAULT 0,
    note        TEXT
);

CREATE TABLE job (
    id         INTEGER PRIMARY KEY,
    kind       TEXT NOT NULL,
    payload    TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'pending'
               CHECK (status IN ('pending', 'running', 'done', 'failed')),
    attempts   INTEGER NOT NULL DEFAULT 0,
    result     TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE alert_outbox (
    id           INTEGER PRIMARY KEY,
    alert_key    TEXT NOT NULL UNIQUE,
    chat_id      TEXT,
    text         TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'sent', 'failed')),
    created_at   TEXT NOT NULL,
    delivered_at TEXT
);

CREATE INDEX idx_listing_opportunity ON listing (opportunity_id);
CREATE INDEX idx_sighting_listing ON sighting (listing_id);
CREATE INDEX idx_event_entity ON event (entity_type, entity_id);
CREATE INDEX idx_assessment_listing ON assessment (listing_id);
-- response (listing_id) is covered by its UNIQUE constraint.
