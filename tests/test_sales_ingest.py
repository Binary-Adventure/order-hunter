"""Offline contract tests for Sales OS MVP-1 ingestion (MA-087, part D).

Everything runs on tmp_path databases and self-written JSON mini fixtures
shaped like the legacy sources: no real data/, _tools path or network call
is ever touched, and every live fetcher is a fake. The tests pin the agreed
MVP-1 contract for the parallel parts A/B/C (migration 002, normalize,
service lookups and request_detail, queries.source_health/detail_queue,
ingest.run_ingest/store_card and the new CLI subcommands), so they fail
loudly until that code lands.
"""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hunter.models import Order
from sales_os import cli, db, ingest, normalize, policy, queries, service

POLICY_PATH = Path(__file__).parents[1] / "policies" / "sales-2026-12-30.toml"

# Mini-copies of the legacy file sources; ids, titles and notes stay close to
# the 29-30.12 reality so the shapes match the live data. Every card carries
# one timestamp value, so the stored file cursor is deterministic whichever
# field the connector reads as the card time.
KWORK_ARCHIVE = {
    "version": 1,
    "orders": {
        "6dbee9beec27040f": {
            "url": "https://kwork.ru/projects/3281186/view",
            "status": "skipped",
            "title": "Доработка MAX-бота",
            "budget": "до 3 500 ₽ (допустимый до 10 500 ₽)",
            "reason": "мимо: бот MAX + CRM Wazzup API; риск: 62 отклика, 0% найма",
            "first_seen": "2026-12-29T16:02:44+00:00",
            "last_checked": "2026-12-29T16:02:44+00:00",
        },
        "c97ae7cbd3d45ce3": {
            "url": "https://kwork.ru/projects/3281213/view",
            "status": "skipped",
            "title": "Создать бота поддержки в Salebot",
            "budget": "до 2000 руб (доп. до 6000)",
            "reason": "мимо: Salebot (no-code, не Python), 78 предложений",
            "first_seen": "2026-12-29T21:47:11+00:00",
            "last_checked": "2026-12-29T21:47:11+00:00",
        },
        "6e12a02eb8b21533": {
            "url": "https://kwork.ru/projects/3281181/view",
            "status": "closed",
            "title": "Настроить ИИ-помощника для follow-up B2B-клиентов",
            "budget": "1 000 – 3 000 ₽",
            "reason": "дубль FL 5533780, проект закрыт",
            "first_seen": "2026-12-29T22:30:00+00:00",
            "last_checked": "2026-12-29T22:30:00+00:00",
        },
    },
    "updated_at": "2026-12-29T22:30:00+00:00",
}

FLRU_FEED = {
    "version": 1,
    "items": {
        "5533780": {
            "project_id": "5533780",
            "url": "https://www.fl.ru/projects/5533780/",
            "title": "Настроить ИИ-помощника для follow-up B2B-клиентов",
            "description": ("Нужно настроить ИИ-помощника для follow-up B2B-клиентов: промпты, "
                            "шаблоны сообщений, Excel-таблица, пилот 1-2 недели, интеграция с CRM."),
            "budget": "по договоренности (фид ~20 000 ₽)",
            "category": "Программирование / Прикладное программирование",
            "message_date": "2026-12-29T17:50:00+00:00",
            "first_seen": "2026-12-29T17:50:00+00:00",
            "last_seen": "2026-12-29T17:50:00+00:00",
        }
    },
}

# The design and captcha cards exist to prove ingest stores everything before
# any fit filter: one is unclassifiable, the other hits a policy hard stop.
EXTRA_FEED = {
    "version": 1,
    "items": {
        "freelance_tg:1010363660": {
            "id": "freelance_tg:1010363660",
            "source": "freelance_tg",
            "source_id": "1010363660",
            "url": "https://freelance.tg/project/1010363660",
            "title": "Python Tutorial Video Creator",
            "budget": "26 080 ₽ – 78 241 ₽",
            "note": ("I have built a website that teaches Python for OCR GCSE and A level: "
                     "I am looking for someone to create a series of video tutorials."),
            "first_seen": "2026-12-29T14:17:42+00:00",
            "last_seen": "2026-12-29T14:17:42+00:00",
        },
        "flaks:design1": {
            "id": "flaks:design1",
            "source": "flaks",
            "source_id": "design1",
            "url": "https://flaks.ru/order/design1",
            "title": "Дизайн интерьера квартиры",
            "budget": "15 000 ₽",
            "note": ("Нужен дизайнер для интерьера двухкомнатной квартиры: планировка, "
                     "визуализации, подбор материалов и мебели, работа удалённая."),
            "first_seen": "2026-12-29T19:05:00+00:00",
            "last_seen": "2026-12-29T19:05:00+00:00",
        },
        "flaks:captcha1": {
            "id": "flaks:captcha1",
            "source": "flaks",
            "source_id": "captcha1",
            "url": "https://flaks.ru/order/captcha1",
            "title": "Скрипт для обхода капчи",
            "budget": "5 000 ₽",
            "note": "Нужен скрипт для обхода капчи на сайте заказчика, отправка решений через API.",
            "first_seen": "2026-12-28T20:00:00+00:00",
            "last_seen": "2026-12-28T20:00:00+00:00",
        },
    },
}

FILE_SOURCE_STATS = {  # name -> (fetched, imported, skipped) for one clean pass
    "kwork_archive": (3, 3, 0),
    "flru_feed": (1, 1, 0),
    "extra_feeds": (3, 3, 0),
}
FILE_SOURCE_CURSORS = {  # max card time per file source, in store format
    "kwork_archive": "2026-12-29T22:30:00Z",
    "flru_feed": "2026-12-29T17:50:00Z",
    "extra_feeds": "2026-12-29T19:05:00Z",
}


def _db(tmp_path):
    conn = db.connect(str(tmp_path / "sales.db"))
    db.apply_migrations(conn)
    return conn


def _policy():
    return policy.load_policy(str(POLICY_PATH))


def _write_json(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(path)


def _listing(conn, source, external_id):
    return conn.execute(
        "SELECT * FROM listing WHERE source = ? AND external_id = ?", (source, external_id)
    ).fetchone()


def _flru_item(project_id, when, title="Доработка Telegram-бота"):
    """One @flru_projects_bot card; all timestamps equal so the cursor is unambiguous."""
    return {
        "project_id": project_id,
        "url": f"https://www.fl.ru/projects/{project_id}/",
        "title": title,
        "description": ("Нужно доработать Telegram-бота: очередь сообщений, лимиты рассылки, "
                        "логирование действий и вебхуки для CRM."),
        "budget": "8 000 ₽",
        "category": "Программирование / Прикладное программирование",
        "message_date": when,
        "first_seen": when,
        "last_seen": when,
    }


def _rss_order(ext_id, published, url=None, title="Парсер сайтов на Python"):
    return Order(
        source="flru", ext_id=ext_id, title=title,
        text=("Нужен парсер сайтов на Python: пагинация, авторизация, выгрузка в Google Sheets, "
              "дедлайн три дня, оплата после приёмки."),
        url=url or f"https://www.fl.ru/projects/{ext_id}/",
        budget=10000, currency="RUB", category="Программирование", published=published,
    )


def _file_sources(tmp_path):
    """Write the three file-source mini fixtures; return their paths by source name."""
    return {
        "kwork_archive": _write_json(tmp_path / "kwork-archive.json", KWORK_ARCHIVE),
        "flru_feed": _write_json(tmp_path / "flru-feed.json", FLRU_FEED),
        "extra_feeds": _write_json(tmp_path / "extra-feed.json", EXTRA_FEED),
    }


def _ingest_files(tmp_path):
    """Migrated DB plus one clean run over the three file sources; (conn, paths, result)."""
    conn = _db(tmp_path)
    paths = _file_sources(tmp_path)
    result = ingest.run_ingest(conn, _policy(), sources=list(FILE_SOURCE_STATS),
                               paths=paths, fetchers={})
    return conn, paths, result


# --- normalize ----------------------------------------------------------------


def test_parse_listing_url_known_platforms_and_garbage():
    assert normalize.parse_listing_url("https://kwork.ru/projects/3281186/view") == ("kwork", "3281186")
    assert normalize.parse_listing_url("https://www.fl.ru/projects/5533780/slug.html") == ("flru", "5533780")
    assert normalize.parse_listing_url("https://hh.ru/vacancy/139630638?utm_source=tl") == ("hh", "139630638")
    assert normalize.parse_listing_url("https://freelance.tg/project/1010363660") == ("freelance_tg", "1010363660")
    for garbage in ("", "мусор", "https://example.com/x", "https://t.me/chan1/101", None):
        assert normalize.parse_listing_url(garbage) is None


def test_canonical_url_collapses_variants():
    base = normalize.canonical_url("https://example.com/x")
    assert base is not None
    for variant in (
        "https://www.example.com/x",  # www
        "https://example.com/x/",  # trailing slash
        "https://example.com/x?utm_source=t&utm_medium=f",  # utm noise
        "https://example.com/x?fbclid=abc",  # fbclid noise
        "https://example.com/x#fragment",  # fragment
    ):
        assert normalize.canonical_url(variant) == base
    assert normalize.canonical_url("https://example.com/y") != base
    # known platforms collapse to one canonical page per project id
    assert normalize.canonical_url("https://www.fl.ru/projects/5539999/slug.html") == (
        normalize.canonical_url("https://fl.ru/projects/5539999/"))
    assert normalize.canonical_url("https://kwork.ru/projects/3281186/view") == (
        normalize.canonical_url("https://kwork.ru/projects/3281186"))
    for garbage in ("", "мусор", "not a url"):
        assert normalize.canonical_url(garbage) is None


def test_norm_title_and_title_key():
    assert normalize.norm_title("  Создать   бота поддержки в Salebot! ") == (
        "создать бота поддержки в salebot")
    assert normalize.norm_title("ПАРСЕР сайтов") == normalize.norm_title("парсер, сайтов!")
    assert normalize.title_key("Создать бота поддержки в Salebot") == (
        normalize.norm_title("Создать бота поддержки в Salebot"))
    assert normalize.title_key("коротко") is None  # short titles never group cross-posts
    assert normalize.title_key("") is None
    assert normalize.title_key(None) is None


# --- migration 002 ------------------------------------------------------------


def test_migration_002_adds_url_key_and_source_state(tmp_path):
    conn = db.connect(str(tmp_path / "s.db"))
    assert db.apply_migrations(conn) == ["001_init", "002_ingest", "003_triage", "004_assist"]
    assert "url_key" in {row["name"] for row in conn.execute("PRAGMA table_info(listing)")}
    indexed = {col["name"]
               for row in conn.execute("PRAGMA index_list(listing)")
               for col in conn.execute(f"PRAGMA index_info('{row['name']}')")}
    assert "url_key" in indexed  # lookups by url_key stay indexed
    cols = {row["name"]: row for row in conn.execute("PRAGMA table_info(source_state)")}
    assert set(cols) == {
        "source", "cursor", "cursor_at", "cursor_json", "overlap_seconds",
        "last_run_at", "last_ok_at", "last_error_at", "last_error", "last_note",
        "last_status", "consecutive_failures", "last_fetched", "last_new",
        "total_runs", "total_errors", "total_fetched", "total_new", "updated_at",
    }
    assert cols["source"]["pk"] == 1
    default = str(cols["overlap_seconds"]["dflt_value"]).strip("'()\" ")
    assert int(default) == 21600
    assert db.apply_migrations(conn) == []  # second apply is a no-op


# --- service lookups and the detail queue -------------------------------------


def test_find_listing_by_url_key_and_get_listing(tmp_path):
    conn = _db(tmp_path)
    lid, _ = service.get_or_create_listing(
        conn, source="flru", external_id="5533780",
        url="https://www.fl.ru/projects/5533780/", title="T")
    assert service.get_listing(conn, source="flru", external_id="5533780")["id"] == lid
    assert service.get_listing(conn, source="flru", external_id="nope") is None
    # url_key is the canonical URL: any variant of the same page finds the listing
    key = normalize.canonical_url("https://www.fl.ru/projects/5533780/?utm_source=bot")
    assert service.find_listing_by_url_key(conn, url_key=key) == lid
    assert service.find_listing_by_url_key(conn, url_key="https://no-such-page.example/") is None


def test_request_detail_and_detail_queue(tmp_path):
    conn = _db(tmp_path)
    lid, _ = service.get_or_create_listing(
        conn, source="kwork", external_id="42", title="Бот для заявок",
        url="https://kwork.ru/projects/42/view", policy_version="2026-12-30")
    job_id = service.request_detail(conn, listing_id=lid, reason="текст короче 80 символов")
    assert isinstance(job_id, int)
    assert service.request_detail(conn, listing_id=lid, reason="again") is None  # already queued
    assert conn.execute(
        "SELECT review_state FROM listing WHERE id = ?", (lid,)).fetchone()[0] == "needs_detail"

    rows = queries.detail_queue(conn)
    assert len(rows) == 1
    row = rows[0]
    assert row["job_id"] == job_id
    assert row["job_status"] == "pending"
    assert row["attempts"] == 0
    assert row["listing_id"] == lid
    assert (row["source"], row["external_id"]) == ("kwork", "42")
    assert row["title"] == "Бот для заявок"
    assert row["reason"] == "текст короче 80 символов"
    assert row["payload"]["listing_id"] == lid
    assert row["payload"]["reason"] == "текст короче 80 символов"
    for field in ("created_at", "url", "vertical", "review_state"):
        assert field in row

    conn.execute("UPDATE job SET status = 'done', updated_at = ? WHERE id = ?",
                 (db.utc_now(), job_id))
    conn.commit()
    assert queries.detail_queue(conn) == []  # done jobs leave the pending queue
    assert len(queries.detail_queue(conn, status="all")) == 1  # but stay visible with "all"
    # contract: any detail job in pending/running/done blocks a new one, done included
    assert service.request_detail(conn, listing_id=lid, reason="re-check") is None


# --- ingest contract surface ---------------------------------------------------


def test_ingest_contract_constants():
    assert ingest.DEFAULT_OVERLAP_SECONDS == 21600
    assert ingest.DETAIL_MIN_TEXT == 80
    assert set(ingest.DEFAULT_SOURCES) == {
        "kwork_archive", "flru_feed", "extra_feeds", "flru_rss", "tgchannel"}


def test_run_ingest_rejects_unknown_source(tmp_path):
    conn = _db(tmp_path)
    with pytest.raises(ValueError):
        ingest.run_ingest(conn, _policy(), sources=["bogus"], fetchers={})


def test_store_card_rejects_empty_identity(tmp_path):
    conn = _db(tmp_path)
    with pytest.raises(ValueError):
        ingest.store_card(conn, ingest.Card(
            source="", external_id="x", seen_via="via", seen_ref="ref", text="t"))


# --- file sources --------------------------------------------------------------


def test_file_sources_store_every_card_before_any_fit_filter(tmp_path):
    conn, _, result = _ingest_files(tmp_path)
    # every card became a listing under its URL-parsed identity
    for source, external_id in (
        ("kwork", "3281186"), ("kwork", "3281213"), ("kwork", "3281181"),
        ("flru", "5533780"), ("freelance_tg", "1010363660"),
        ("flaks", "design1"), ("flaks", "captcha1"),
    ):
        assert _listing(conn, source, external_id) is not None, (source, external_id)
    # no fit filter at store time: policy-refused cards are stored all the same
    for external_id in ("design1", "captcha1"):
        row = _listing(conn, "flaks", external_id)
        assert row["review_state"] != "skipped"
        assert row["vertical"] is None  # classification happens later and refuses both
    # legacy kwork decisions map onto review_state (skipped, skipped, closed)
    for external_id in ("3281186", "3281213", "3281181"):
        assert _listing(conn, "kwork", external_id)["review_state"] == "skipped"
    # sightings remember where each card arrived from
    seen = {row[0]: row[1] for row in conn.execute(
        "SELECT seen_via, COUNT(*) FROM sighting GROUP BY seen_via")}
    assert seen == {"kwork-archive": 3, "flru-feed": 1, "extra-feed": 3}
    # every new listing got a discovered event
    assert conn.execute("SELECT COUNT(*) FROM event WHERE type = 'discovered'").fetchone()[0] == 7
    # per-source counters, source_state and ingestion runs agree
    for name, (fetched, imported, skipped) in FILE_SOURCE_STATS.items():
        stats = result["sources"][name]
        assert stats["status"] == "ok"
        assert (stats["fetched"], stats["imported"], stats["skipped"], stats["errors"]) == (
            fetched, imported, skipped, 0)
        state = conn.execute("SELECT * FROM source_state WHERE source = ?", (name,)).fetchone()
        assert state["last_status"] == "ok"
        assert state["total_runs"] == 1
        assert state["cursor_at"] == FILE_SOURCE_CURSORS[name]  # file cursor = max card time
        run = conn.execute("SELECT * FROM ingestion_run WHERE source = ?", (name,)).fetchone()
        assert (run["status"], run["fetched"], run["imported"]) == ("ok", fetched, imported)
    assert "policy" in result  # the policy step ran after all sources


def test_ingest_missing_path_records_error_source(tmp_path):
    conn = _db(tmp_path)
    paths = _file_sources(tmp_path)
    result = ingest.run_ingest(
        conn, _policy(), sources=list(FILE_SOURCE_STATS),
        paths={"flru_feed": str(tmp_path / "no-such-file.json"),
               "extra_feeds": paths["extra_feeds"]},
        fetchers={})
    assert result["sources"]["extra_feeds"]["status"] == "ok"
    assert result["sources"]["kwork_archive"]["status"] == "error"  # no path given at all
    assert result["sources"]["flru_feed"]["status"] == "error"  # path points nowhere
    health = {row["source"]: row for row in queries.source_health(conn)}
    assert health["kwork_archive"]["status"] == "error"
    assert health["flru_feed"]["status"] == "error"
    assert health["extra_feeds"]["status"] == "ok"


# --- exact dedupe --------------------------------------------------------------


def test_store_card_dedupes_on_canonical_url_across_sources(tmp_path):
    conn = _db(tmp_path)
    text = "Достаточно длинное описание заказа, чтобы детализация страницы не требовалась." * 2
    first = ingest.store_card(conn, ingest.Card(
        source="a", external_id="1", seen_via="src-a", seen_ref="a:1",
        url="https://example.com/x?utm_source=t", title="Первый", text=text))
    second = ingest.store_card(conn, ingest.Card(
        source="b", external_id="2", seen_via="src-b", seen_ref="b:2",
        url="https://www.example.com/x/", title="Второй", text=text))
    assert first and not second  # True only for a newly created listing
    assert conn.execute("SELECT COUNT(*) FROM listing").fetchone()[0] == 1
    row = conn.execute("SELECT * FROM listing").fetchone()
    assert (row["source"], row["external_id"]) == ("a", "1")  # the first card owns the listing
    # the second source never got its own listing, only its sighting
    seen = {r["seen_via"] for r in conn.execute("SELECT seen_via FROM sighting")}
    assert seen == {"src-a", "src-b"}


def test_flru_feed_and_rss_dedupe_into_one_listing(tmp_path):
    conn = _db(tmp_path)
    feed = _write_json(tmp_path / "flru-feed.json", {"version": 1, "items": {
        "5539999": _flru_item("5539999", "2026-12-30T11:00:00+00:00",
                              title="Парсер сайтов на Python"),
    }})
    # the RSS item carries a GUID id and a slug URL: only the canonical URL
    # can tie it to the feed card, and the titles deliberately differ
    rss = _rss_order("guid-x", datetime(2026, 12, 30, 11, 0, tzinfo=UTC),
                     url="https://www.fl.ru/projects/5539999/slug.html",
                     title="Парсер маркетплейсов на Python")

    def run():
        return ingest.run_ingest(conn, _policy(), sources=["flru_feed", "flru_rss"],
                                 paths={"flru_feed": feed},
                                 fetchers={"flru_rss": lambda category=None: [rss]})

    result = run()["sources"]
    listing = _listing(conn, "flru", "5539999")
    assert listing is not None
    assert conn.execute("SELECT COUNT(*) FROM listing").fetchone()[0] == 1
    seen = {r["seen_via"] for r in conn.execute(
        "SELECT seen_via FROM sighting WHERE listing_id = ?", (listing["id"],))}
    assert seen == {"flru-feed", "flru-rss"}
    assert result["flru_feed"]["status"] == "ok"
    assert result["flru_rss"]["status"] == "ok"
    assert (result["flru_feed"]["imported"], result["flru_rss"]["fetched"],
            result["flru_rss"]["imported"], result["flru_rss"]["skipped"]) == (1, 1, 0, 1)
    run()  # a second pass over both sources adds nothing
    assert conn.execute("SELECT COUNT(*) FROM listing").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM sighting").fetchone()[0] == 2


def test_same_title_kwork_flru_cross_post(tmp_path):
    conn, _, _ = _ingest_files(tmp_path)
    fl = _listing(conn, "flru", "5533780")
    kw = _listing(conn, "kwork", "3281181")
    assert fl["opportunity_id"] == kw["opportunity_id"]
    link = conn.execute(
        "SELECT * FROM duplicate_link WHERE (listing_a_id = ? AND listing_b_id = ?)"
        " OR (listing_a_id = ? AND listing_b_id = ?)",
        (fl["id"], kw["id"], kw["id"], fl["id"])).fetchone()
    assert (link["kind"], link["confidence"]) == ("cross_post", "probable")


# --- live sources: cursors, overlap, gaps --------------------------------------


def test_live_source_cursor_overlap_and_gap(tmp_path):
    conn = _db(tmp_path)
    bucket = {"orders": [_rss_order("5539990", datetime(2026, 12, 30, 10, 0, tzinfo=UTC))]}

    def fetch(category=None):
        return list(bucket["orders"])

    def run():
        return ingest.run_ingest(conn, _policy(), sources=["flru_rss"],
                                 fetchers={"flru_rss": fetch})["sources"]["flru_rss"]

    first = run()
    assert (first["status"], first["fetched"], first["imported"], first["errors"]) == (
        "ok", 1, 1, 0)
    state = conn.execute("SELECT * FROM source_state WHERE source = 'flru_rss'").fetchone()
    assert state["cursor_at"] == "2026-12-30T10:00:00Z"
    assert _listing(conn, "flru", "5539990") is not None

    # second pass: the 6h overlap keeps the 10:00 card, drops the day-old one
    bucket["orders"] = [
        _rss_order("5539990", datetime(2026, 12, 30, 10, 0, tzinfo=UTC)),
        _rss_order("5539000", datetime(2026, 12, 29, 0, 0, tzinfo=UTC)),
        _rss_order("5539991", datetime(2026, 12, 30, 12, 0, tzinfo=UTC)),
    ]
    second = run()
    assert (second["fetched"], second["imported"], second["skipped"], second["errors"]) == (
        2, 1, 1, 0)
    assert second["status"] == "ok"  # no gap: the oldest kept card is 10:00 <= the 10:00 cursor
    state = conn.execute("SELECT * FROM source_state WHERE source = 'flru_rss'").fetchone()
    assert state["cursor_at"] == "2026-12-30T12:00:00Z"
    assert _listing(conn, "flru", "5539000") is None  # filtered out before storing
    assert _listing(conn, "flru", "5539991") is not None

    # third pass: only a 15:00 card -> 3h hole after the 12:00 cursor
    bucket["orders"] = [_rss_order("5539992", datetime(2026, 12, 30, 15, 0, tzinfo=UTC))]
    third = run()
    assert (third["status"], third["fetched"], third["imported"]) == ("partial", 1, 1)
    assert "gap" in (third.get("note") or "").lower()
    state = conn.execute("SELECT * FROM source_state WHERE source = 'flru_rss'").fetchone()
    assert state["cursor_at"] == "2026-12-30T15:00:00Z"  # errors == 0, so the cursor advances
    assert _listing(conn, "flru", "5539992") is not None
    runs = [row["status"] for row in conn.execute(
        "SELECT status FROM ingestion_run WHERE source = 'flru_rss' ORDER BY id")]
    assert runs == ["ok", "ok", "partial"]


def test_overlap_keep_window_boundaries():
    cursor = datetime(2026, 12, 30, 10, 0, tzinfo=UTC)
    assert ingest.overlap_keep(None, cursor, 21600)  # no publish time -> keep
    assert ingest.overlap_keep(datetime(2026, 12, 30, 9, 0, tzinfo=UTC), None, 21600)  # no cursor
    assert ingest.overlap_keep(datetime(2026, 12, 30, 10, 0, tzinfo=UTC), cursor, 21600)
    assert ingest.overlap_keep(datetime(2026, 12, 30, 4, 0, tzinfo=UTC), cursor, 21600)  # exactly 6h
    assert not ingest.overlap_keep(datetime(2026, 12, 30, 3, 59, 59, tzinfo=UTC), cursor, 21600)


def test_tgchannel_channels_become_per_channel_sources(tmp_path):
    conn = _db(tmp_path)
    text = "Ищем подрядчика на автоматизацию заявок с сайта, бюджет обсуждается, оплата поэтапно." * 2
    orders = {
        "chan1": [Order(source="tgchannel", ext_id="chan1/101", title="Автоматизация заявок",
                        text=text, url="https://t.me/chan1/101", budget=5000, currency="RUB",
                        published=datetime(2026, 12, 30, 9, 0, tzinfo=UTC))],
        "chan2": [Order(source="tgchannel", ext_id="chan2/201", title="Парсер маркетплейсов",
                        text=text, url="https://t.me/chan2/201", budget=5000, currency="RUB",
                        published=datetime(2026, 12, 30, 9, 30, tzinfo=UTC))],
    }

    def fetch(channel=None):
        return orders.get(channel, [])

    def run():
        return ingest.run_ingest(conn, _policy(), sources=["tgchannel"],
                                 channels=["chan1", "chan2"],
                                 fetchers={"tgchannel": fetch})["sources"]

    result = run()
    assert set(result) == {"tgchannel:chan1", "tgchannel:chan2"}
    for name in result:
        assert result[name]["status"] == "ok"
        assert result[name]["imported"] == 1
    one = _listing(conn, "tgchannel", "chan1/101")
    two = _listing(conn, "tgchannel", "chan2/201")
    assert one is not None and two is not None
    assert {r["seen_via"] for r in conn.execute(
        "SELECT seen_via FROM sighting WHERE listing_id = ?", (one["id"],))} == {"tgchannel:chan1"}
    states = {row["source"]: row for row in conn.execute("SELECT * FROM source_state")}
    assert set(states) == {"tgchannel:chan1", "tgchannel:chan2"}
    assert states["tgchannel:chan1"]["last_status"] == "ok"
    assert states["tgchannel:chan1"]["cursor_at"] == "2026-12-30T09:00:00Z"
    assert states["tgchannel:chan2"]["cursor_at"] == "2026-12-30T09:30:00Z"
    # a repeat pass sees the same posts inside the overlap window: no duplicates
    again = run()
    assert again["tgchannel:chan1"]["imported"] == 0
    assert again["tgchannel:chan1"]["skipped"] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM listing WHERE source = 'tgchannel'").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM sighting").fetchone()[0] == 2


# --- failures, per-row errors, atomicity ----------------------------------------


def test_source_failure_is_isolated_and_visible_in_health(tmp_path):
    conn = _db(tmp_path)
    paths = _file_sources(tmp_path)
    ok_orders = [_rss_order("5538888", datetime(2026, 12, 30, 10, 0, tzinfo=UTC))]

    def run(fetcher):
        return ingest.run_ingest(conn, _policy(), sources=["flru_rss", "extra_feeds"],
                                 paths={"extra_feeds": paths["extra_feeds"]},
                                 fetchers={"flru_rss": fetcher})["sources"]

    def ok_fetch(category=None):
        return list(ok_orders)

    def boom(category=None):
        raise RuntimeError("boom")

    assert run(ok_fetch)["flru_rss"]["status"] == "ok"

    failed = run(boom)
    assert failed["flru_rss"]["status"] == "error"
    assert failed["extra_feeds"]["status"] == "ok"  # the file source finished in the same run
    state = conn.execute("SELECT * FROM source_state WHERE source = 'flru_rss'").fetchone()
    assert state["last_status"] == "error"
    assert state["consecutive_failures"] == 1
    assert "boom" in (state["last_error"] or "")
    assert state["cursor_at"] == "2026-12-30T10:00:00Z"  # a failed run never moves the cursor
    run_row = conn.execute(
        "SELECT * FROM ingestion_run WHERE source = 'flru_rss' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert run_row["status"] == "error"
    assert _listing(conn, "flru", "5538888") is not None  # the earlier ok pass survived

    ok_orders.append(_rss_order("5538889", datetime(2026, 12, 30, 13, 0, tzinfo=UTC)))
    run(ok_fetch)
    state = conn.execute("SELECT * FROM source_state WHERE source = 'flru_rss'").fetchone()
    assert state["last_status"] == "ok"
    assert state["consecutive_failures"] == 0  # one success resets the streak

    for _ in range(3):
        run(boom)
    state = conn.execute("SELECT * FROM source_state WHERE source = 'flru_rss'").fetchone()
    assert state["consecutive_failures"] == 3
    health = {row["source"]: row for row in queries.source_health(conn)}
    assert health["flru_rss"]["status"] == "error"
    assert health["extra_feeds"]["status"] == "ok"
    listed = [row["source"] for row in queries.source_health(conn)]
    assert listed == sorted(listed)  # ORDER BY source


def test_per_row_error_is_partial_and_freezes_the_cursor(tmp_path, monkeypatch):
    conn = _db(tmp_path)
    path = tmp_path / "flru-feed.json"
    _write_json(path, {"version": 1, "items": {
        "5537770": _flru_item("5537770", "2026-12-30T10:00:00+00:00"),
        "5537771": _flru_item("5537771", "2026-12-30T12:00:00+00:00"),
    }})
    ingest.run_ingest(conn, _policy(), sources=["flru_feed"],
                      paths={"flru_feed": str(path)}, fetchers={})
    assert conn.execute(
        "SELECT cursor_at FROM source_state WHERE source = 'flru_feed'"
    ).fetchone()[0] == "2026-12-30T12:00:00Z"

    # a third card joins the file, but the second card now explodes in the row loop
    _write_json(path, {"version": 1, "items": {
        "5537770": _flru_item("5537770", "2026-12-30T10:00:00+00:00"),
        "5537771": _flru_item("5537771", "2026-12-30T12:00:00+00:00"),
        "5537772": _flru_item("5537772", "2026-12-30T15:00:00+00:00"),
    }})
    original = ingest.store_card
    calls = {"n": 0}

    def flaky(conn, card):
        calls["n"] += 1
        if calls["n"] == 2:
            raise ValueError("broken card")
        return original(conn, card)

    monkeypatch.setattr(ingest, "store_card", flaky)
    stats = ingest.run_ingest(conn, _policy(), sources=["flru_feed"],
                              paths={"flru_feed": str(path)}, fetchers={})["sources"]["flru_feed"]
    assert (stats["status"], stats["fetched"], stats["imported"],
            stats["skipped"], stats["errors"]) == ("partial", 3, 1, 1, 1)
    # the newer card was stored, but its 15:00 time never moved the cursor
    assert _listing(conn, "flru", "5537772") is not None
    assert _listing(conn, "flru", "5537770") is not None  # the first listing survived the row error
    assert conn.execute(
        "SELECT cursor_at FROM source_state WHERE source = 'flru_feed'"
    ).fetchone()[0] == "2026-12-30T12:00:00Z"
    run_row = conn.execute(
        "SELECT * FROM ingestion_run WHERE source = 'flru_feed' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert (run_row["status"], run_row["errors"]) == ("partial", 1)


class Crash(BaseException):
    """Deliberately not an Exception: the per-row guard must not swallow it."""


def test_base_exception_rolls_the_whole_source_back(tmp_path, monkeypatch):
    conn = _db(tmp_path)
    feed = _write_json(tmp_path / "flru-feed.json", {"version": 1, "items": {
        "5537701": _flru_item("5537701", "2026-12-30T10:00:00+00:00"),
        "5537702": _flru_item("5537702", "2026-12-30T11:00:00+00:00"),
    }})
    original = ingest.store_card
    calls = {"n": 0}

    def exploding(conn, card):
        calls["n"] += 1
        if calls["n"] == 2:
            raise Crash
        return original(conn, card)

    monkeypatch.setattr(ingest, "store_card", exploding)
    with pytest.raises(Crash):
        ingest.run_ingest(conn, _policy(), sources=["flru_feed"],
                          paths={"flru_feed": feed}, fetchers={})
    # the first card's insert lived inside the transaction and died with it
    assert conn.execute("SELECT COUNT(*) FROM listing").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM sighting").fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM ingestion_run WHERE source = 'flru_feed'").fetchone()[0] == 0
    state = conn.execute("SELECT * FROM source_state WHERE source = 'flru_feed'").fetchone()
    assert state is None or state["cursor_at"] is None  # no half-written run state


# --- detail jobs through run_ingest ---------------------------------------------


def test_detail_jobs_queue_only_for_textless_cards(tmp_path):
    conn = _db(tmp_path)
    # an archive card without a status and without any text: undecided and thin
    kwork = _write_json(tmp_path / "kwork-archive.json", {"version": 1, "orders": {
        "feed0001beef0002": {
            "url": "https://kwork.ru/projects/3280999/view",
            "title": "Сделать телеграм-бота для приёма заявок",
            "budget": "до 5 000 ₽",
            "first_seen": "2026-12-30T09:00:00+00:00",
            "last_checked": "2026-12-30T09:00:00+00:00",
        },
    }})
    flru = _write_json(tmp_path / "flru-feed.json", {"version": 1, "items": {
        "5533799": _flru_item("5533799", "2026-12-30T09:30:00+00:00",
                              title="Скрипт выгрузки в Google Sheets"),
    }})
    paths = {"kwork_archive": kwork, "flru_feed": flru}

    def run():
        return ingest.run_ingest(conn, _policy(), sources=["kwork_archive", "flru_feed"],
                                 paths=paths, fetchers={})

    run()
    thin = _listing(conn, "kwork", "3280999")
    fat = _listing(conn, "flru", "5533799")
    assert thin["review_state"] == "needs_detail"  # the detail job flipped the review state
    assert fat["review_state"] == "new"  # enough text: no detail job for this one
    assert conn.execute("SELECT COUNT(*) FROM job").fetchone()[0] == 1
    job = conn.execute("SELECT * FROM job WHERE kind = 'detail'").fetchone()
    assert job["status"] == "pending"
    payload = json.loads(job["payload"])
    assert payload["listing_id"] == thin["id"]
    assert payload["reason"]
    run()  # a repeat pass must not queue the same detail twice
    assert conn.execute("SELECT COUNT(*) FROM job").fetchone()[0] == 1


# --- policy step and idempotency -------------------------------------------------


def test_policy_step_classifies_and_reimports_stay_idempotent(tmp_path):
    conn, paths, _ = _ingest_files(tmp_path)
    salebot = _listing(conn, "kwork", "3281213")
    assert salebot["vertical"] == "salebot"
    assert salebot["extra_fit"] == 1
    assessment = conn.execute(
        "SELECT * FROM assessment WHERE listing_id = ? AND source = 'policy'", (salebot["id"],)
    ).fetchone()
    assert assessment["policy_version"] == "2026-12-30"
    assert assessment["decision"] == "extra_fit"

    tables = ("listing", "sighting", "event", "assessment", "duplicate_link", "opportunity")

    def counts():
        return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}

    before = counts()
    runs_before = conn.execute("SELECT COUNT(*) FROM ingestion_run").fetchone()[0]
    ingest.run_ingest(conn, _policy(), sources=list(FILE_SOURCE_STATS), paths=paths, fetchers={})
    assert counts() == before  # reimports change nothing but run bookkeeping
    assert conn.execute("SELECT COUNT(*) FROM ingestion_run").fetchone()[0] == runs_before + 3
    for name in FILE_SOURCE_STATS:
        assert conn.execute(
            "SELECT total_runs FROM source_state WHERE source = ?", (name,)
        ).fetchone()[0] == 2


# --- CLI ------------------------------------------------------------------------


def test_cli_ingest_health_queue_viewer(tmp_path, capsys):
    paths = _file_sources(tmp_path)
    db_path = str(tmp_path / "cli.db")
    assert cli.main(["init", "--db", db_path, "--policy", str(POLICY_PATH)]) == 0
    capsys.readouterr()
    assert cli.main([
        "ingest", "--db", db_path, "--policy", str(POLICY_PATH),
        "--sources", "kwork_archive,flru_feed,extra_feeds",
        "--kwork-archive", paths["kwork_archive"],
        "--flru-feed", paths["flru_feed"],
        "--extra-feed", paths["extra_feeds"],
        "--json",
    ]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload["sources"]) == {"kwork_archive", "flru_feed", "extra_feeds"}
    assert all(stats["status"] == "ok" for stats in payload["sources"].values())
    assert "policy" in payload

    # one manual detail job so the queue has a row to show
    conn = db.connect(db_path)
    design = conn.execute(
        "SELECT id FROM listing WHERE source = 'flaks' AND external_id = 'design1'").fetchone()
    service.request_detail(conn, listing_id=design["id"], reason="ручная проверка карточки")
    conn.commit()
    conn.close()

    assert cli.main(["health", "--db", db_path, "--json"]) == 0
    health = json.loads(capsys.readouterr().out)
    assert isinstance(health, list)
    assert {row["source"] for row in health} == {"kwork_archive", "flru_feed", "extra_feeds"}

    assert cli.main(["queue", "--db", db_path, "--json"]) == 0
    queue = json.loads(capsys.readouterr().out)
    assert isinstance(queue, list)
    assert any(item["source"] == "flaks" and item["reason"] == "ручная проверка карточки"
               for item in queue)

    out = tmp_path / "board.html"
    assert cli.main(["viewer", "--db", db_path, "--out", str(out)]) == 0
    assert out.exists()


def test_cli_ingest_no_network_sticks_to_file_sources(tmp_path, capsys):
    paths = _file_sources(tmp_path)
    db_path = str(tmp_path / "cli-offline.db")
    assert cli.main(["init", "--db", db_path, "--policy", str(POLICY_PATH)]) == 0
    capsys.readouterr()
    assert cli.main([
        "ingest", "--db", db_path, "--policy", str(POLICY_PATH),
        "--kwork-archive", paths["kwork_archive"],
        "--flru-feed", paths["flru_feed"],
        "--extra-feed", paths["extra_feeds"],
        "--no-network", "--json",
    ]) == 0
    payload = json.loads(capsys.readouterr().out)
    # no --sources given: --no-network keeps the run to the file sources, nothing dials out
    assert set(payload["sources"]) == {"kwork_archive", "flru_feed", "extra_feeds"}
    assert all(stats["status"] == "ok" for stats in payload["sources"].values())


def test_cli_ingest_unknown_source_fails_loudly(tmp_path, capsys):
    db_path = str(tmp_path / "cli-bogus.db")
    assert cli.main(["init", "--db", db_path, "--policy", str(POLICY_PATH)]) == 0
    capsys.readouterr()
    assert cli.main(["ingest", "--db", db_path, "--policy", str(POLICY_PATH),
                     "--sources", "bogus", "--json"]) == 1
    assert "bogus" in capsys.readouterr().err
