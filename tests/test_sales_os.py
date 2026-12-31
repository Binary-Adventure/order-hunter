"""Offline tests for the sales_os package: policy, migrations, service, queries."""

import re
import sqlite3
from pathlib import Path

import pytest

from sales_os import db, policy, queries, service

POLICY_PATH = Path(__file__).resolve().parent.parent / "policies" / "sales-2026-12-30.toml"

BASE_POLICY = """\
version = "test"

[rules]
paid_responses_allowed = false
price_500_is_not_skip_reason = true
auto_send_requires_acceptance_template = true
extra_fit_auto_send = false
fit_auto_send_min = 4.0
fit_borderline_min = 3.0
max_auto_per_day = 2

[hard_stops]
keywords = ["взлом"]

[[verticals]]
key = "core_v"
title = "Core"
core = true
allowed_to_respond = true
auto_send = true
acceptance_template_required = false
review_required = false
keywords = ["python"]

[[verticals]]
key = "extra_v"
title = "Extra"
core = false
allowed_to_respond = true
auto_send = false
acceptance_template_required = true
review_required = true
keywords = ["смм"]
"""


def _db(tmp_path):
    conn = db.connect(str(tmp_path / "sales.db"))
    db.apply_migrations(conn)
    return conn


def _write_policy(tmp_path, text):
    path = tmp_path / "policy.toml"
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_real_policy_loads_and_classifies():
    p = policy.load_policy(str(POLICY_PATH))
    assert p.version == "2026-12-30"
    assert policy.classify(p, "Нужен парсер на Python для CRM") == "python_automation"
    assert policy.classify(p, "Сделать бота для Salebot") == "salebot"
    # non-core verticals win over core even when both match
    assert policy.classify(p, "селбот и python интеграция") == "salebot"
    assert policy.classify(p, "Нужен дизайн интерьера") is None
    assert policy.hard_stop(p, "Captcha Bypass tool")
    assert policy.classify(p, "обход капчи на python") is None
    assert policy.is_extra_fit(p, "vpn_bots")
    assert not policy.is_extra_fit(p, "python_automation")
    assert not policy.is_extra_fit(p, "nope")


def test_minimal_policy_loads_and_classifies(tmp_path):
    p = policy.load_policy(_write_policy(tmp_path, BASE_POLICY))
    assert p.version == "test"
    assert policy.classify(p, "вести смм аккаунты и python") == "extra_v"
    assert policy.classify(p, "написать python скрипт") == "core_v"


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ('version = "test"', 'version = ""', "version"),
        ("paid_responses_allowed = false", "paid_responses_allowed = true", "paid_responses_allowed"),
        ("extra_fit_auto_send = false", "extra_fit_auto_send = true", "extra_fit_auto_send"),
        ("max_auto_per_day = 2", "max_auto_per_day = 0", "max_auto_per_day"),
        ("fit_auto_send_min = 4.0", "fit_auto_send_min = 2.0", "fit_auto_send_min"),
        ('key = "extra_v"', 'key = "core_v"', "duplicate vertical key"),
        (
            "core = false\nallowed_to_respond = true\nauto_send = false",
            "core = false\nallowed_to_respond = true\nauto_send = true",
            "auto_send = false",
        ),
        ('keywords = ["смм"]', "keywords = []", "keywords"),
    ],
)
def test_policy_rejects_unsafe_or_broken_files(tmp_path, old, new, message):
    path = _write_policy(tmp_path, BASE_POLICY.replace(old, new))
    with pytest.raises(ValueError, match=message):
        policy.load_policy(path)


def test_utc_now_format():
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", db.utc_now())


def test_migrations_are_idempotent(tmp_path):
    conn = db.connect(str(tmp_path / "s.db"))
    assert db.apply_migrations(conn) == ["001_init", "002_ingest", "003_triage", "004_assist"]
    assert db.apply_migrations(conn) == []
    conn.close()
    assert db.migrate(str(tmp_path / "s2.db")) == ["001_init", "002_ingest", "003_triage", "004_assist"]
    assert db.migrate(str(tmp_path / "s2.db")) == []


def test_listing_upsert_refreshes_content_but_never_clears(tmp_path):
    conn = _db(tmp_path)
    lid, created = service.get_or_create_listing(
        conn, source="kwork", external_id="101", title="Парсер", text="старый текст",
        vertical="python_automation", policy_version="2026-12-30",
    )
    assert created
    lid2, created2 = service.get_or_create_listing(
        conn, source="kwork", external_id="101", title="Парсер", text="новый текст",
        url="https://k/101",
    )
    assert (lid2, created2) == (lid, False)
    row = conn.execute("SELECT * FROM listing WHERE id = ?", (lid,)).fetchone()
    assert row["text"] == "новый текст"
    assert row["url"] == "https://k/101"
    assert row["vertical"] == "python_automation"  # classification survives a refresh
    # a refresh without new fields keeps the stored data
    service.get_or_create_listing(conn, source="kwork", external_id="101")
    row = conn.execute("SELECT * FROM listing WHERE id = ?", (lid,)).fetchone()
    assert row["text"] == "новый текст"
    assert row["url"] == "https://k/101"
    with pytest.raises(ValueError):
        service.get_or_create_listing(conn, source="", external_id="101")


def test_same_title_listings_share_opportunity(tmp_path):
    conn = _db(tmp_path)
    a, _ = service.get_or_create_listing(conn, source="kwork", external_id="1", title="Бот для магазина")
    b, _ = service.get_or_create_listing(conn, source="flru", external_id="1", title="Бот для магазина")
    opps = {
        conn.execute("SELECT opportunity_id FROM listing WHERE id = ?", (i,)).fetchone()[0]
        for i in (a, b)
    }
    assert len(opps) == 1


def test_sighting_dedupe(tmp_path):
    conn = _db(tmp_path)
    lid, _ = service.get_or_create_listing(conn, source="kwork", external_id="7")
    assert service.add_sighting(conn, lid, "kwork", "7", raw={"budget": "5000"})
    assert not service.add_sighting(conn, lid, "kwork", "7")
    assert conn.execute("SELECT COUNT(*) FROM sighting").fetchone()[0] == 1
    with pytest.raises(ValueError):
        service.add_sighting(conn, lid, "kwork", "")


def test_response_is_single_and_events_append_only(tmp_path):
    conn = _db(tmp_path)
    lid, _ = service.get_or_create_listing(conn, source="kwork", external_id="1")
    rid = service.add_response(conn, lid, channel="kwork", status="draft")
    with pytest.raises(service.ResponseExists):
        service.add_response(conn, lid)
    with pytest.raises(ValueError):
        service.record_event(conn, "response", rid, "exploded", occurred_at=db.utc_now())

    eid = service.record_event(
        conn, "response", rid, "sent", occurred_at=db.utc_now(),
        dedupe_key="resp-1-sent", data={"ok": True},
    )
    assert isinstance(eid, int)
    assert service.record_event(
        conn, "response", rid, "sent", occurred_at=db.utc_now(), dedupe_key="resp-1-sent"
    ) is None
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE event SET type = 'lost' WHERE id = ?", (eid,))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM event WHERE id = ?", (eid,))


def test_report_counts(tmp_path):
    conn = _db(tmp_path)
    p = policy.load_policy(str(POLICY_PATH))
    a, _ = service.get_or_create_listing(
        conn, source="kwork", external_id="1", title="VPN бот marzban",
        vertical="vpn_bots", extra_fit=1, review_state="skipped", policy_version=p.version,
    )
    b, _ = service.get_or_create_listing(
        conn, source="flru", external_id="9", title="Парсер python",
        vertical="python_automation", policy_version=p.version,
    )
    service.add_sighting(conn, a, "kwork", "1")
    service.add_sighting(conn, b, "flru", "9")
    conn.execute(
        "INSERT INTO duplicate_link (listing_a_id, listing_b_id, kind, reason, created_at)"
        " VALUES (?, ?, 'cross_post', 'cross-posted text', ?)",
        (a, b, db.utc_now()),
    )
    rid = service.add_response(conn, b, channel="flru", status="sent")
    service.record_event(conn, "response", rid, "sent", occurred_at=db.utc_now())

    r = queries.report(conn)
    assert r["listings_total"] == 2
    assert r["listings_by_source"] == {"kwork": 1, "flru": 1}
    assert r["listings_by_state"] == {"unknown": 2}
    assert r["listings_by_review"] == {"skipped": 1, "new": 1}
    assert r["opportunities"] == 2
    assert r["sightings"] == 2
    assert r["duplicate_links"] == 1
    assert r["extra_fit_listings"] == 1
    assert r["responses_total"] == 1
    assert r["responses_by_status"] == {"sent": 1}
    assert r["responses_offers_by_status"] == {"sent": 1}
    assert r["events_by_type"] == {"sent": 1}
    assert r["sent_offers"] == 1
    assert r["sent_offer_ids"] == ["9"]
    assert r["reassessment_candidates"] == [
        {
            "source": "kwork", "external_id": "1", "title": "VPN бот marzban",
            "vertical": "vpn_bots", "review_state": "skipped",
        }
    ]
    assert r["links"] == [
        {
            "a_source": "kwork", "a_external": "1",
            "b_source": "flru", "b_external": "9",
            "kind": "cross_post", "confidence": "probable",
        }
    ]


def test_show_listing(tmp_path):
    conn = _db(tmp_path)
    lid, _ = service.get_or_create_listing(
        conn, source="kwork", external_id="42", title="T", url="https://x/42",
        policy_version="2026-12-30",
    )
    conn.execute(
        "INSERT INTO assessment (listing_id, policy_version, decision, source, created_at)"
        " VALUES (?, '2026-12-30', 'allow', 'shadow', ?)",
        (lid, db.utc_now()),
    )
    rid = service.add_response(conn, lid, status="sent")
    service.record_event(conn, "listing", lid, "discovered", occurred_at=db.utc_now())
    service.record_event(conn, "response", rid, "sent", occurred_at=db.utc_now())

    shown = queries.show_listing(conn, source="kwork", external_id="42")
    assert shown["title"] == "T"
    assert shown["opportunity"]["id"] == shown["opportunity_id"]
    assert len(shown["assessments"]) == 1
    assert [r["status"] for r in shown["responses"]] == ["sent"]
    assert {e["type"] for e in shown["events"]} == {"discovered", "sent"}

    assert queries.show_listing(conn, url="https://x/42")["id"] == lid
    assert queries.show_listing(conn, source="kwork", external_id="nope") is None
    with pytest.raises(ValueError):
        queries.show_listing(conn)
