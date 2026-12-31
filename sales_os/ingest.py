"""Unified ingestion for Sales OS MVP-1 (MA-087, part B): connectors + cursors.

File sources (the kwork archive, the fl.ru bot feed, the extra feeds) are
rescanned whole on every run. Live sources (fl.ru RSS, one source per Telegram
channel) fetch through injectable fetchers and advance a per-source cursor
with a six-hour overlap, so a missed cycle re-fetches the same window instead
of silently skipping orders; when the feed shows no card old enough to overlap
the cursor, the run is flagged partial as a possible gap. Every source is one
transaction: cards, the source_state upsert and the ingestion_run row commit
together, so a crash never leaves a cursor pointing past unsaved data.
Row-level guards catch Exception on purpose (BLE001): one broken card is an
error counter, never a sunk source.
"""

import json
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hunter.models import Order
from sales_os import importer, service
from sales_os.db import utc_now
from sales_os.normalize import canonical_url, parse_listing_url
from sales_os.policy import Policy

DEFAULT_OVERLAP_SECONDS = 21600  # 6h: a missed cycle is re-read, not skipped
DETAIL_MIN_TEXT = 80
DEFAULT_SOURCES = ("kwork_archive", "flru_feed", "extra_feeds", "flru_rss", "tgchannel")

_DATE_ONLY = re.compile(r"\d{4}-\d{2}-\d{2}")
_CURRENCY_SYMBOLS = {"USD": "$", "EUR": "€"}
_RUN_INSERT = (
    "INSERT INTO ingestion_run "
    "(source, started_at, finished_at, status, fetched, imported, skipped, errors, note) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


@dataclass
class Card:
    """One listing as a connector saw it; raw stays a dict/list for the sighting JSON."""

    source: str
    external_id: str
    seen_via: str
    seen_ref: str
    url: str | None = None
    title: str | None = None
    text: str | None = None
    budget_text: str | None = None
    category: str | None = None
    published_at: str | None = None
    deadline_at: str | None = None
    note: str | None = None
    legacy_status: str | None = None
    state: str | None = None
    review_state: str | None = None
    raw: dict | list | None = None
    cursor_time: str | None = None


def needs_detail(card: Card) -> bool:
    """True when the card's text is too short to classify or respond to."""
    return len((card.text or "").strip()) < DETAIL_MIN_TEXT


# --- time helpers --------------------------------------------------------------


def _parse_iso(value: str | None) -> datetime | None:
    """UTC datetime from an ISO stamp; naive input counts as UTC, junk as None."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _stamp(value) -> str:
    """Coerce a date/datetime value to "YYYY-MM-DDTHH:MM:SSZ"; garbage passes through."""
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    text = str(value or "").strip()
    if not text:
        return utc_now()
    if _DATE_ONLY.fullmatch(text):
        return f"{text}T00:00:00Z"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return text
    dt = dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso(value) -> str | None:
    """_stamp for values that may be absent: None/empty stays None instead of now()."""
    return _stamp(value) if value else None


def _iso_max(*values: str | None) -> str | None:
    """Newest of the stamps; empty and unparseable entries are ignored."""
    parsed = [(dt, value) for value in values if value and (dt := _parse_iso(value))]
    return max(parsed)[1] if parsed else None


def overlap_keep(published_at: str | None, cursor_at: str | None,
                 overlap_seconds: int) -> bool:
    """True when a card published at published_at must be kept given the previous
    cursor: no cursor yet, no publish time, an unparsable stamp, or anything
    newer than cursor - overlap. A wrong drop loses data, so every doubt keeps."""
    if not published_at or not cursor_at:
        return True
    published, cursor = _parse_iso(published_at), _parse_iso(cursor_at)
    if published is None or cursor is None:
        return True
    return published >= cursor - timedelta(seconds=overlap_seconds)


def _has_gap(published: list[str | None], cursor_at: str | None) -> bool:
    """True when even the oldest collected card is newer than the previous cursor:
    the feed shows nothing old enough to overlap, so orders may have been missed."""
    cursor = _parse_iso(cursor_at)
    stamps = [dt for dt in (_parse_iso(p) for p in published if p) if dt]
    return cursor is not None and bool(stamps) and min(stamps) > cursor


def _budget_text(budget: int | None, currency: str | None, symbols: bool = False) -> str | None:
    """Order budget -> listing budget_text; RUB always renders as ₽."""
    if budget is None:
        return None
    currency = (currency or "RUB").upper()
    if currency == "RUB":
        return f"{budget} ₽"
    if symbols:
        return f"{budget} {_CURRENCY_SYMBOLS.get(currency, currency)}"
    return f"{budget} {currency}"


# --- connectors (files and stdlib only, sources are read read-only) ------------


def _cards_kwork_archive(path: str | Path) -> list[Card]:
    """kwork-scout archive: hash-keyed decisions with the legacy status mapping."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    orders = data.get("orders", {}) if isinstance(data, dict) else {}
    cards: list[Card] = []
    for hash_key, entry in orders.items():
        url = str(entry.get("url") or "") or None
        norm = parse_listing_url(url) if url else None
        source, external_id = norm if norm else ("kwork", str(hash_key)[:12])
        status = str(entry.get("status") or "").strip().lower()
        state = review_state = None
        if status in ("skipped", "rejected"):
            review_state = "skipped"
        elif status == "closed":
            state, review_state = "closed", "skipped"
        elif status == "shortlisted":
            review_state = "triaged"
        cards.append(Card(
            source=source, external_id=external_id,
            seen_via="kwork-archive", seen_ref=str(hash_key) or str(url or ""),
            url=url, title=entry.get("title") or None,
            text=entry.get("description") or None,
            budget_text=entry.get("budget") or None,
            note=entry.get("reason") or None, legacy_status=status or None,
            state=state, review_state=review_state,
            published_at=_stamp(entry.get("first_seen")),
            cursor_time=_stamp(entry.get("last_checked") or entry.get("first_seen")),
            raw=entry))
    return cards


def _cards_flru_feed(path: str | Path) -> list[Card]:
    """@flru_projects_bot feed: full FL.ru project cards keyed by project id."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    items = data.get("items", {}) if isinstance(data, dict) else {}
    cards: list[Card] = []
    for key, item in items.items():
        url = str(item.get("url") or "") or None
        norm = parse_listing_url(url) if url else None
        cards.append(Card(
            source="flru",
            external_id=norm[1] if norm else str(item.get("project_id") or key),
            seen_via="flru-feed", seen_ref=str(key),
            url=url, title=item.get("title") or None,
            text=item.get("description") or None,
            budget_text=item.get("budget") or None,
            category=item.get("category") or None,
            published_at=_stamp(item.get("message_date")) if item.get("message_date") else None,
            cursor_time=_stamp(item.get("message_date") or item.get("last_seen")
                               or item.get("first_seen")),
            raw=item))
    return cards


def _cards_extra_feeds(path: str | Path) -> list[Card]:
    """Radar feeds (flaks / freelance.tg / geekjob): raw cards keyed by "<source>:<id>"."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    items = data.get("items", {}) if isinstance(data, dict) else {}
    cards: list[Card] = []
    for key, item in items.items():
        source = str(item.get("source") or "").strip()
        if not source and ":" in str(key):
            source = str(key).split(":", 1)[0]
        cards.append(Card(
            source=source or "extra",
            external_id=str(item.get("source_id") or item.get("id") or key),
            seen_via="extra-feed", seen_ref=str(key),
            url=str(item.get("url") or "") or None, title=item.get("title") or None,
            text=item.get("note") or None, budget_text=item.get("budget") or None,
            cursor_time=_stamp(item.get("last_seen") or item.get("first_seen")),
            raw=item))
    return cards


def _cards_flru_rss(orders: list[Order]) -> list[Card]:
    """FL.ru RSS orders; the publish time doubles as the cursor time."""
    cards: list[Card] = []
    for order in orders:
        norm = parse_listing_url(order.url)
        published = _iso(order.published)
        cards.append(Card(
            source="flru", external_id=str(norm[1] if norm else order.ext_id),
            seen_via="flru-rss", seen_ref=order.ext_id or order.url,
            url=order.url, title=order.title, text=order.text,
            budget_text=_budget_text(order.budget, order.currency),
            category=order.category, published_at=published, cursor_time=published,
            raw={"ext_id": order.ext_id, "budget": order.budget,
                 "currency": order.currency, "published": published}))
    return cards


def _cards_tgchannel(channel: str, orders: list[Order]) -> list[Card]:
    """One Telegram channel: ext_id stays "<channel>/<post>" as the legacy seen table kept it."""
    cards: list[Card] = []
    for order in orders:
        published = _iso(order.published)
        cards.append(Card(
            source="tgchannel", external_id=order.ext_id,
            seen_via=f"tgchannel:{channel}", seen_ref=order.ext_id,
            url=order.url, title=order.title, text=order.text,
            budget_text=_budget_text(order.budget, order.currency, symbols=True),
            published_at=published, cursor_time=published,
            raw={"ext_id": order.ext_id, "budget": order.budget,
                 "currency": order.currency}))
    return cards


# --- store side ----------------------------------------------------------------


def store_card(conn: sqlite3.Connection, card: Card) -> bool:
    """One card into the store: exact and url-key dedupe, sighting, discovered
    event, detail job for thin texts. Returns True when a new listing was
    created; never commits."""
    if not card.source or not card.external_id:
        raise ValueError("card.source and card.external_id must be non-empty")
    source, external_id = card.source, card.external_id
    if service.get_listing(conn, source, external_id) is None and card.url:
        url_key = canonical_url(card.url)
        if url_key:
            match_id = service.find_listing_by_url_key(conn, url_key)
            if match_id is not None:
                # same listing already stored under another identity: refresh that row
                row = conn.execute(
                    "SELECT source, external_id FROM listing WHERE id = ?", (match_id,)
                ).fetchone()
                source, external_id = row["source"], row["external_id"]
    # state/review_state only apply to a fresh insert; service ignores them on refresh
    listing_id, created = service.get_or_create_listing(
        conn, source=source, external_id=external_id, url=card.url, title=card.title,
        text=card.text, budget_text=card.budget_text, category=card.category,
        published_at=card.published_at, deadline_at=card.deadline_at, note=card.note,
        legacy_status=card.legacy_status, state=card.state, review_state=card.review_state)
    service.add_sighting(
        conn, listing_id, card.seen_via, card.seen_ref or f"{card.source}:{card.external_id}",
        first_seen=card.published_at, last_seen=card.cursor_time or card.published_at,
        raw=card.raw)
    if created:
        service.record_event(
            conn, "listing", listing_id, "discovered", utc_now(), actor="ingest",
            data={"source": card.source, "external_id": card.external_id,
                  "seen_via": card.seen_via},
            dedupe_key=f"ingest:discovered:{card.source}:{card.external_id}")
    if needs_detail(card):
        text = (card.text or "").strip()
        service.request_detail(
            conn, listing_id, "missing text" if not text else "short text",
            {"source": card.source, "external_id": card.external_id, "url": card.url})
    return created


def backfill_url_keys(conn: sqlite3.Connection) -> int:
    """Fill listing.url_key for rows imported before the column existed; commits."""
    rows = conn.execute(
        "SELECT id, url FROM listing WHERE url_key IS NULL AND url IS NOT NULL").fetchall()
    updated = 0
    for row in rows:
        url_key = canonical_url(row["url"])
        if url_key:
            conn.execute("UPDATE listing SET url_key = ? WHERE id = ?", (url_key, row["id"]))
            updated += 1
    conn.commit()
    return updated


# --- one source = one transaction ----------------------------------------------


def _expand_sources(sources, channels) -> list[str]:
    """Resolve the requested sources; bare "tgchannel" fans out to one per channel."""
    names = list(sources) if sources is not None else list(DEFAULT_SOURCES)
    expanded: list[str] = []
    for name in names:
        if name == "tgchannel":
            expanded.extend(f"tgchannel:{channel}" for channel in (channels or []))
        else:
            expanded.append(str(name))
    expanded = list(dict.fromkeys(expanded))  # a source must not run twice in one pass
    unknown = [name for name in expanded
               if name not in DEFAULT_SOURCES and not name.startswith("tgchannel:")]
    if unknown:
        raise ValueError(f"unknown source(s): {', '.join(unknown)}")
    return expanded


def _require_path(name: str, paths: dict) -> str | Path:
    """Configured path for a file source; a missing config is a source error, not a crash."""
    path = (paths or {}).get(name)
    if path is None:
        raise FileNotFoundError(f"{name}: no path configured")
    return path


def _collect_cards(name: str, *, paths: dict, fetchers: dict, category) -> list[Card]:
    """Cards of one source; live fetchers are injectable, the defaults import lazily."""
    if name == "kwork_archive":
        return _cards_kwork_archive(_require_path(name, paths))
    if name == "flru_feed":
        return _cards_flru_feed(_require_path(name, paths))
    if name == "extra_feeds":
        return _cards_extra_feeds(_require_path(name, paths))
    if name == "flru_rss":
        fetcher = (fetchers or {}).get("flru_rss")
        if fetcher is not None:
            return _cards_flru_rss(fetcher(category))
        from hunter.sources import flru  # lazy: requests stays out of offline runs
        return _cards_flru_rss(flru.fetch({"category": category}))
    if name.startswith("tgchannel:"):
        channel = name.split(":", 1)[1]
        fetcher = (fetchers or {}).get("tgchannel")
        if fetcher is not None:
            return _cards_tgchannel(channel, fetcher(channel))
        from hunter.sources import tgchannel
        return _cards_tgchannel(channel, tgchannel.fetch_channel(channel))
    raise ValueError(f"unknown source: {name}")


def _state_int(state, key: str) -> int:
    """Previous counter value from the source_state row (0 on a first run)."""
    return int(state[key] or 0) if state is not None else 0


def _write_state_ok(conn: sqlite3.Connection, name: str, state, *, now: str, status: str,
                    note: str, counts: dict, cursor_at: str | None,
                    overlap_seconds: int) -> None:
    """Success upsert: totals accumulate, failures reset; last_error is never cleared."""
    conn.execute(
        "INSERT INTO source_state (source, cursor, cursor_at, overlap_seconds, last_run_at,"
        " last_ok_at, last_note, last_status, consecutive_failures, last_fetched, last_new,"
        " total_runs, total_errors, total_fetched, total_new, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (source) DO UPDATE SET"
        " cursor = excluded.cursor, cursor_at = excluded.cursor_at,"
        " overlap_seconds = excluded.overlap_seconds, last_run_at = excluded.last_run_at,"
        " last_ok_at = excluded.last_ok_at, last_note = excluded.last_note,"
        " last_status = excluded.last_status, consecutive_failures = 0,"
        " last_fetched = excluded.last_fetched, last_new = excluded.last_new,"
        " total_runs = excluded.total_runs, total_errors = excluded.total_errors,"
        " total_fetched = excluded.total_fetched, total_new = excluded.total_new,"
        " updated_at = excluded.updated_at",
        (name, cursor_at, cursor_at, overlap_seconds, now, now, note or None, status,
         counts["fetched"], counts["imported"],
         _state_int(state, "total_runs") + 1,
         _state_int(state, "total_errors") + counts["errors"],
         _state_int(state, "total_fetched") + counts["fetched"],
         _state_int(state, "total_new") + counts["imported"], now))


def _record_source_error(conn: sqlite3.Connection, name: str, state, *, started: str,
                         error: str, counts: dict, overlap_seconds: int) -> None:
    """Failure record in a fresh transaction: cursor, fetch counters and last_ok_at
    stay where they were, so the next run re-fetches the same window."""
    now = utc_now()
    conn.execute(
        "INSERT INTO source_state (source, overlap_seconds, last_run_at, last_error_at,"
        " last_error, last_note, last_status, consecutive_failures, total_runs, total_errors,"
        " updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, 'error', ?, ?, ?, ?)"
        " ON CONFLICT (source) DO UPDATE SET"
        " last_run_at = excluded.last_run_at, last_error_at = excluded.last_error_at,"
        " last_error = excluded.last_error, last_note = excluded.last_note,"
        " last_status = excluded.last_status, consecutive_failures = excluded.consecutive_failures,"
        " total_runs = excluded.total_runs, total_errors = excluded.total_errors,"
        " updated_at = excluded.updated_at",
        (name, overlap_seconds, now, now, error, error,
         _state_int(state, "consecutive_failures") + 1,
         _state_int(state, "total_runs") + 1,
         _state_int(state, "total_errors") + 1, now))
    conn.execute(_RUN_INSERT, (name, started, now, "error", counts["fetched"],
                               counts["imported"], counts["skipped"], counts["errors"],
                               error))
    conn.commit()


def _run_source(conn: sqlite3.Connection, name: str, *, paths: dict, fetchers: dict,
                category, overlap_seconds: int) -> dict:
    """One source = one transaction: cards, source_state and ingestion_run commit
    together, so the cursor never advances past data that was not saved."""
    counts = {"fetched": 0, "imported": 0, "skipped": 0, "errors": 0}
    started = utc_now()
    state = conn.execute("SELECT * FROM source_state WHERE source = ?", (name,)).fetchone()
    prev_cursor_at = state["cursor_at"] if state is not None else None
    try:
        cards = _collect_cards(name, paths=paths, fetchers=fetchers, category=category)
        gap = False
        if name == "flru_rss" or name.startswith("tgchannel:"):
            # gap detect runs on the collected cards: one dropped by the overlap
            # filter still proves the feed reaches back past the previous cursor
            gap = _has_gap([c.published_at for c in cards], prev_cursor_at)
            cards = [c for c in cards
                     if overlap_keep(c.published_at, prev_cursor_at, overlap_seconds)]
        counts["fetched"] = len(cards)
        for card in cards:
            try:
                counts["imported"] += store_card(conn, card)
            except Exception:  # noqa: BLE001
                counts["errors"] += 1
        counts["skipped"] = counts["fetched"] - counts["imported"] - counts["errors"]
        notes = []
        if gap:
            notes.append("no overlap with previous cursor: possible gap")
        if counts["errors"]:
            notes.append(f"{counts['errors']} row errors, cursor held")
        note = "; ".join(notes)
        status = "partial" if notes else "ok"
        # the cursor advances only on a clean run; held rows come back next time
        cursor_at = prev_cursor_at if counts["errors"] else _iso_max(
            prev_cursor_at, *(c.cursor_time or c.published_at for c in cards))
        now = utc_now()
        _write_state_ok(conn, name, state, now=now, status=status, note=note,
                        counts=counts, cursor_at=cursor_at,
                        overlap_seconds=overlap_seconds)
        conn.execute(_RUN_INSERT, (name, started, now, status, counts["fetched"],
                                   counts["imported"], counts["skipped"],
                                   counts["errors"], note or None))
        conn.commit()
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        error = f"{type(e).__name__}: {e}"
        _record_source_error(conn, name, state, started=started, error=error,
                             counts=counts, overlap_seconds=overlap_seconds)
        return {**counts, "status": "error", "note": error}
    except BaseException:
        conn.rollback()  # Ctrl-C & co: nothing is written, the cursor stays put
        raise
    stats = {**counts, "status": status}
    if note:
        stats["note"] = note
    return stats


def run_ingest(conn: sqlite3.Connection, policy: Policy, *,
               sources: list[str] | None = None,
               paths: dict[str, str | Path] | None = None,
               channels: list[str] | None = None,
               fetchers: dict | None = None,
               overlap_seconds: int = DEFAULT_OVERLAP_SECONDS,
               category: int | list[int] | None = None) -> dict:
    """Ingest the requested sources, then apply the policy and link duplicates.

    A failing source is recorded in source_state and never stops the others;
    only an invalid request or a broken database propagates. File sources need
    their path in `paths`; live sources fetch through `fetchers` when given and
    fall back to the legacy hunter fetchers (network) otherwise. `category` is
    passed through to the flru_rss fetcher.
    """
    names = _expand_sources(sources, channels)
    backfill_url_keys(conn)
    paths = paths or {}
    fetchers = fetchers or {}
    result: dict = {"sources": {}}
    for name in names:
        result["sources"][name] = _run_source(
            conn, name, paths=paths, fetchers=fetchers, category=category,
            overlap_seconds=overlap_seconds)
    result["policy"] = importer.apply_policy_and_duplicates(conn, policy)
    conn.commit()
    return result


@contextmanager
def acquire_lock(db_path: str, stale_seconds: int = 1800):
    """One ingest at a time: an exclusive lock file next to the DB, PID inside.

    A lock older than stale_seconds is a crash leftover and gets recycled; a
    fresh one belongs to a running ingest and is respected.
    """
    lock_path = Path(f"{db_path}.lock")

    def _open() -> int | None:
        try:
            return os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return None

    lock_path.parent.mkdir(parents=True, exist_ok=True)  # db.connect would create it anyway
    fd = _open()
    if fd is None and lock_path.exists():
        try:
            stale = time.time() - lock_path.stat().st_mtime > stale_seconds
        except OSError:
            stale = False  # vanished or unreadable: assume someone owns it
        if stale:
            lock_path.unlink(missing_ok=True)
            fd = _open()
    if fd is None:
        raise RuntimeError("another ingest is running")
    try:
        os.write(fd, f"{os.getpid()}\n".encode())
        yield lock_path
    finally:
        os.close(fd)
        lock_path.unlink(missing_ok=True)
