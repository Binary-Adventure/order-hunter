"""Read-only queries: pipeline report and single-listing view for CLI/diagnostics."""

import sqlite3


def _group(conn: sqlite3.Connection, sql: str) -> dict:
    return {row[0]: row[1] for row in conn.execute(sql)}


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
