"""Offline tests for the unified-ingestion slice: normalize, url_key, detail queue."""

import json

import pytest

from sales_os import db, queries, service
from sales_os.normalize import canonical_url, norm_title, parse_listing_url, title_key


def _db(tmp_path):
    conn = db.connect(str(tmp_path / "sales.db"))
    db.apply_migrations(conn)
    return conn


def test_parse_listing_url_known_platforms():
    assert parse_listing_url("https://kwork.ru/projects/3281186/view") == (
        "kwork", "3281186")
    assert parse_listing_url(
        "https://www.fl.ru/projects/5533780/nastroyka.html") == ("flru", "5533780")
    assert parse_listing_url("https://hh.ru/vacancy/139630638?from=tb") == (
        "hh", "139630638")
    assert parse_listing_url(
        "https://freelance.tg/project/1010363660/") == ("freelance_tg", "1010363660")
    assert parse_listing_url("упоминание kwork.ru/projects/7 в тексте") == ("kwork", "7")
    assert parse_listing_url(None) is None
    assert parse_listing_url("https://flaks.pro/zakazy/telegram-boty") is None


def test_canonical_url_known_platforms():
    assert canonical_url(
        "https://www.fl.ru/projects/5533780/nastroyka.html"
    ) == "https://www.fl.ru/projects/5533780/"
    assert canonical_url(
        "https://kwork.ru/projects/3281186/view?utm_source=rss"
    ) == "https://kwork.ru/projects/3281186"
    assert canonical_url("https://hh.ru/vacancy/139630638#frag") == (
        "https://hh.ru/vacancy/139630638")
    assert canonical_url(
        "https://freelance.tg/project/1010363660/"
    ) == "https://freelance.tg/project/1010363660"


def test_canonical_url_generic_cleanup():
    url = "https://flaks.pro/zakazy/telegram-boty"
    assert canonical_url(url) == url  # unknown hosts keep path and clean query
    assert canonical_url("https://WWW.Example.COM/Path/?b=2&a=1#top") == (
        "https://example.com/Path?a=1&b=2")
    assert canonical_url(
        "https://e.com/?utm_source=x&utm_medium=y&fbclid=1&ref=4&keep=yes"
    ) == "https://e.com/?keep=yes"
    assert canonical_url("https://e.com/p?gclid=1&yclid=2") == "https://e.com/p"
    assert canonical_url("https://example.com/") == "https://example.com"
    assert canonical_url("") is None
    assert canonical_url(None) is None
    assert canonical_url("не URL") is None


def test_norm_title_and_title_key():
    assert norm_title("  Бот--для  магазина! ") == "бот для магазина"
    assert norm_title(None) == ""
    assert title_key(None) is None
    assert title_key("коротко") is None
    assert title_key("Нужен парсер на Python") == "нужен парсер на python"


def test_get_or_create_listing_url_key_written_and_backfilled(tmp_path):
    conn = _db(tmp_path)
    _lid, created = service.get_or_create_listing(
        conn, source="kwork", external_id="101",
        url="https://kwork.ru/projects/101/?utm_source=feed",
    )
    assert created
    row = service.get_listing(conn, "kwork", "101")
    assert row["url_key"] == "https://kwork.ru/projects/101"
    # a refresh without a url keeps the stored key
    service.get_or_create_listing(conn, source="kwork", external_id="101")
    row = service.get_listing(conn, "kwork", "101")
    assert row["url_key"] == "https://kwork.ru/projects/101"
    # a listing created without a url gets its key backfilled later
    service.get_or_create_listing(conn, source="flru", external_id="9")
    assert service.get_listing(conn, "flru", "9")["url_key"] is None
    service.get_or_create_listing(
        conn, source="flru", external_id="9", url="https://www.fl.ru/projects/9/")
    row = service.get_listing(conn, "flru", "9")
    assert row["url_key"] == "https://www.fl.ru/projects/9/"
    # an explicit url_key wins over the one computed from the url
    service.get_or_create_listing(
        conn, source="extra", external_id="5", url="https://kwork.ru/projects/5/",
        url_key="custom-key")
    assert service.get_listing(conn, "extra", "5")["url_key"] == "custom-key"


def test_find_listing_by_url_key(tmp_path):
    conn = _db(tmp_path)
    a, _ = service.get_or_create_listing(
        conn, source="kwork", external_id="1", url="https://kwork.ru/projects/1")
    b, _ = service.get_or_create_listing(
        conn, source="flru", external_id="1", url="https://www.fl.ru/projects/1/")
    assert service.find_listing_by_url_key(conn, "https://kwork.ru/projects/1") == a
    assert service.find_listing_by_url_key(
        conn, "https://www.fl.ru/projects/1/") == b
    assert service.find_listing_by_url_key(conn, "https://nope.example/7") is None
    assert service.find_listing_by_url_key(conn, None) is None
    assert service.find_listing_by_url_key(conn, "") is None
    # duplicate keys resolve to the first listing by id
    x, _ = service.get_or_create_listing(
        conn, source="a", external_id="1", url="https://dup.example/x")
    service.get_or_create_listing(
        conn, source="b", external_id="1", url="https://dup.example/x")
    assert service.find_listing_by_url_key(conn, "https://dup.example/x") == x


def test_request_detail_single_active_job_per_listing(tmp_path):
    conn = _db(tmp_path)
    lid, _ = service.get_or_create_listing(conn, source="kwork", external_id="1")
    jid = service.request_detail(conn, lid, "new sighting", extra={"via": "kwork"})
    assert isinstance(jid, int)
    assert service.request_detail(conn, lid, "again") is None  # pending already
    job = conn.execute("SELECT * FROM job WHERE id = ?", (jid,)).fetchone()
    assert (job["kind"], job["status"], job["attempts"]) == ("detail", "pending", 0)
    assert json.loads(job["payload"]) == {
        "listing_id": lid, "reason": "new sighting", "via": "kwork"}
    assert service.get_listing(conn, "kwork", "1")["review_state"] == "needs_detail"
    # failed jobs are re-queueable; pending/running/done are not
    conn.execute("UPDATE job SET status = 'failed' WHERE id = ?", (jid,))
    assert service.request_detail(conn, lid, "retry") is not None
    conn.execute("UPDATE job SET status = 'done'")
    assert service.request_detail(conn, lid, "after done") is None
    # only the 'new' review state is upgraded to needs_detail
    other, _ = service.get_or_create_listing(conn, source="flru", external_id="2")
    conn.execute("UPDATE listing SET review_state = 'skipped' WHERE id = ?", (other,))
    service.request_detail(conn, other, "manual")
    assert service.get_listing(conn, "flru", "2")["review_state"] == "skipped"
    with pytest.raises(ValueError):
        service.request_detail(conn, lid, "")


def test_source_health_orders_and_defaults(tmp_path):
    conn = _db(tmp_path)
    assert queries.source_health(conn) == []
    now = db.utc_now()
    conn.execute(
        "INSERT INTO source_state (source, last_status, last_fetched, updated_at)"
        " VALUES ('kwork', 'ok', 12, ?)", (now,))
    conn.execute(
        "INSERT INTO source_state (source, updated_at) VALUES ('flru', ?)", (now,))
    rows = queries.source_health(conn)
    assert [r["source"] for r in rows] == ["flru", "kwork"]
    assert rows[0]["status"] == "never"  # empty last_status means never run
    assert rows[0]["overlap_seconds"] == 21600
    assert rows[1]["status"] == "ok"
    assert rows[1]["last_fetched"] == 12
    assert rows[1]["total_runs"] == 0


def test_detail_queue_fields_filters_and_broken_payload(tmp_path):
    conn = _db(tmp_path)
    lid, _ = service.get_or_create_listing(
        conn, source="kwork", external_id="1", title="T",
        url="https://kwork.ru/projects/1", vertical="python_automation")
    jid = service.request_detail(conn, lid, "shadow")
    rows = queries.detail_queue(conn)
    assert len(rows) == 1
    row = rows[0]
    assert row["job_id"] == jid
    assert (row["job_status"], row["attempts"]) == ("pending", 0)
    assert row["payload"] == {"listing_id": lid, "reason": "shadow"}
    assert row["reason"] == "shadow"
    assert (row["listing_id"], row["source"]) == (lid, "kwork")
    assert row["external_id"] == "1"
    assert row["url"] == "https://kwork.ru/projects/1"
    assert row["title"] == "T"
    assert row["vertical"] == "python_automation"
    assert row["review_state"] == "needs_detail"
    # the default filter is pending; other kinds never leak into the queue
    conn.execute("UPDATE job SET status = 'running' WHERE id = ?", (jid,))
    conn.execute(
        "INSERT INTO job (kind, payload, status, attempts, created_at, updated_at)"
        " VALUES ('fetch', '{}', 'pending', 0, ?, ?)", (db.utc_now(), db.utc_now()))
    assert queries.detail_queue(conn) == []
    assert [r["job_id"] for r in queries.detail_queue(conn, status="running")] == [jid]
    all_rows = queries.detail_queue(conn, status="all")
    assert len(all_rows) == 1  # the fetch job is out of scope
    # a payload without a usable listing_id keeps its job row, listing side empty
    conn.execute("UPDATE job SET status = 'pending' WHERE id = ?", (jid,))
    legacy_id = conn.execute(
        "INSERT INTO job (kind, payload, status, attempts, created_at, updated_at)"
        " VALUES ('detail', ?, 'pending', 0, ?, ?)",
        (json.dumps({"reason": "legacy"}), db.utc_now(), db.utc_now())
    ).lastrowid
    rows = queries.detail_queue(conn)
    assert [r["job_id"] for r in rows] == [jid, legacy_id]  # ORDER BY j.id
    legacy = rows[1]
    assert (legacy["listing_id"], legacy["source"]) == (None, None)
    assert legacy["external_id"] is None
    assert legacy["payload"] == {"reason": "legacy"}
    assert legacy["reason"] == "legacy"
