"""Offline tests for the Sales OS MVP-2 triage slice (MA-087, part D).

Everything runs on tmp_path databases; the only workspace files read are the
two policy TOMLs, through load_policy. The tests pin the agreed MVP-2
contract for the parallel parts A/B/C (migration 003, the 2026-12-31 policy
with its [sendability] table, triage.policy_assessment/assess_all and the
triage/draft queues), so they fail loudly until that code lands.
"""

import json
from pathlib import Path

import pytest

from sales_os import db, importer, policy, queries, service, triage

POLICY_31 = Path(__file__).parents[1] / "policies" / "sales-2026-12-31.toml"
POLICY_30 = Path(__file__).parents[1] / "policies" / "sales-2026-12-30.toml"

# The minimal valid policy shape of tests/test_sales_os.py, with a slot to
# attach a [sendability] table for the validation cases.
MINIMAL_POLICY = """\
version = "test"

[rules]
paid_responses_allowed = false
price_500_is_not_skip_reason = true
auto_send_requires_acceptance_template = true
extra_fit_auto_send = false
fit_auto_send_min = 4.0
fit_borderline_min = 3.0
max_auto_per_day = 2
proposal_max_chars = 3000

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


def _policy31():
    return policy.load_policy(str(POLICY_31))


def _listing(conn, source, external_id, title, **kwargs):
    lid, _ = service.get_or_create_listing(
        conn, source=source, external_id=external_id, title=title, **kwargs)
    return lid


def _columns(conn, table):
    return {row["name"]: row for row in conn.execute(f"PRAGMA table_info({table})")}


# --- policy 2026-12-31, sendability table, migration 003 ------------------------


def test_policy_2026_12_31_loads_with_sendability_table():
    p = policy.load_policy(str(POLICY_31))
    assert p.version == "2026-12-31"
    assert p.rules["proposal_max_chars"] == 3000
    assert p.sendability == {
        "kwork": "free", "flru": "paid", "hh": "free", "freelance_tg": "free",
        "flaks": "unknown", "geekjob": "unknown", "tgchannel": "free",
    }
    assert policy.sendability_for(p, "kwork") == "free"
    assert policy.sendability_for(p, "flru") == "paid"
    assert policy.sendability_for(p, "flaks") == "unknown"
    # the new table changes nothing about classification
    assert policy.classify(p, "Нужен парсер на Python") == "python_automation"


def test_policy_2026_12_30_loads_without_sendability_table():
    p = policy.load_policy(str(POLICY_30))
    assert p.version == "2026-12-30"
    assert p.sendability == {}
    # a source missing from the table (or from any table) falls back to unknown
    assert policy.sendability_for(p, "kwork") == "unknown"
    assert policy.sendability_for(p, "anything-else") == "unknown"


def test_policy_sendability_table_values_are_validated(tmp_path):
    def write(table):
        path = tmp_path / "policy.toml"
        path.write_text(MINIMAL_POLICY + f"\n[sendability]\n{table}\n", encoding="utf-8")
        return str(path)

    # all four contract values are accepted
    p = policy.load_policy(write(
        'kwork = "free"\nflru = "paid"\nflaks = "unknown"\ngeekjob = "inaccessible"'))
    assert p.sendability == {
        "kwork": "free", "flru": "paid", "flaks": "unknown", "geekjob": "inaccessible"}
    for bad in ('kwork = "cheap"', 'kwork = ""', "kwork = 1"):
        with pytest.raises(ValueError):
            policy.load_policy(write(bad))


def test_migration_003_adds_triage_columns_and_job_index(tmp_path):
    conn = db.connect(str(tmp_path / "s.db"))
    assert db.apply_migrations(conn) == ["001_init", "002_ingest", "003_triage", "004_assist"]
    assert db.apply_migrations(conn) == []  # idempotent

    listing = _columns(conn, "listing")
    assert listing["fit"]["type"].upper() == "REAL"
    assert listing["sendability"]["type"].upper() == "TEXT"
    assert "unknown" in str(listing["sendability"]["dflt_value"])
    assert listing["priority"]["type"].upper() == "INTEGER"

    assessment = _columns(conn, "assessment")
    assert {"sendability", "priority", "fit_axes", "first_stage", "risks"} <= set(assessment)
    assert "unknown" in str(assessment["sendability"]["dflt_value"])

    proposal = _columns(conn, "proposal")
    assert {"assumptions", "proof_ids"} <= set(proposal)

    indexes = {row["name"] for row in conn.execute("PRAGMA index_list(job)")}
    assert "idx_job_kind_status" in indexes


# --- triage constants and policy_assessment -------------------------------------


def test_triage_contract_constants():
    assert set(triage.SENDABILITIES) == {"free", "paid", "unknown", "inaccessible"}
    assert triage.PRIORITY_BY_SENDABILITY == {
        "free": 4, "unknown": 3, "paid": 2, "inaccessible": 1}
    assert triage.FIT_ALLOW == 4.0
    assert triage.FIT_EXTRA == 3.0
    assert triage.FIT_SKIP == 0.0


def test_policy_assessment_core_allow_free_source():
    p = _policy31()
    a = triage.policy_assessment(
        p, title="Разработка Telegram-бота на Python", source="kwork", budget_text="15 000 ₽")
    assert a["vertical"] == "python_automation"
    assert a["decision"] == "allow"
    assert a["fit"] == 4.0
    assert a["sendability"] == "free"
    assert a["priority"] == 5  # free (4) + allowed to respond
    assert a["allowed_to_respond"] == 1
    assert a["acceptance_template_required"] == 0
    assert a["review_required"] == 0
    assert a["reason_codes"] == ["vertical:python_automation"]
    assert a["fit_axes"] == {"vertical": "python_automation", "budget_known": True,
                             "source": "kwork"}


def test_policy_assessment_extra_fit_free_and_paid():
    p = _policy31()
    salebot = triage.policy_assessment(
        p, title="Создать бота поддержки в Salebot", text="Нужен бот для приёма заявок.",
        source="kwork")
    assert salebot["vertical"] == "salebot"
    assert salebot["decision"] == "extra_fit"
    assert salebot["fit"] == 3.0
    assert salebot["sendability"] == "free"
    assert salebot["priority"] == 5  # free (4) + allowed to respond
    assert salebot["allowed_to_respond"] == 1
    assert salebot["acceptance_template_required"] == 1
    assert salebot["review_required"] == 1
    assert salebot["reason_codes"] == ["extra_fit_vertical"]
    assert salebot["fit_axes"]["budget_known"] is False  # no budget_text given

    marzban = triage.policy_assessment(p, title="Настроить VPN панель Marzban", source="flru")
    assert marzban["vertical"] == "vpn_bots"
    assert marzban["decision"] == "extra_fit"
    assert marzban["sendability"] == "paid"
    assert marzban["priority"] == 3  # paid (2) + allowed to respond


def test_policy_assessment_ambiguous_hard_stop_and_unknown_source():
    p = _policy31()
    neither = triage.policy_assessment(p, title="удалённая работа, дизайн интерьера",
                                       source="kwork")
    assert neither["vertical"] is None
    assert neither["decision"] == "ambiguous"
    assert neither["fit"] is None
    assert neither["sendability"] == "free"
    assert neither["priority"] == 4  # free, no respond bonus
    assert neither["allowed_to_respond"] == 0
    assert neither["acceptance_template_required"] == 0
    assert neither["review_required"] == 0
    assert neither["reason_codes"] == ["no_vertical_match"]
    assert neither["fit_axes"] == {"vertical": None, "budget_known": False, "source": "kwork"}

    stop = triage.policy_assessment(p, text="Скрипт для обхода капчи", source="flaks")
    assert stop["decision"] == "skip"
    assert stop["fit"] == 0.0
    assert stop["sendability"] == "unknown"
    assert stop["priority"] == 1  # a hard stop always sits at the bottom
    assert stop["reason_codes"] == ["hard_stop"]

    stranger = triage.policy_assessment(p, title="Разработка Telegram-бота на Python",
                                        source="weboard")
    assert stranger["decision"] == "allow"
    assert stranger["sendability"] == "unknown"  # source missing from the table
    assert stranger["priority"] == 4  # unknown (3) + allowed to respond


# --- assess_all: policy switch, reassessment, idempotency -----------------------


def _mixed_fixture(tmp_path):
    """One listing per decision shape: core allow, skipped extra-fit, ambiguous,
    hard stop, a cross-post twin pair (one of them closed) and a paid allow."""
    conn = _db(tmp_path)
    ids = {
        "core": _listing(conn, "kwork", "3281111", "Разработка Telegram-бота на Python",
                         budget_text="15 000 ₽"),
        "extra": _listing(conn, "kwork", "3281213", "Создать бота поддержки в Salebot",
                          review_state="skipped"),
        "ambig": _listing(conn, "kwork", "3280999", "Дизайн интерьера квартиры"),
        "stop": _listing(conn, "kwork", "3280777", "Скрипт для обхода капчи"),
        "twin": _listing(conn, "kwork", "3281181", "Парсер маркетплейсов на Python"),
        "closed": _listing(conn, "flru", "5533700", "Парсер маркетплейсов на Python",
                           state="closed"),
        "paid": _listing(conn, "flru", "5533850", "Интеграция с CRM через API", state="open"),
    }
    conn.commit()
    return conn, ids


def test_assess_all_reassesses_open_listings_on_new_policy_version(tmp_path):
    conn, ids = _mixed_fixture(tmp_path)
    p30 = policy.load_policy(str(POLICY_30))
    p31 = _policy31()

    stats30 = importer.apply_policy_and_duplicates(conn, p30)
    conn.commit()
    assert set(stats30) == {"classified", "extra_fit", "ambiguous", "skip", "reassessed",
                            "reassessed_open", "cross_post_groups", "duplicate_links"}
    assert (stats30["classified"], stats30["extra_fit"], stats30["ambiguous"],
            stats30["skip"]) == (5, 1, 1, 1)
    assert (stats30["cross_post_groups"], stats30["duplicate_links"]) == (1, 1)
    # the 12-30 policy has no [sendability] table: every source falls back to unknown
    core = conn.execute("SELECT * FROM listing WHERE id = ?", (ids["core"],)).fetchone()
    assert core["policy_version"] == "2026-12-30"
    assert (core["fit"], core["sendability"], core["priority"]) == (4.0, "unknown", 4)
    ambig = conn.execute("SELECT fit, sendability, priority FROM listing WHERE id = ?",
                         (ids["ambig"],)).fetchone()
    assert (ambig["fit"], ambig["sendability"], ambig["priority"]) == (None, "unknown", 3)

    stats31 = importer.apply_policy_and_duplicates(conn, p31)
    conn.commit()
    assert (stats31["classified"], stats31["extra_fit"], stats31["ambiguous"],
            stats31["skip"]) == (5, 1, 1, 1)
    # every listing got a 2026-12-31 policy assessment, ambiguous and skip included
    rows = conn.execute(
        "SELECT * FROM assessment WHERE policy_version = '2026-12-31' AND source = 'policy'"
    ).fetchall()
    assert len(rows) == 7
    assert conn.execute("SELECT COUNT(*) FROM assessment").fetchone()[0] == 14  # 12-30 + 12-31
    assessed = {row["listing_id"]: row for row in rows}
    assert assessed[ids["core"]]["decision"] == "allow"
    assert assessed[ids["extra"]]["decision"] == "extra_fit"
    assert assessed[ids["ambig"]]["decision"] == "ambiguous"
    assert assessed[ids["stop"]]["decision"] == "skip"
    for key in ("twin", "closed", "paid"):
        assert assessed[ids[key]]["decision"] == "allow"
    assert (assessed[ids["core"]]["fit"], assessed[ids["extra"]]["fit"],
            assessed[ids["ambig"]]["fit"], assessed[ids["stop"]]["fit"]) == (
        4.0, 3.0, None, 0.0)
    assert (assessed[ids["core"]]["sendability"], assessed[ids["core"]]["priority"]) == (
        "free", 5)
    assert (assessed[ids["paid"]]["sendability"], assessed[ids["paid"]]["priority"]) == (
        "paid", 3)
    assert json.loads(assessed[ids["ambig"]]["reason_codes"]) == ["no_vertical_match"]
    assert json.loads(assessed[ids["core"]]["fit_axes"]) == {
        "vertical": "python_automation", "budget_known": True, "source": "kwork"}
    # policy assessments carry no first-stage plan and no risks
    assert assessed[ids["core"]]["first_stage"] is None
    assert assessed[ids["core"]]["risks"] is None

    # every listing row moves to the new version with recomputed fields
    expected = {
        "core": (4.0, "free", 5), "extra": (3.0, "free", 5), "ambig": (None, "free", 4),
        "stop": (0.0, "free", 1), "twin": (4.0, "free", 5), "closed": (4.0, "paid", 3),
        "paid": (4.0, "paid", 3),
    }
    for key, values in expected.items():
        row = conn.execute(
            "SELECT policy_version, fit, sendability, priority FROM listing WHERE id = ?",
            (ids[key],)).fetchone()
        assert row["policy_version"] == "2026-12-31"
        assert (row["fit"], row["sendability"], row["priority"]) == values, key

    # open listings are reassessed on the version change, closed ones are not
    open_keys = ("core", "extra", "ambig", "stop", "twin", "paid")
    for key in open_keys:
        assert conn.execute(
            "SELECT 1 FROM event WHERE type = 'reassessed' AND dedupe_key = ?",
            (f"policy:2026-12-31:reassessed:{ids[key]}",)).fetchone() is not None, key
    assert conn.execute(
        "SELECT 1 FROM event WHERE type = 'reassessed' AND dedupe_key = ?",
        (f"policy:2026-12-31:reassessed:{ids['closed']}",)).fetchone() is None
    assert conn.execute(
        "SELECT COUNT(*) FROM event WHERE type = 'reassessed'"
        " AND dedupe_key LIKE 'policy:2026-12-31:reassessed:%'").fetchone()[0] == 6
    assert stats31["reassessed"] == 6
    assert stats31["reassessed_open"] == 6
    rev = conn.execute(
        "SELECT * FROM event WHERE dedupe_key = ?",
        (f"policy:2026-12-31:reassessed:{ids['core']}",)).fetchone()
    rdata = json.loads(rev["data"])
    assert rdata["from"] == "2026-12-30"
    assert rdata["to"] == "2026-12-31"
    assert rdata["decision"] == "allow"

    # every listing also has its assessed event, with the decision in the payload
    ev = conn.execute(
        "SELECT * FROM event WHERE dedupe_key = ?",
        (f"policy:2026-12-31:assessed:{ids['core']}",)).fetchone()
    assert ev["actor"] == "import"
    data = json.loads(ev["data"])
    assert data["decision"] == "allow"
    assert data["fit"] == 4.0
    assert data["sendability"] == "free"
    assert data["priority"] == 5

    # the skipped extra-fit order stays flagged for manual review
    assert {
        "source": "kwork", "external_id": "3281213",
        "title": "Создать бота поддержки в Salebot",
        "vertical": "salebot", "review_state": "skipped",
    } in queries.report(conn)["reassessment_candidates"]


def test_assess_all_same_version_rerun_is_idempotent(tmp_path):
    conn, ids = _mixed_fixture(tmp_path)
    p31 = _policy31()
    importer.apply_policy_and_duplicates(conn, policy.load_policy(str(POLICY_30)))
    importer.apply_policy_and_duplicates(conn, p31)
    conn.commit()

    def counts():
        return {table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("assessment", "event", "duplicate_link", "opportunity")}

    def listing_rows():
        return {lid: tuple(conn.execute(
            "SELECT vertical, extra_fit, policy_version, fit, sendability, priority"
            " FROM listing WHERE id = ?", (lid,)).fetchone()) for lid in ids.values()}

    before, rows_before = counts(), listing_rows()
    importer.apply_policy_and_duplicates(conn, p31)
    conn.commit()
    assert counts() == before  # no second assessments, events or links
    assert listing_rows() == rows_before  # and no field churn

    # the cross-post link between the twin titles survives the re-runs
    assert conn.execute("SELECT COUNT(*) FROM duplicate_link").fetchone()[0] == 1
    link = conn.execute("SELECT * FROM duplicate_link").fetchone()
    assert {link["listing_a_id"], link["listing_b_id"]} == {ids["twin"], ids["closed"]}
    assert (link["kind"], link["confidence"]) == ("cross_post", "probable")
    assert conn.execute(
        "SELECT COUNT(DISTINCT opportunity_id) FROM listing WHERE id IN (?, ?)",
        (ids["twin"], ids["closed"])).fetchone()[0] == 1


# --- triage_queue ---------------------------------------------------------------


def test_triage_queue_membership_order_limit_and_fields(tmp_path):
    conn = _db(tmp_path)
    p31 = _policy31()
    first = _listing(conn, "kwork", "101", "Дизайн интерьера квартиры сто один",
                     text="Нужен дизайнер, визуализации и подбор материалов.",
                     url="https://kwork.ru/projects/101", budget_text="10 000 ₽")
    second = _listing(conn, "kwork", "102", "Дизайн интерьера квартиры сто два",
                      text="Нужен дизайнер интерьера.", review_state="needs_detail")
    extra_flru = _listing(conn, "flru", "104", "Создать бота поддержки в Salebot")
    agent_done = _listing(conn, "kwork", "105", "Дизайн интерьера квартиры сто пять",
                          text="Нужен дизайнер интерьера.")
    answered = _listing(conn, "flru", "106", "Дизайн интерьера квартиры сто шесть",
                        text="Нужен дизайнер интерьера.")
    _allow = _listing(conn, "kwork", "107", "Разработка Telegram-бота на Python")
    _skipped_extra = _listing(conn, "kwork", "108", "Сделать бота для Salebot",
                              review_state="skipped")
    importer.apply_policy_and_duplicates(conn, p31)
    conn.commit()
    # an agent assessment of the current version, or a response, empties the slot
    conn.execute(
        "INSERT INTO assessment (listing_id, policy_version, vertical, decision, fit,"
        " sendability, priority, source, created_at)"
        " VALUES (?, '2026-12-31', 'python_automation', 'allow', 4.5, 'free', 5, 'agent', ?)",
        (agent_done, db.utc_now()))
    service.add_response(conn, answered, channel="flru", status="draft")
    conn.commit()

    queue = queries.triage_queue(conn)
    # ambiguous new + ambiguous needs_detail + extra_fit new; priority desc, then id
    assert [row["listing_id"] for row in queue] == [first, second, extra_flru]
    assert queries.triage_queue(conn, limit=2) == queue[:2]

    row = queue[0]
    for field in ("listing_id", "source", "external_id", "url", "title", "text",
                  "budget_text", "state", "review_state", "vertical", "extra_fit",
                  "fit", "sendability", "priority", "decision", "reason_codes",
                  "published_at", "created_at"):
        assert field in row, field
    assert (row["source"], row["external_id"], row["url"], row["budget_text"]) == (
        "kwork", "101", "https://kwork.ru/projects/101", "10 000 ₽")
    assert row["decision"] == "ambiguous"
    assert row["reason_codes"] == ["no_vertical_match"]  # parsed list, not raw JSON
    assert row["fit"] is None
    assert (row["sendability"], row["priority"]) == ("free", 4)
    assert row["extra_fit"] == 0


# --- draft_queue ----------------------------------------------------------------


def test_draft_queue_membership_agent_override_and_fields(tmp_path):
    conn = _db(tmp_path)
    p31 = _policy31()
    allow_new = _listing(conn, "kwork", "201", "Разработка Telegram-бота на Python")
    allow_triaged = _listing(conn, "kwork", "202", "Парсер сайтов на Python",
                             review_state="triaged")
    _extra_new = _listing(conn, "kwork", "203", "Создать бота поддержки в Salebot")
    extra_triaged = _listing(conn, "kwork", "204", "Ведение СММ сообществ",
                             review_state="triaged")
    _ambiguous = _listing(conn, "kwork", "205", "Дизайн интерьера квартиры")
    _hard_stop = _listing(conn, "kwork", "206", "Скрипт для обхода капчи")
    proposed = _listing(conn, "kwork", "207", "Интеграция с CRM через API",
                        review_state="triaged")
    answered = _listing(conn, "kwork", "208", "Телеграм бот для заявок",
                        review_state="triaged")
    overridden = _listing(conn, "kwork", "209", "Визуализации интерьера под ключ",
                          review_state="triaged")
    importer.apply_policy_and_duplicates(conn, p31)
    conn.commit()
    conn.execute(
        "INSERT INTO proposal (listing_id, version, text, created_at)"
        " VALUES (?, 1, 'черновик уже есть', ?)", (proposed, db.utc_now()))
    service.add_response(conn, answered, status="draft")
    # the agent overrode the ambiguous policy call on the same policy version
    conn.execute(
        "INSERT INTO assessment (listing_id, policy_version, vertical, decision, fit,"
        " sendability, priority, source, created_at)"
        " VALUES (?, '2026-12-31', 'python_automation', 'allow', 4.5, 'free', 5, 'agent', ?)",
        (overridden, db.utc_now()))
    conn.commit()

    queue = queries.draft_queue(conn)
    # allow new + allow triaged + extra_fit triaged + the agent-overridden listing;
    # extra_fit/new, ambiguous, skip, proposed and answered stay out
    assert [row["listing_id"] for row in queue] == [
        allow_new, allow_triaged, extra_triaged, overridden]

    row = queue[0]
    for field in ("listing_id", "source", "external_id", "url", "title", "text",
                  "budget_text", "state", "review_state", "vertical", "fit",
                  "sendability", "priority", "decision", "reason_codes", "policy_version"):
        assert field in row, field
    assert row["policy_version"] == "2026-12-31"
    assert row["decision"] == "allow"
    assert isinstance(row["reason_codes"], list)

    # the agent assessment wins over the policy one on the same version
    winner = queue[-1]
    assert winner["listing_id"] == overridden
    assert (winner["decision"], winner["vertical"], winner["fit"]) == (
        "allow", "python_automation", 4.5)
