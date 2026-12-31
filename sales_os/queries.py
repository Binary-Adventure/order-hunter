"""Read-only queries: pipeline report, listing view, source health, queues."""

import json
import sqlite3


def _group(conn: sqlite3.Connection, sql: str) -> dict:
    return {row[0]: row[1] for row in conn.execute(sql)}


def _reason_codes(raw) -> list:
    """Assessment reason_codes JSON as a list; missing, broken or non-list JSON -> []."""
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


# A sent offer is proven by a 'sent' event on either entity: the service layer
# writes it on the response, funnel/legacy imports on the listing.
_OFFER_SENT_EVENT = (
    " SELECT 1 FROM event e WHERE e.type = 'sent' AND ("
    " (e.entity_type = 'response' AND e.entity_id = r.id)"
    " OR (e.entity_type = 'listing' AND e.entity_id = r.listing_id)))"
)


def report(conn: sqlite3.Connection) -> dict:
    """Counters for the shadow-import report; safe on an empty database."""
    return {
        "listings_total": conn.execute("SELECT COUNT(*) FROM listing").fetchone()[0],
        "listings_by_source": _group(conn, "SELECT source, COUNT(*) FROM listing GROUP BY source"),
        "listings_by_state": _group(conn, "SELECT state, COUNT(*) FROM listing GROUP BY state"),
        "listings_by_review": _group(conn, "SELECT review_state, COUNT(*) FROM listing GROUP BY review_state"),
        "opportunities": conn.execute("SELECT COUNT(*) FROM opportunity").fetchone()[0],
        "sightings": conn.execute("SELECT COUNT(*) FROM sighting").fetchone()[0],
        "duplicate_links": conn.execute("SELECT COUNT(*) FROM duplicate_link").fetchone()[0],
        "extra_fit_listings": conn.execute("SELECT COUNT(*) FROM listing WHERE extra_fit = 1").fetchone()[0],
        "responses_total": conn.execute("SELECT COUNT(*) FROM response").fetchone()[0],
        "responses_by_status": _group(conn, "SELECT status, COUNT(*) FROM response GROUP BY status"),
        "responses_offers_by_status": _group(
            conn, "SELECT status, COUNT(*) FROM response WHERE is_offer = 1 GROUP BY status"
        ),
        "events_by_type": _group(conn, "SELECT type, COUNT(*) FROM event GROUP BY type"),
        "sent_offers": conn.execute(
            "SELECT COUNT(DISTINCT r.id) FROM response r WHERE r.is_offer = 1 AND EXISTS ("
            + _OFFER_SENT_EVENT
        ).fetchone()[0],
        "sent_offer_ids": [
            row[0] for row in conn.execute(
                "SELECT DISTINCT l.external_id FROM listing l JOIN response r ON r.listing_id = l.id"
                " WHERE r.is_offer = 1 AND EXISTS ("
                + _OFFER_SENT_EVENT
                + " ORDER BY l.external_id"
            )
        ],
        "reassessment_candidates": [
            dict(row) for row in conn.execute(
                "SELECT source, external_id, title, vertical, review_state FROM listing"
                " WHERE extra_fit = 1 AND review_state = 'skipped' ORDER BY source, external_id"
            )
        ],
        "links": [
            dict(row) for row in conn.execute(
                "SELECT la.source AS a_source, la.external_id AS a_external,"
                " lb.source AS b_source, lb.external_id AS b_external, d.kind, d.confidence"
                " FROM duplicate_link d"
                " JOIN listing la ON la.id = d.listing_a_id"
                " JOIN listing lb ON lb.id = d.listing_b_id"
                " ORDER BY d.id"
            )
        ],
    }


def show_listing(
    conn: sqlite3.Connection,
    source: str | None = None,
    external_id: str | None = None,
    url: str | None = None,
) -> dict | None:
    """Full listing view: row + opportunity + sightings + assessments + proposals
    + responses + related events (sorted by occurred_at)."""
    if source and external_id:
        row = conn.execute(
            "SELECT * FROM listing WHERE source = ? AND external_id = ?", (source, external_id)
        ).fetchone()
    elif url:
        row = conn.execute("SELECT * FROM listing WHERE url = ?", (url,)).fetchone()
    else:
        raise ValueError("provide source and external_id, or url")
    if row is None:
        return None
    lid = row["id"]
    opportunity = conn.execute(
        "SELECT * FROM opportunity WHERE id = ?", (row["opportunity_id"],)
    ).fetchone()
    return {
        **dict(row),
        "opportunity": dict(opportunity) if opportunity is not None else None,
        "sightings": [dict(r) for r in conn.execute(
            "SELECT * FROM sighting WHERE listing_id = ? ORDER BY id", (lid,))],
        "assessments": [dict(r) for r in conn.execute(
            "SELECT * FROM assessment WHERE listing_id = ? ORDER BY id", (lid,))],
        "proposals": [dict(r) for r in conn.execute(
            "SELECT * FROM proposal WHERE listing_id = ? ORDER BY version", (lid,))],
        "responses": [dict(r) for r in conn.execute(
            "SELECT * FROM response WHERE listing_id = ? ORDER BY id", (lid,))],
        "events": [dict(r) for r in conn.execute(
            "SELECT * FROM event WHERE (entity_type = 'listing' AND entity_id = ?)"
            " OR (entity_type = 'listing_assessment' AND entity_id IN"
            " (SELECT id FROM assessment WHERE listing_id = ?))"
            " OR (entity_type = 'proposal' AND entity_id IN"
            " (SELECT id FROM proposal WHERE listing_id = ?))"
            " OR (entity_type = 'response' AND entity_id IN"
            " (SELECT id FROM response WHERE listing_id = ?))"
            " ORDER BY occurred_at, id", (lid, lid, lid, lid))],
    }


def source_health(conn: sqlite3.Connection) -> list[dict]:
    """Per-source ingestion state, 'never' when a source has not run yet."""
    rows = []
    for row in conn.execute("SELECT * FROM source_state ORDER BY source"):
        health = dict(row)
        health["status"] = health.get("last_status") or "never"
        rows.append(health)
    return rows


def detail_queue(conn: sqlite3.Connection, status: str = "pending") -> list[dict]:
    """Detail-fetch jobs with their listing side; 'all' skips the status filter.

    The LEFT JOIN is on purpose: a payload without a usable listing_id keeps
    its job row with empty listing fields instead of dropping the job.
    """
    sql = (
        "SELECT j.id AS job_id, j.status AS job_status, j.attempts, j.payload, j.created_at,"
        " l.id AS listing_id, l.source, l.external_id, l.url, l.title, l.vertical, l.review_state"
        " FROM job j LEFT JOIN listing l ON l.id = json_extract(j.payload, '$.listing_id')"
        " WHERE j.kind = 'detail'"
    )
    params: tuple = ()
    if status != "all":
        sql += " AND j.status = ?"
        params = (status,)
    rows = []
    for row in conn.execute(sql + " ORDER BY j.id", params):
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        rows.append({
            "job_id": row["job_id"],
            "job_status": row["job_status"],
            "attempts": row["attempts"],
            "payload": payload,
            "reason": payload.get("reason"),
            "created_at": row["created_at"],
            "listing_id": row["listing_id"],
            "source": row["source"],
            "external_id": row["external_id"],
            "url": row["url"],
            "title": row["title"],
            "vertical": row["vertical"],
            "review_state": row["review_state"],
        })
    return rows


def triage_queue(conn: sqlite3.Connection, limit: int = 200) -> list[dict]:
    """Listings awaiting a human triage call: the policy assessment at the
    listing's current policy version says ambiguous or extra_fit, the listing
    is still unreviewed, no agent assessment exists yet and nothing was sent."""
    rows = conn.execute(
        "SELECT l.id AS listing_id, l.source, l.external_id, l.url, l.title, l.text,"
        " l.budget_text, l.state, l.review_state, l.vertical, l.extra_fit, l.fit,"
        " l.sendability, l.priority, a.decision, a.reason_codes, l.published_at, l.created_at"
        " FROM listing l"
        " JOIN assessment a ON a.listing_id = l.id AND a.source = 'policy'"
        "  AND a.policy_version = l.policy_version"
        " WHERE a.decision IN ('ambiguous', 'extra_fit')"
        " AND l.review_state IN ('new', 'needs_detail')"
        " AND NOT EXISTS (SELECT 1 FROM assessment ag WHERE ag.listing_id = l.id"
        "  AND ag.source = 'agent' AND ag.policy_version = l.policy_version)"
        " AND NOT EXISTS (SELECT 1 FROM response r WHERE r.listing_id = l.id)"
        " ORDER BY COALESCE(l.priority, 0) DESC, l.id LIMIT ?",
        (limit,),
    ).fetchall()
    return [{**dict(row), "reason_codes": _reason_codes(row["reason_codes"])} for row in rows]


def draft_queue(conn: sqlite3.Connection, limit: int = 200) -> list[dict]:
    """Listings ready for a proposal draft: the latest assessment at the listing's
    policy version (agent beats policy) says allow, or extra_fit already triaged;
    no proposal and no response exist yet."""
    rows = conn.execute(
        "SELECT l.id AS listing_id, l.source, l.external_id, l.url, l.title, l.text,"
        " l.budget_text, l.state, l.review_state, a.vertical AS vertical, a.fit AS fit,"
        " a.sendability AS sendability, a.priority AS priority, l.policy_version,"
        " a.decision, a.reason_codes"
        " FROM listing l"
        " JOIN assessment a ON a.id = ("
        "  SELECT a2.id FROM assessment a2 WHERE a2.listing_id = l.id"
        "  AND a2.policy_version = l.policy_version"
        "  ORDER BY CASE a2.source WHEN 'agent' THEN 0 ELSE 1 END, a2.id DESC LIMIT 1)"
        " WHERE ((a.decision = 'allow' AND l.review_state IN ('new', 'triaged'))"
        "  OR (a.decision = 'extra_fit' AND l.review_state = 'triaged'))"
        " AND NOT EXISTS (SELECT 1 FROM proposal p WHERE p.listing_id = l.id)"
        " AND NOT EXISTS (SELECT 1 FROM response r WHERE r.listing_id = l.id)"
        " ORDER BY COALESCE(l.priority, 0) DESC, l.id LIMIT ?",
        (limit,),
    ).fetchall()
    return [{**dict(row), "reason_codes": _reason_codes(row["reason_codes"])} for row in rows]
