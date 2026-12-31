"""Follow-up scheduling and reply bookkeeping for Sales OS MVP-3 (MA-087, part B).

Nothing here commits: every function writes through the caller's connection,
and the CLI (or a test) owns the transaction. Record transitions are checked
against the response contract; an illegal move raises FollowupError before
anything is written.
"""

import sqlite3
from datetime import UTC, datetime, timedelta

from sales_os import alerts
from sales_os.db import utc_now
from sales_os.service import record_event

OUTCOMES = ("qualified", "won", "lost")


class FollowupError(ValueError):
    """A follow-up or reply action breaks the response contract."""


def _parse_ts(value) -> datetime:
    """UTC datetime from a store timestamp; naive values read as UTC."""
    if value is None:
        raise ValueError("timestamp is required")
    dt = datetime.fromisoformat(str(value))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _iso(dt: datetime) -> str:
    """Store timestamp format; naive values read as UTC."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stamp(now=None) -> str:
    """ISO store timestamp from 'now', a datetime or an already-formatted string."""
    if now is None:
        return utc_now()
    if isinstance(now, datetime):
        return _iso(now)
    return str(now)


def add_working_days(dt: datetime, days: int) -> datetime:
    """dt plus `days` weekdays (Mon-Fri); the time of day is kept.

    shortcut: public holidays are not considered, only weekends.
    """
    while days > 0:
        dt += timedelta(days=1)
        if dt.weekday() < 5:
            days -= 1
    return dt


def _due_at(kind: str, base: datetime, policy) -> str:
    """Next due timestamp: hh waits the policy's working days, the rest hours."""
    if kind == "hh":
        return _iso(add_working_days(base, policy.automation.followup_hh_working_days))
    return _iso(base + timedelta(hours=policy.automation.followup_exchange_hours))


def _insert_followup(conn: sqlite3.Connection, listing_id, response_id, due_at: str,
                     kind: str, attempt_no: int, stamp: str, actor: str) -> int:
    """Insert one open follow-up with its scheduled event; returns the new id."""
    cur = conn.execute(
        "INSERT INTO followup (listing_id, response_id, due_at, status, note, created_at,"
        " kind, attempt_no, sent_at, updated_at) VALUES (?, ?, ?, 'open', NULL, ?, ?, ?, NULL, ?)",
        (listing_id, response_id, due_at, stamp, kind, attempt_no, stamp))
    fid = cur.lastrowid
    record_event(conn, "response", response_id, "status_changed", stamp, actor=actor,
                 data={"followup_id": fid, "due_at": due_at, "kind": kind,
                       "attempt_no": attempt_no},
                 dedupe_key=f"followup:{fid}:scheduled")
    return fid


def schedule_followup(conn: sqlite3.Connection, response_id, listing_id, sent_at, *,
                      source, policy, now=None) -> dict:
    """Schedule the first follow-up for a sent response.

    An existing open follow-up for the response is returned unchanged,
    with no new events. hh sources wait the policy's working days,
    everything else the policy's hours.
    """
    sent = _parse_ts(sent_at)  # validated first: a bad timestamp never returns the open row
    open_row = conn.execute(
        "SELECT * FROM followup WHERE response_id = ? AND status = 'open'"
        " ORDER BY id LIMIT 1", (response_id,)).fetchone()
    if open_row is not None:
        return dict(open_row)
    kind = "hh" if source == "hh" else "exchange"
    due_at = _due_at(kind, sent, policy)
    fid = _insert_followup(conn, listing_id, response_id, due_at, kind, 1,
                           _stamp(now), actor="executor")
    return dict(conn.execute("SELECT * FROM followup WHERE id = ?", (fid,)).fetchone())


def cancel_followups(conn: sqlite3.Connection, response_id, reason: str = "",
                     now=None) -> int:
    """Cancel every open follow-up of a response; returns how many."""
    cur = conn.execute(
        "UPDATE followup SET status = 'cancelled', note = ?, updated_at = ?"
        " WHERE response_id = ? AND status = 'open'",
        (reason, _stamp(now), response_id))
    return cur.rowcount


def due_followups(conn: sqlite3.Connection, now=None, limit: int = 100) -> list[dict]:
    """Open follow-ups past their due time, oldest due first, with listing context."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        # tests expect ValueError for a malformed limit, not TypeError
        raise ValueError(f"limit must be a positive integer: {limit!r}")
    return [dict(row) for row in conn.execute(
        "SELECT f.id AS followup_id, f.listing_id, f.response_id, f.due_at, f.kind,"
        " f.attempt_no, l.source, l.external_id, l.url, l.title, r.channel, r.sent_at,"
        " f.status FROM followup f"
        " JOIN listing l ON l.id = f.listing_id"
        " JOIN response r ON r.id = f.response_id"
        " WHERE f.status = 'open' AND f.due_at <= ?"
        " ORDER BY f.due_at, f.id LIMIT ?",
        (_stamp(now), limit))]


def run_followup_scheduler(conn: sqlite3.Connection, policy, *, now=None,
                            limit: int = 100) -> dict:
    """Enqueue one reminder alert per due follow-up; safe to re-run."""
    due = due_followups(conn, now=now, limit=limit)
    queued = 0
    for item in due:
        text = (f"Follow-up #{item['attempt_no']} по заказу: {item['title']}"
                f" | {item['source']} {item['external_id']} | {item['url']}"
                f" | отклик отправлен {item['sent_at']} | срок {item['due_at']}")
        alert_id = alerts.enqueue_alert(
            conn, f"followup:{item['followup_id']}:{item['due_at']}", text, policy=policy)
        if alert_id is not None:
            queued += 1
    return {"due": len(due), "queued": queued, "items": due}


def mark_followup_sent(conn: sqlite3.Connection, followup_id, *, policy,
                       now=None) -> dict:
    """Close one follow-up as done and schedule the next allowed attempt.

    The chain stops at policy.automation.max_followups; a follow-up that is
    not open is refused.
    """
    row = conn.execute("SELECT * FROM followup WHERE id = ?", (followup_id,)).fetchone()
    if row is None:
        raise FollowupError(f"followup not found: {followup_id!r}")
    if row["status"] != "open":
        raise FollowupError(f"followup {followup_id} is {row['status']}, not open")
    stamp = _stamp(now)
    conn.execute(
        "UPDATE followup SET status = 'done', sent_at = ?, updated_at = ? WHERE id = ?",
        (stamp, stamp, followup_id))
    record_event(conn, "response", row["response_id"], "status_changed", stamp,
                 actor="operator",
                 data={"followup_id": followup_id, "attempt_no": row["attempt_no"],
                       "kind": row["kind"]},
                 dedupe_key=f"followup:{followup_id}:sent")
    next_id = None
    if row["attempt_no"] < policy.automation.max_followups:
        due_at = _due_at(row["kind"], _parse_ts(stamp), policy)
        next_id = _insert_followup(conn, row["listing_id"], row["response_id"], due_at,
                                   row["kind"], row["attempt_no"] + 1, stamp,
                                   actor="operator")
    return {"followup_id": followup_id, "status": "done",
            "next_followup_id": next_id, "closed": next_id is None}


def _response_listing(conn: sqlite3.Connection, listing_id):
    """The single response row of a listing with its listing context."""
    row = conn.execute(
        "SELECT r.*, l.source, l.external_id, l.url, l.title"
        " FROM response r JOIN listing l ON l.id = r.listing_id"
        " WHERE r.listing_id = ?", (listing_id,)).fetchone()
    if row is None:
        raise FollowupError(f"no response for listing {listing_id!r}")
    return row


def _alert_text(prefix: str, row, note: str) -> str:
    return (f"{prefix} по заказу: {row['title']} | {row['source']}"
            f" {row['external_id']} | {row['url']} | {note}").strip()


def record_reply(conn: sqlite3.Connection, listing_id, *, note: str = "",
                 policy=None, now=None) -> dict:
    """Mark the listing's response replied and cancel its follow-ups.

    A repeat call is idempotent: no new events, alerts or cancellations.
    Anything but a sent (or already replied) response is refused.
    """
    row = _response_listing(conn, listing_id)
    rid = row["id"]
    if row["status"] == "replied":
        return {"listing_id": listing_id, "response_id": rid, "status": "replied",
                "followups_cancelled": 0, "alert_id": None, "duplicate": True}
    if row["status"] != "sent":
        raise FollowupError(f"response {rid} is {row['status']}, not sent")
    stamp = _stamp(now)
    conn.execute("UPDATE response SET status = 'replied', updated_at = ? WHERE id = ?",
                 (stamp, rid))
    cancelled = cancel_followups(conn, rid, "reply received", now=stamp)
    record_event(conn, "response", rid, "replied", stamp, actor="operator",
                 data={"note": note}, dedupe_key=f"response:{rid}:replied")
    alert_id = alerts.enqueue_alert(conn, f"reply:{rid}",
                                    _alert_text("Ответ клиента", row, note),
                                    policy=policy)
    return {"listing_id": listing_id, "response_id": rid, "status": "replied",
            "followups_cancelled": cancelled, "alert_id": alert_id}


def record_outcome(conn: sqlite3.Connection, listing_id, outcome, *, note: str = "",
                   policy=None, now=None) -> dict:
    """Set the outcome of a responded-to listing; transitions are checked.

    sent/replied/qualified may become any outcome; a repeated final outcome
    is idempotent; won/lost never flip, and nothing unsent has outcomes.
    """
    if outcome not in OUTCOMES:
        raise FollowupError(f"outcome must be one of {OUTCOMES}: {outcome!r}")
    row = _response_listing(conn, listing_id)
    rid = row["id"]
    if row["status"] == outcome:
        return {"listing_id": listing_id, "response_id": rid, "status": outcome,
                "followups_cancelled": 0, "alert_id": None, "duplicate": True}
    if row["status"] not in ("sent", "replied", "qualified"):
        # won/lost are final, and draft/ready/sending/failed were never sent
        raise FollowupError(
            f"response {rid} is {row['status']}, cannot become {outcome}")
    stamp = _stamp(now)
    conn.execute("UPDATE response SET status = ?, updated_at = ? WHERE id = ?",
                 (outcome, stamp, rid))
    cancelled = cancel_followups(conn, rid, f"outcome:{outcome}", now=stamp)
    record_event(conn, "response", rid, outcome, stamp, actor="operator",
                 data={"note": note}, dedupe_key=f"response:{rid}:{outcome}")
    alert_id = alerts.enqueue_alert(conn, f"outcome:{rid}:{outcome}",
                                    _alert_text(f"Итог {outcome}", row, note),
                                    policy=policy)
    return {"listing_id": listing_id, "response_id": rid, "status": outcome,
            "followups_cancelled": cancelled, "alert_id": alert_id}
