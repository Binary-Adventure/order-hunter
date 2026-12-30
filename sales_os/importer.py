"""Shadow importer for Sales OS MVP-0: legacy order-hunter state into SQLite.

Reads the legacy sources read-only (hunter.db, kwork-archive.json, the
_tools/orders feeds, funnel.md, orders.json), replays them through
sales_os.service, then applies the current policy and links cross-post
duplicates. Re-runs are idempotent: listings, responses, sightings, events,
assessments and duplicate links are keyed by unique constraints, so only
ingestion_run rows accumulate. Row-level guards catch Exception on purpose
(BLE001): one broken record is counted as an error and never sinks the source.
"""

import json
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from sales_os.db import utc_now
from sales_os.policy import Policy, classify, is_extra_fit
from sales_os.service import (
    add_response,
    add_sighting,
    get_or_create_listing,
    get_or_create_opportunity,
    record_event,
)

_URL_SOURCES = (
    ("kwork", re.compile(r"kwork\.ru/projects/(\d+)")),
    ("flru", re.compile(r"fl\.ru/projects/(\d+)")),
    ("hh", re.compile(r"hh\.ru/vacancy/(\d+)")),
    ("freelance_tg", re.compile(r"freelance\.tg/project/(\d+)")),
)
_PLATFORM_CHANNELS = (
    ("kwork", "kwork"),
    ("fl.ru", "flru"),
    ("flru", "flru"),
    ("hh.ru", "hh"),
    ("hh", "hh"),
    ("freelancer.com", "freelance_tg"),
    ("freelance.tg", "freelance_tg"),
)
_DATE_ONLY = re.compile(r"\d{4}-\d{2}-\d{2}")
_HEADING = re.compile(r"^##\s")
_SEPARATOR_CELL = re.compile(r":?-+:?")
_SENT_NOTE = re.compile(r"(offer|response)\s+sent|отправлен(?!\s+не)", re.IGNORECASE)
_NOT_SENT_NOTE = re.compile(r"not sent|не отправлен", re.IGNORECASE)
_CLOSED_NOTE = re.compile(r"closed.*?(\d{1,2})\.(\d{2})", re.IGNORECASE | re.DOTALL)
_HUNTER_NOTE = "legacy hunter.db seen; sent flag is telegram notification, not a response"
_INCIDENT_SENT_AT = "2026-12-30T03:50:00Z"
_RESPONSE_STATUS = {"sent": "sent", "replied": "replied", "spec": "qualified", "won": "won"}
_PROGRESS_EVENT = {"replied": "replied", "spec": "qualified", "won": "won"}


def _norm_url(url: str | None) -> tuple[str, str] | None:
    """Map a listing URL to (source, external_id); None when unrecognized."""
    text = str(url or "")
    for source, pattern in _URL_SOURCES:
        m = pattern.search(text)
        if m:
            return source, m.group(1)
    return None


def _stamp(value) -> str:
    """Coerce a date/datetime string to "YYYY-MM-DDTHH:MM:SSZ"; garbage passes through."""
    text = str(value or "").strip()
    if not text:
        return utc_now()
    if _DATE_ONLY.fullmatch(text):
        return f"{text}T00:00:00Z"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return text
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm_title(title: str | None) -> str:
    text = re.sub(r"[^\wа-яё]+", " ", (title or "").lower())
    return " ".join(text.split())


def _title_key(title: str | None) -> str | None:
    """Normalized title for cross-post grouping; empty/short titles never group."""
    key = _norm_title(title)
    return key if len(key) >= 10 else None


def _classify_text(policy: Policy, title, text="", note="") -> str | None:
    return classify(policy, " ".join(part for part in (title, text, note) if part))


def _platform_channel(platform: str | None) -> str:
    """Funnel platform cell -> response channel hint."""
    name = (platform or "").strip().lower()
    for marker, channel in _PLATFORM_CHANNELS:
        if marker in name:
            return channel
    return name or "unknown"


def _parse_time(date_str: str, note: str) -> str:
    """Send time from the note ("offer sent 21:33"); midnight of the row date otherwise."""
    base = _stamp(date_str)
    text = note or ""
    m = re.search(r"sent|отправ", text, re.IGNORECASE)
    tail = text[m.end():] if m else text
    t = re.search(r"(\d{1,2}):(\d{2})", tail) or re.search(r"(\d{1,2}):(\d{2})", text)
    if t:
        hour, minute = int(t.group(1)), int(t.group(2))
        if hour <= 23 and minute <= 59:
            return f"{base[:10]}T{hour:02d}:{minute:02d}:00Z"
    return base


def _closed_at(date: str, note: str, sent_at: str, fallback: str) -> str:
    """Closed date from the note ("closed 30.12"), else the row date stamp."""
    if not re.match(r"\d{4}-", date or ""):
        return fallback
    m = _CLOSED_NOTE.search(note or "")
    if m:
        day, month = int(m.group(1)), int(m.group(2))
        if 1 <= month <= 12 and 1 <= day <= 31:
            candidate = f"{date[:4]}-{month:02d}-{day:02d}T00:00:00Z"
            if candidate >= sent_at:
                return candidate
    return fallback


def _set_review(conn: sqlite3.Connection, listing_id: int, review_state: str) -> None:
    conn.execute(
        "UPDATE listing SET review_state = ?, updated_at = ? WHERE id = ?",
        (review_state, utc_now(), listing_id))


def _set_state(conn: sqlite3.Connection, listing_id: int, state: str) -> None:
    conn.execute(
        "UPDATE listing SET state = ?, updated_at = ? WHERE id = ?",
        (state, utc_now(), listing_id))


def _has_response(conn: sqlite3.Connection, listing_id: int) -> bool:
    return conn.execute(
        "SELECT 1 FROM response WHERE listing_id = ?", (listing_id,)).fetchone() is not None


def _review_state(conn: sqlite3.Connection, listing_id: int) -> str | None:
    row = conn.execute("SELECT review_state FROM listing WHERE id = ?", (listing_id,)).fetchone()
    return row["review_state"] if row else None


# --- sources, in import order -------------------------------------------------


def _import_hunter_db(conn: sqlite3.Connection, path, counts: dict) -> None:
    """Legacy hunter.db `seen` table, opened read-only. `sent` there is a Telegram
    notification, never a response, so no response rows are created."""
    uri = f"file:{Path(path).resolve().as_posix()}?mode=ro"
    src = sqlite3.connect(uri, uri=True)
    try:
        rows = src.execute("SELECT source, ext_id, first_seen, sent FROM seen").fetchall()
    finally:
        src.close()
    counts["fetched"] = len(rows)
    for source, ext_id, first_seen, sent in rows:
        try:
            created_at = _stamp(first_seen)
            if source == "flru":
                # fl.ru rows store the project URL as ext_id
                norm = _norm_url(str(ext_id))
                listing_source, external_id = norm if norm else ("flru", str(ext_id))
                listing_id, _ = get_or_create_listing(
                    conn, source=listing_source, external_id=external_id, url=str(ext_id),
                    title=None, note=_HUNTER_NOTE,
                    legacy_status="seen_sent" if sent else "seen", created_at=created_at)
            elif source == "tgchannel":
                listing_id, _ = get_or_create_listing(
                    conn, source="tgchannel", external_id=str(ext_id),
                    url=f"https://t.me/{ext_id}", state="unknown", review_state="new",
                    created_at=created_at)
            else:
                listing_id, _ = get_or_create_listing(
                    conn, source=str(source or "hunter"), external_id=str(ext_id),
                    created_at=created_at)
            add_sighting(conn, listing_id, "hunter-db",
                         f"seen:{source}:{ext_id}", first_seen=created_at)
            counts["imported"] += 1
        except Exception:  # noqa: BLE001
            counts["errors"] += 1


def _import_kwork_archive(conn: sqlite3.Connection, path, counts: dict) -> None:
    """kwork-scout archive: skipped/rejected/closed/shortlisted decisions."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    orders = data.get("orders", {}) if isinstance(data, dict) else {}
    counts["fetched"] = len(orders)
    for hash_key, entry in orders.items():
        try:
            url = str(entry.get("url") or "")
            norm = _norm_url(url)
            source, external_id = norm if norm else ("kwork", str(hash_key)[:12])
            status = str(entry.get("status") or "").strip().lower()
            reason = entry.get("reason") or None
            occurred = _stamp(entry.get("last_checked") or entry.get("first_seen"))
            review_state = state = event_type = None
            if status in ("skipped", "rejected"):
                review_state, event_type = "skipped", "skipped"
            elif status == "closed":
                state, review_state, event_type = "closed", "skipped", "closed"
            elif status == "shortlisted":
                review_state, event_type = "triaged", "assessed"
            listing_id, _ = get_or_create_listing(
                conn, source=source, external_id=external_id, url=url or None,
                title=entry.get("title") or None, budget_text=entry.get("budget") or None,
                note=reason, state=state, review_state=review_state,
                legacy_status=status or None, created_at=_stamp(entry.get("first_seen")))
            if event_type:
                record_event(conn, "listing", listing_id, event_type, occurred,
                             dedupe_key=f"import:kwork-archive:{external_id}:{event_type}")
            if status in ("skipped", "rejected", "closed"):
                conn.execute(
                    "INSERT OR IGNORE INTO assessment "
                    "(listing_id, policy_version, vertical, decision, fit, allowed_to_respond, "
                    "acceptance_template_required, review_required, reason_codes, notes, source, created_at) "
                    "VALUES (?, 'legacy:kwork-archive', NULL, 'skip', NULL, NULL, NULL, NULL, NULL, ?, 'legacy_archive', ?)",
                    (listing_id, reason, utc_now()))
            add_sighting(conn, listing_id, "kwork-archive", str(hash_key) or url,
                         first_seen=_stamp(entry.get("first_seen")),
                         last_seen=_stamp(entry.get("last_checked")),
                         raw=entry)
            counts["imported"] += 1
        except Exception:  # noqa: BLE001
            counts["errors"] += 1


def _import_extra_feed(conn: sqlite3.Connection, path, counts: dict) -> None:
    """Radar feeds (flaks / freelance.tg / geekjob): unassessed raw cards."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    items = data.get("items", {}) if isinstance(data, dict) else {}
    counts["fetched"] = len(items)
    for key, item in items.items():
        try:
            source = str(item.get("source") or "").strip()
            if not source and ":" in str(key):
                source = str(key).split(":", 1)[0]
            listing_id, _ = get_or_create_listing(
                conn, source=source or "extra",
                external_id=str(item.get("source_id") or item.get("id") or key),
                url=item.get("url") or None, title=item.get("title") or None,
                text=item.get("note") or None, budget_text=item.get("budget") or None,
                state="unknown", review_state="new", created_at=_stamp(item.get("first_seen")))
            add_sighting(conn, listing_id, "extra-feed", str(key),
                         first_seen=_stamp(item.get("first_seen")),
                         last_seen=_stamp(item.get("last_seen")),
                         raw=item)
            counts["imported"] += 1
        except Exception:  # noqa: BLE001
            counts["errors"] += 1


def _import_flru_feed(conn: sqlite3.Connection, path, counts: dict) -> None:
    """@flru_projects_bot feed: full FL.ru project cards."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    items = data.get("items", {}) if isinstance(data, dict) else {}
    counts["fetched"] = len(items)
    for project_id, item in items.items():
        try:
            listing_id, _ = get_or_create_listing(
                conn, source="flru", external_id=str(item.get("project_id") or project_id),
                url=item.get("url") or None, title=item.get("title") or None,
                text=item.get("description") or None,
                budget_text=item.get("budget") or None,
                category=item.get("category") or None,
                published_at=_stamp(item.get("message_date")) if item.get("message_date") else None,
                created_at=_stamp(item.get("first_seen")))
            add_sighting(conn, listing_id, "flru-feed", str(project_id),
                         first_seen=_stamp(item.get("first_seen")),
                         last_seen=_stamp(item.get("last_seen")),
                         raw=item)
            counts["imported"] += 1
        except Exception:  # noqa: BLE001
            counts["errors"] += 1


def _import_extra_orders(conn: sqlite3.Connection, path, counts: dict) -> None:
    """extra-orders.json is empty today; items, if any, become plain listings."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    orders = data.get("orders", []) if isinstance(data, dict) else []
    counts["fetched"] = len(orders)
    for order in orders:
        try:
            url = str(order.get("url") or "").strip()
            norm = _norm_url(url)
            if norm:
                source, external_id = norm
            else:
                source = str(order.get("source") or "extra").strip() or "extra"
                external_id = str(order.get("id") or order.get("source_id") or url or "unknown")
            listing_id, _ = get_or_create_listing(
                conn, source=source, external_id=external_id, url=url or None,
                title=order.get("title") or None, budget_text=order.get("budget") or None,
                created_at=_stamp(order.get("first_seen")))
            add_sighting(conn, listing_id, "extra-orders", str(order.get("id") or external_id),
                         first_seen=_stamp(order.get("first_seen")),
                         last_seen=_stamp(order.get("last_seen")))
            counts["imported"] += 1
        except Exception:  # noqa: BLE001
            counts["errors"] += 1


def _funnel_rows(text: str) -> list[list[str]]:
    """Rows of the `## Orders` markdown table, header and separator removed."""
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip() == "## Orders"), None)
    if start is None:
        return []
    rows: list[list[str]] = []
    for line in lines[start + 1:]:
        if _HEADING.match(line):
            break
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if cells and cells[0].lower() == "date":
            continue  # table header
        if cells and all(_SEPARATOR_CELL.fullmatch(c) for c in cells if c):
            continue  # |---|---| separator
        rows.append(cells)
    return rows


def _apply_funnel_progress(conn: sqlite3.Connection, listing_id: int, status: str,
                           channel: str, sent_at: str, stamp_date: str) -> None:
    """sent/replied/spec/won: add or update the response, mark triaged, log events."""
    response_status = _RESPONSE_STATUS[status]
    if _has_response(conn, listing_id):
        conn.execute(
            "UPDATE response SET status = ?, updated_at = ?, sent_at = COALESCE(sent_at, ?) "
            "WHERE listing_id = ?",
            (response_status, utc_now(), sent_at, listing_id))
    else:
        add_response(conn, listing_id, channel=channel, status=response_status,
                     is_offer=1, sent_at=sent_at)
    _set_review(conn, listing_id, "triaged")
    _set_state(conn, listing_id, "open")
    record_event(conn, "listing", listing_id, "sent", sent_at,
                 dedupe_key=f"import:funnel:{listing_id}:sent")
    event = _PROGRESS_EVENT.get(status)
    if event:
        record_event(conn, "listing", listing_id, event, stamp_date,
                     dedupe_key=f"import:funnel:{listing_id}:{event}")


def _apply_funnel_lost(conn: sqlite3.Connection, listing_id: int, date: str,
                       stamp_date: str, note: str) -> None:
    """lost: a sent-then-lost order keeps its sent event forever; expired ones just close."""
    text = note or ""
    if not _SENT_NOTE.search(text) or _NOT_SENT_NOTE.search(text):
        review = "triaged" if (_has_response(conn, listing_id)
                                or _review_state(conn, listing_id) == "triaged") else "skipped"
        _set_review(conn, listing_id, review)
        _set_state(conn, listing_id, "closed")
        record_event(conn, "listing", listing_id, "closed", stamp_date,
                     dedupe_key=f"import:funnel:{listing_id}:closed")
        return
    sent_at = _parse_time(date, text)
    if _has_response(conn, listing_id):
        conn.execute(
            "UPDATE response SET status = 'lost', updated_at = ?, sent_at = COALESCE(sent_at, ?) "
            "WHERE listing_id = ?",
            (utc_now(), sent_at, listing_id))
    else:
        add_response(conn, listing_id, status="lost", is_offer=1, sent_at=sent_at)
    _set_review(conn, listing_id, "triaged")
    _set_state(conn, listing_id, "closed")
    record_event(conn, "listing", listing_id, "sent", sent_at,
                 dedupe_key=f"import:funnel:{listing_id}:sent")
    record_event(conn, "listing", listing_id, "lost",
                 _closed_at(date, text, sent_at, stamp_date),
                 dedupe_key=f"import:funnel:{listing_id}:lost")


def _import_funnel_row(conn: sqlite3.Connection, cells: list[str], counts: dict) -> None:
    """One funnel table row: date, platform, order, title, price, status, follow-up, note."""
    if len(cells) < 8:
        counts["skipped"] += 1
        return
    date, platform, order, title, price, status = cells[:6]
    note = "|".join(cells[7:])
    status = status.strip().lower()
    if not status:
        counts["skipped"] += 1
        return
    channel = _platform_channel(platform)
    m = re.search(r"https?://\S+", order)
    url = m.group(0).rstrip(")|").rstrip() if m else ""
    norm = _norm_url(url) if url else None
    if norm:
        source, external_id = norm
    else:
        external_id = order.split(" / ", 1)[0].strip() or order.strip()
        if not external_id:
            counts["skipped"] += 1
            return
        source = channel
    stamp_date = _stamp(date)
    listing_id, _ = get_or_create_listing(
        conn, source=source, external_id=external_id, url=url or None,
        title=title or None, budget_text=price or None, note=note or None,
        legacy_status=status, created_at=stamp_date)
    add_sighting(conn, listing_id, "funnel", f"funnel:{date}:{url or external_id}",
                 first_seen=stamp_date)
    if status == "new":
        pass  # sighting is the record; review_state stays at the default 'new'
    elif status == "draft_ready":
        _set_review(conn, listing_id, "triaged")
        conn.execute(
            "INSERT OR IGNORE INTO proposal (listing_id, version, notes, created_at) "
            "VALUES (?, 1, ?, ?)",
            (listing_id, note or None, stamp_date))
        record_event(conn, "listing", listing_id, "drafted", stamp_date,
                     dedupe_key=f"import:funnel:{listing_id}:drafted")
    elif status == "skipped":
        # never downgrade an order that already has a response
        if not _has_response(conn, listing_id):
            _set_review(conn, listing_id, "skipped")
        record_event(conn, "listing", listing_id, "skipped", stamp_date,
                     dedupe_key=f"import:funnel:{listing_id}:skipped")
    elif status in ("sent", "replied", "spec", "won"):
        _apply_funnel_progress(conn, listing_id, status, channel,
                               _parse_time(date, note), stamp_date)
    elif status == "lost":
        _apply_funnel_lost(conn, listing_id, date, stamp_date, note)
    counts["imported"] += 1


def _import_connect_incident(conn: sqlite3.Connection, text: str) -> None:
    """The 30.12 Connect incident: one accidental non-offer response on a skipped
    Kwork listing (found near the "Отклик засчитан" line). Never re-created."""
    if "Connect" not in text or "Отклик засчитан" not in text:
        return
    pos = text.find("Отклик засчитан")
    window = text[max(0, pos - 600): pos + 600]
    m = re.search(r"Kwork\s+(\d{6,8})", window)
    if not m:
        return
    listing_id, _ = get_or_create_listing(conn, source="kwork", external_id=m.group(1))
    if _has_response(conn, listing_id):
        return  # golden check: a re-run must not add a second response
    response_id = add_response(
        conn, listing_id, channel="connect", status="sent", is_offer=0,
        sent_at=_INCIDENT_SENT_AT,
        note="accidental Connect response on skipped listing; incident, not an offer")
    record_event(
        conn, "response", response_id, "sent", _INCIDENT_SENT_AT,
        data={"incident": True, "is_offer": False, "channel": "connect"},
        dedupe_key=f"import:funnel:connect:{m.group(1)}:sent")


def _import_funnel(conn: sqlite3.Connection, path, counts: dict) -> None:
    """funnel.md `## Orders` table plus the Connect incident note."""
    text = Path(path).read_text(encoding="utf-8")
    rows = _funnel_rows(text)
    counts["fetched"] = len(rows)
    for cells in rows:
        try:
            _import_funnel_row(conn, cells, counts)
        except Exception:  # noqa: BLE001
            counts["errors"] += 1
    _import_connect_incident(conn, text)


def _import_orders_json(conn: sqlite3.Connection, path, counts: dict) -> None:
    """orders.json (the built store): listings and sightings; status handling only
    for listings that no earlier source covered, so funnel decisions win."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    orders = data.get("orders", []) if isinstance(data, dict) else []
    counts["fetched"] = len(orders)
    for order in orders:
        try:
            url = str(order.get("url") or "").strip()
            norm = _norm_url(url)
            if norm:
                source, external_id = norm
            else:
                source = str(order.get("source") or "extra").strip() or "extra"
                external_id = str(order.get("id") or url or "unknown")
            status = str(order.get("status") or "").strip().lower()
            occurred = _stamp(order.get("last_checked") or order.get("first_seen"))
            listing_id, created = get_or_create_listing(
                conn, source=source, external_id=external_id, url=url or None,
                title=order.get("title") or None, budget_text=order.get("budget") or None,
                note=order.get("note") or None, legacy_status=status or None,
                created_at=_stamp(order.get("first_seen")))
            add_sighting(conn, listing_id, "orders-json", str(order.get("id") or external_id),
                         first_seen=_stamp(order.get("first_seen")),
                         last_seen=_stamp(order.get("last_checked")),
                         raw=order)
            if created and status in ("skipped", "rejected"):
                _set_review(conn, listing_id, "skipped")
                record_event(conn, "listing", listing_id, "skipped", occurred,
                             dedupe_key=f"import:orders-json:{external_id}:skipped")
            elif created and status in ("lost", "closed"):
                _set_review(conn, listing_id, "skipped")
                _set_state(conn, listing_id, "closed")
                record_event(conn, "listing", listing_id, "closed", occurred,
                             dedupe_key=f"import:orders-json:{external_id}:closed")
            if status == "sent" and not _has_response(conn, listing_id):
                sent_at = _stamp(order.get("first_seen"))
                add_response(conn, listing_id,
                             channel=_platform_channel(str(order.get("platform") or source)),
                             status="sent", is_offer=1, sent_at=sent_at)
                record_event(conn, "listing", listing_id, "sent", sent_at,
                             dedupe_key=f"import:orders-json:{external_id}:sent")
            counts["imported"] += 1
        except Exception:  # noqa: BLE001
            counts["errors"] += 1


_SOURCES = (
    ("hunter_db", _import_hunter_db),
    ("kwork_archive", _import_kwork_archive),
    ("extra_feed", _import_extra_feed),
    ("flru_feed", _import_flru_feed),
    ("extra_orders", _import_extra_orders),
    ("funnel", _import_funnel),
    ("orders_json", _import_orders_json),
)


def apply_policy_and_duplicates(conn: sqlite3.Connection, policy: Policy) -> dict:
    """Final stage: classify every listing, store policy assessments, link cross-posts."""
    stats = {"classified": 0, "extra_fit": 0, "reassessed": 0,
             "cross_post_groups": 0, "duplicate_links": 0}
    rows = conn.execute(
        "SELECT id, title, text, note, review_state FROM listing").fetchall()
    for row in rows:
        key = _classify_text(policy, row["title"], row["text"], row["note"])
        if not key:
            continue
        stats["classified"] += 1
        extra = is_extra_fit(policy, key)
        if extra:
            stats["extra_fit"] += 1
        conn.execute(
            "UPDATE listing SET vertical = ?, extra_fit = ?, policy_version = ?, updated_at = ? "
            "WHERE id = ?",
            (key, 1 if extra else 0, policy.version, utc_now(), row["id"]))
        conn.execute(
            "INSERT OR IGNORE INTO assessment "
            "(listing_id, policy_version, vertical, decision, fit, allowed_to_respond, "
            "acceptance_template_required, review_required, reason_codes, notes, source, created_at) "
            "VALUES (?, ?, ?, ?, NULL, 1, ?, ?, ?, NULL, 'policy', ?)",
            (row["id"], policy.version, key, "extra_fit" if extra else "allow",
             1 if extra else 0, 1 if extra else 0,
             json.dumps([f"policy:{policy.version}"]), utc_now()))
        record_event(conn, "listing", row["id"], "assessed", utc_now(),
                     policy_version=policy.version,
                     dedupe_key=f"policy:{policy.version}:assessed:{row['id']}")
        if extra and row["review_state"] == "skipped":
            # a skipped order the new policy wants: flagged for manual review, never auto-unskipped
            stats["reassessed"] += 1
            record_event(conn, "listing", row["id"], "reassessed", utc_now(),
                         data={"vertical": key, "previous": "skipped"},
                         policy_version=policy.version,
                         dedupe_key=f"policy:{policy.version}:reassessed:{row['id']}")
    groups: dict[str, list[tuple[int, str, str]]] = {}
    for row in conn.execute("SELECT id, source, title FROM listing ORDER BY id").fetchall():
        key = _title_key(row["title"])
        if key:
            groups.setdefault(key, []).append((row["id"], row["source"], row["title"]))
    for members in groups.values():
        if len(members) < 2 or len({member[1] for member in members}) < 2:
            continue  # repeats inside one source are not cross-posts
        stats["cross_post_groups"] += 1
        opportunity_id = get_or_create_opportunity(conn, members[0][2], utc_now(), policy.version)
        for listing_id, _, _ in members:
            conn.execute(
                "UPDATE listing SET opportunity_id = ?, updated_at = ? WHERE id = ?",
                (opportunity_id, utc_now(), listing_id))
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                if members[i][1] == members[j][1]:
                    continue
                a, b = sorted((members[i][0], members[j][0]))
                cur = conn.execute(
                    "INSERT OR IGNORE INTO duplicate_link "
                    "(listing_a_id, listing_b_id, kind, confidence, reason, created_at) "
                    "VALUES (?, ?, 'cross_post', 'probable', 'same normalized title', ?)",
                    (a, b, utc_now()))
                stats["duplicate_links"] += cur.rowcount == 1
    return stats


def _run_source(conn: sqlite3.Connection, name: str, handler, path) -> dict:
    """One source = one transaction + one ingestion_run row; failures stay isolated."""
    counts = {"fetched": 0, "imported": 0, "skipped": 0, "errors": 0}
    started = utc_now()
    try:
        handler(conn, path, counts)
        conn.commit()
        status, note = "ok", ""
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        status, note = "error", f"{type(e).__name__}: {e}"
    conn.execute(
        "INSERT INTO ingestion_run "
        "(source, started_at, finished_at, status, fetched, imported, skipped, errors, note) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (name, started, utc_now(), status, counts["fetched"], counts["imported"],
         counts["skipped"], counts["errors"], note))
    conn.commit()
    stats = dict(counts)
    stats["status"] = status
    if note:
        stats["note"] = note
    return stats


def import_all(conn: sqlite3.Connection, policy: Policy, *, hunter_db=None,
               kwork_archive=None, extra_feed=None, flru_feed=None,
               extra_orders=None, orders_json=None, funnel=None) -> dict:
    """Import the given legacy sources (None skips the source), then apply the policy.

    Each source is a single transaction with its own ingestion_run row; a failing
    source rolls back only its own writes and never stops the others. Returns
    per-source counters plus the policy version.
    """
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('policy_version', ?)",
                 (policy.version,))
    paths = {
        "hunter_db": hunter_db,
        "kwork_archive": kwork_archive,
        "extra_feed": extra_feed,
        "flru_feed": flru_feed,
        "extra_orders": extra_orders,
        "funnel": funnel,
        "orders_json": orders_json,
    }
    result: dict = {"sources": {}, "policy_version": policy.version}
    for name, handler in _SOURCES:
        path = paths[name]
        if path is None:
            continue
        result["sources"][name] = _run_source(conn, name, handler, path)
    result["policy"] = apply_policy_and_duplicates(conn, policy)
    conn.commit()
    return result
