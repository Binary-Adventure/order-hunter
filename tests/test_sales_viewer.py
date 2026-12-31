"""Offline tests for the Sales OS MVP-1 HTML board viewer (MA-087, part D).

The board must be a single self-contained Russian page rendered straight
from the shadow store: every stored value HTML-escaped, no external
resources, empty sections instead of missing ones. The fixture database is
built through service calls plus one direct source_state row, all inside
tmp_path.
"""

import re

from sales_os import db, service, viewer

EVIL_TITLE = '"><script>alert(1)</script>'
DETAIL_REASON = "текст короче 80 символов"


def _db(tmp_path):
    conn = db.connect(str(tmp_path / "sales.db"))
    db.apply_migrations(conn)
    return conn


def _board(tmp_path):
    """Migrated DB with two listings, sightings, a response, source health and a detail job."""
    conn = _db(tmp_path)
    thin, _ = service.get_or_create_listing(
        conn, source="kwork", external_id="3281186", title=EVIL_TITLE,
        url="https://kwork.ru/projects/3281186/view")
    fat, _ = service.get_or_create_listing(
        conn, source="flru", external_id="5533780", title="Парсер сайтов на Python",
        url="https://www.fl.ru/projects/5533780/", vertical="python_automation")
    service.add_sighting(conn, thin, "kwork-archive", "h3281186")
    service.add_sighting(conn, fat, "flru-feed", "5533780")
    service.add_response(conn, fat, channel="flru", status="sent")
    service.record_event(conn, "listing", thin, "discovered", db.utc_now())
    service.request_detail(conn, listing_id=thin, reason=DETAIL_REASON)
    conn.execute(
        "INSERT INTO source_state (source, cursor_at, last_status, last_run_at,"
        " consecutive_failures, total_runs, updated_at)"
        " VALUES ('kwork_archive', '2026-12-30T10:00:00Z', 'ok', '2026-12-30T10:00:00Z', 0, 1, ?)",
        (db.utc_now(),))
    conn.commit()
    return conn


def test_render_is_a_self_contained_russian_board(tmp_path):
    html = viewer.render(_board(tmp_path))
    assert "<html" in html
    assert 'lang="ru"' in html
    for section in ("Здоровье источников", "Очередь деталей", "Листинги"):
        assert section in html
    # listing rows carry identity and stored fields
    for value in ("kwork", "3281186", "flru", "5533780", "Парсер сайтов на Python"):
        assert value in html
    # source health and the detail job reason are visible
    assert "kwork_archive" in html
    assert "ok" in html
    assert DETAIL_REASON in html
    # stored text is escaped: the raw payload never reaches the page
    assert "<script>alert(1)</script>" not in html
    assert "alert(1)" in html  # the title itself is still readable
    # a self-contained board loads nothing external
    assert 'src="http' not in html.lower()
    assert "@import" not in html.lower()
    for tag in re.findall(r"<link[^>]*>", html, re.IGNORECASE):
        assert "http" not in tag.lower()


def test_render_on_an_empty_database_shows_empty_sections(tmp_path):
    html = viewer.render(_db(tmp_path))
    assert "<html" in html
    for section in ("Здоровье источников", "Очередь деталей", "Листинги"):
        assert section in html


def test_write_counts_listings_and_creates_utf8_file(tmp_path):
    conn = _board(tmp_path)
    out = tmp_path / "nested" / "dir" / "board.html"
    count = viewer.write(conn, str(out))
    assert count == 2  # the two listings from the board fixture
    assert out.exists()  # missing parent folders are created
    text = out.read_text(encoding="utf-8")
    assert "<html" in text
    assert "Парсер сайтов на Python" in text
