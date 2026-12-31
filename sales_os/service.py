"""Write side of the Sales OS shadow store: listings, sightings, responses, events."""

import json
import sqlite3

from sales_os.db import utc_now
from sales_os.normalize import canonical_url

# Mirror of the CHECK constraints in migrations/001_init.sql: INSERT OR IGNORE would
# swallow CHECK failures silently, so event fields are validated up front.
_EVENT_ENTITIES = ("listing", "opportunity", "listing_assessment", "proposal", "response")
_EVENT_TYPES = (
    "discovered", "assessed", "drafted", "sent", "viewed", "replied", "qualified",
    "won", "lost", "skipped", "closed", "reassessed", "status_changed",
)


class ResponseExists(Exception):
    """Raised when a response already exists for the listing (one row per listing)."""


def record_event(
    conn: sqlite3.Connection,
    entity_type: str,
    entity_id: int,
    type: str,
    occurred_at: str,
    actor: str = "import",
    data: dict | list | None = None,
    dedupe_key: str | None = None,
    policy_version: str | None = None,
) -> int | None:
    """Append an event; returns the new id, or None when dedupe_key already existed."""
    if entity_type not in _EVENT_ENTITIES:
        raise ValueError(f"unknown event entity_type: {entity_type!r}")
    if type not in _EVENT_TYPES:
        raise ValueError(f"unknown event type: {type!r}")
    if not occurred_at or not actor:
        raise ValueError("occurred_at and actor must be non-empty")
    payload = json.dumps(data, ensure_ascii=False) if data is not None else None
    cur = conn.execute(
        "INSERT OR IGNORE INTO event"
        " (entity_type, entity_id, type, occurred_at, actor, policy_version, data, dedupe_key, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (entity_type, entity_id, type, occurred_at, actor, policy_version, payload, dedupe_key, utc_now()),
    )
    return cur.lastrowid if cur.rowcount else None


def get_or_create_opportunity(
    conn: sqlite3.Connection, title: str | None, created_at: str, policy_version: str | None = None
) -> int:
    """Existing opportunity with the same title, or a new one; cross-posts share one row."""
    if title is not None:
        row = conn.execute("SELECT id FROM opportunity WHERE title = ?", (title,)).fetchone()
        if row is not None:
            return row[0]
    cur = conn.execute(
        "INSERT INTO opportunity (title, created_at, policy_version) VALUES (?, ?, ?)",
        (title, created_at, policy_version),
    )
    return cur.lastrowid


def get_listing(conn: sqlite3.Connection, source: str, external_id: str) -> sqlite3.Row | None:
    """The listing row for (source, external_id); None when absent."""
    if not source or not external_id:
        raise ValueError("source and external_id must be non-empty")
    return conn.execute(
        "SELECT * FROM listing WHERE source = ? AND external_id = ?", (source, external_id)
    ).fetchone()


def find_listing_by_url_key(conn: sqlite3.Connection, url_key: str | None) -> int | None:
    """Id of the first listing stored with this canonical URL key."""
    if not url_key:
        return None
    row = conn.execute(
        "SELECT id FROM listing WHERE url_key = ? ORDER BY id LIMIT 1", (url_key,)
    ).fetchone()
    return row[0] if row is not None else None


def get_or_create_listing(
    conn: sqlite3.Connection,
    *,
    source: str,
    external_id: str,
    opportunity_id: int | None = None,
    url: str | None = None,
    url_key: str | None = None,
    title: str | None = None,
    text: str | None = None,
    budget_text: str | None = None,
    category: str | None = None,
    published_at: str | None = None,
    deadline_at: str | None = None,
    vertical: str | None = None,
    extra_fit: int | None = 0,
    policy_version: str | None = None,
    legacy_status: str | None = None,
    note: str | None = None,
    state: str | None = None,
    review_state: str | None = None,
    created_at: str | None = None,
) -> tuple[int, bool]:
    """Find the listing by (source, external_id) and refresh its content fields,
    or insert it (creating an opportunity when needed). Returns (id, created).
    """
    if not source or not external_id:
        raise ValueError("source and external_id must be non-empty")
    # an explicit url_key wins; otherwise it is derived from the canonical url
    url_key = url_key or canonical_url(url)
    row = get_listing(conn, source, external_id)
    if row is not None:
        _refresh_listing(
            conn, row, opportunity_id=opportunity_id, url=url, url_key=url_key, title=title,
            text=text, budget_text=budget_text, category=category, published_at=published_at,
            deadline_at=deadline_at, note=note,
        )
        return row["id"], False
    if opportunity_id is None:
        opportunity_id = get_or_create_opportunity(
            conn, title or f"{source}:{external_id}", utc_now(), policy_version
        )
    # None must not clobber the schema defaults (state/review_state are NOT NULL)
    state = state or "unknown"
    review_state = review_state or "new"
    extra_fit = extra_fit or 0
    now = utc_now()
    cur = conn.execute(
        "INSERT INTO listing (opportunity_id, source, external_id, url, url_key, title, text,"
        " budget_text, category, published_at, deadline_at, state, review_state, vertical,"
        " extra_fit, policy_version, legacy_status, note, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (opportunity_id, source, external_id, url, url_key, title, text, budget_text, category,
         published_at, deadline_at, state, review_state, vertical, extra_fit,
         policy_version, legacy_status, note, created_at or now, now),
    )
    return cur.lastrowid, True


def _refresh_listing(conn: sqlite3.Connection, row: sqlite3.Row, **fields) -> None:
    """Fill missing or changed content fields; never clears data that is already there."""
    updates = {}
    for name, value in fields.items():
        if value is None or value == "":
            continue
        if name == "opportunity_id" and row["opportunity_id"] is not None:
            continue  # the opportunity assigned at creation is stable
        if row[name] != value:
            updates[name] = value
    if not updates:
        return
    updates["updated_at"] = utc_now()
    assignments = ", ".join(f"{name} = ?" for name in updates)
    conn.execute(f"UPDATE listing SET {assignments} WHERE id = ?", (*updates.values(), row["id"]))


def request_detail(
    conn: sqlite3.Connection, listing_id: int, reason: str, extra: dict | None = None
) -> int | None:
    """Queue a detail fetch for the listing; None when one is already
    pending, running or done. Listings still in review become needs_detail.
    """
    if not listing_id or not reason:
        raise ValueError("listing_id and reason must be non-empty")
    active = conn.execute(
        "SELECT 1 FROM job WHERE kind = 'detail'"
        " AND json_extract(payload, '$.listing_id') = ?"
        " AND status IN ('pending', 'running', 'done') LIMIT 1",
        (listing_id,),
    ).fetchone()
    if active is not None:
        return None
    payload = json.dumps(
        {"listing_id": listing_id, "reason": reason, **(extra or {})}, ensure_ascii=False
    )
    now = utc_now()
    cur = conn.execute(
        "INSERT INTO job (kind, payload, status, attempts, created_at, updated_at)"
        " VALUES ('detail', ?, 'pending', 0, ?, ?)",
        (payload, now, now),
    )
    conn.execute(
        "UPDATE listing SET review_state = 'needs_detail', updated_at = ?"
        " WHERE id = ? AND review_state = 'new'",
        (now, listing_id),
    )
    return cur.lastrowid


def add_sighting(
    conn: sqlite3.Connection,
    listing_id: int,
    seen_via: str,
    external_ref: str,
    first_seen: str | None = None,
    last_seen: str | None = None,
    raw: dict | list | None = None,
) -> bool:
    """Record where the listing was seen; False when (seen_via, external_ref) is already known."""
    if not seen_via or not external_ref:
        # a NULL external_ref would defeat the UNIQUE(seen_via, external_ref) dedupe
        raise ValueError("seen_via and external_ref must be non-empty")
    now = utc_now()
    cur = conn.execute(
        "INSERT OR IGNORE INTO sighting"
        " (listing_id, seen_via, external_ref, first_seen, last_seen, raw_json, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (listing_id, seen_via, external_ref, first_seen or now, last_seen or now,
         json.dumps(raw, ensure_ascii=False) if raw is not None else None, now),
    )
    return bool(cur.rowcount)


def add_response(
    conn: sqlite3.Connection,
    listing_id: int,
    *,
    channel: str | None = None,
    status: str = "draft",
    is_offer: int = 1,
    proposal_id: int | None = None,
    sent_at: str | None = None,
    note: str | None = None,
) -> int:
    """Create the single response row for a listing; ResponseExists if it already has one."""
    row = conn.execute("SELECT id FROM response WHERE listing_id = ?", (listing_id,)).fetchone()
    if row is not None:
        raise ResponseExists(f"response for listing {listing_id} already exists")
    now = utc_now()
    cur = conn.execute(
        "INSERT INTO response"
        " (listing_id, proposal_id, channel, status, is_offer, sent_at, note, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (listing_id, proposal_id, channel, status, is_offer, sent_at, note, now, now),
    )
    return cur.lastrowid
