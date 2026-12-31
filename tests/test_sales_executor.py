"""Offline contract tests for Sales OS MVP-3 execution (MA-087, part D).

Everything runs on tmp_path databases and self-written fixtures: no real
data/, _tools path or network call is ever touched (subprocess_executor is
exercised with local sys.executable scripts written into tmp_path). The
tests pin the agreed MVP-3 contract (policy [automation], migration 004,
executor.py and its send flow) written in parallel as parts A/B/C, so they
fail loudly until that code lands, exactly like the MVP-2 contract tests did.
"""

import json
import re
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sales_os import agents, db, executor, importer, policy, service

POLICY_31 = Path(__file__).parents[1] / "policies" / "sales-2026-12-31.toml"
POLICY_30 = Path(__file__).parents[1] / "policies" / "sales-2026-12-30.toml"

# The minimal valid policy shape of tests/test_sales_triage.py, with a slot
# to attach an [automation] section for the validation cases.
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

EVALUATE_KEYS = frozenset((
    "eligible", "reasons", "auto_send_allowed", "auto_send_reasons", "listing_id",
    "source", "external_id", "url", "title", "state", "review_state", "vertical",
    "decision", "fit", "sendability", "priority", "policy_version", "proposal_id",
    "proposal_version", "response_status", "response_id", "send_mode",
    "quota_used_today", "quota_left",
))
PREPARE_KEYS = frozenset((
    "listing_id", "response_id", "send_key", "send_mode", "channel", "url", "title",
    "text", "price", "currency", "proposal_id", "proposal_version", "status", "checks",
))
MARK_SENT_KEYS = frozenset((
    "listing_id", "response_id", "status", "sent_at", "receipt", "send_key",
    "followup_id", "alert_queued",
))
TICK_KEYS = frozenset((
    "mode", "execute", "planned", "skipped", "sent", "quota_used_today", "quota_left",
))


def _db(tmp_path):
    conn = db.connect(str(tmp_path / "executor.db"))
    db.apply_migrations(conn)
    return conn


def _policy():
    return policy.load_policy(str(POLICY_31))


def _execute_policy_path(tmp_path):
    """The 12-31 policy with [automation] switched to execute + auto-send."""
    text = POLICY_31.read_text(encoding="utf-8")
    text = re.sub(r'mode\s*=\s*["\']assist["\']', 'mode = "execute"', text)
    text = re.sub(r'auto_send_enabled\s*=\s*false', 'auto_send_enabled = true', text)
    path = tmp_path / "policy-execute.toml"
    path.write_text(text, encoding="utf-8")
    return path


def _execute_policy(tmp_path):
    return policy.load_policy(str(_execute_policy_path(tmp_path)))


def _ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _now() -> datetime:
    return datetime.now(UTC)


def _listing(conn, external_id, title="Нужен парсер на Python", source="kwork", **kwargs):
    url = {
        "kwork": f"https://kwork.ru/projects/{external_id}/view",
        "hh": f"https://hh.ru/vacancy/{external_id}",
    }.get(source, f"https://www.fl.ru/projects/{external_id}/")
    lid, _ = service.get_or_create_listing(
        conn, source=source, external_id=external_id, url=url, title=title, **kwargs)
    return lid


def _assess(conn, pol):
    """Policy assessment for every listing; idempotent per policy version."""
    return importer.apply_policy_and_duplicates(conn, pol)


def _allow(conn, pol, external_id, *, source="kwork", title="Нужен парсер на Python",
           proposal=True):
    """A core python_automation listing the executor may respond to."""
    lid = _listing(conn, external_id, title, source=source)
    _assess(conn, pol)
    if proposal:
        agents.save_proposal(conn, lid, {"text": f"Возьмусь: {title}", "price": 5000,
                                         "currency": "RUB"}, policy=pol)
    return lid


def _extra_fit(conn, pol, external_id, *, triaged=True, with_agent=True, proposal=True):
    """A Salebot extra-fit listing: optionally triaged, with an agent first stage."""
    lid = _listing(conn, external_id, "Создать бота поддержки в Salebot",
                   text="описание заказа")
    _assess(conn, pol)
    if triaged:
        conn.execute("UPDATE listing SET review_state = 'triaged' WHERE id = ?", (lid,))
    if with_agent:
        conn.execute(
            "INSERT INTO assessment (listing_id, policy_version, vertical, decision, fit,"
            " allowed_to_respond, acceptance_template_required, review_required,"
            " reason_codes, source, created_at, sendability, priority, first_stage)"
            " VALUES (?, ?, 'salebot', 'extra_fit', 4, 1, 1, 1, ?, 'agent', ?, 'free', 2,"
            " 'уточнить шаблон')",
            (lid, pol.version, json.dumps(["тест"], ensure_ascii=False), db.utc_now()))
    if proposal:
        agents.save_proposal(conn, lid, {"text": "Возьмусь за бота в Salebot",
                                         "assumptions": "опыт с Salebot есть",
                                         "proof_ids": ["kwork:3281213"]}, policy=pol)
    return lid


def _columns(conn, table):
    return {row["name"]: row for row in conn.execute(f"PRAGMA table_info({table})")}


def _table_counts(conn):
    return {table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("response", "event", "followup", "alert_outbox")}


def _response_phases(conn, response_id):
    """phase values of the status_changed events of one response."""
    phases = []
    for row in conn.execute(
            "SELECT data FROM event WHERE entity_type = 'response' AND entity_id = ?"
            " AND type = 'status_changed'", (response_id,)):
        if row["data"]:
            phases.append(json.loads(row["data"]).get("phase"))
    return phases


def _planned_ids(result):
    """Listing ids of the tick's planned candidates, int or {listing_id: ...} rows."""
    ids = set()
    for item in result["planned"]:
        ids.add(item if isinstance(item, int) else item.get("listing_id"))
    return ids


def _skip_codes(result):
    """Skip reason codes of the tick, whatever row shape the report uses."""
    codes = set()
    for item in result["skipped"]:
        if isinstance(item, str):
            codes.add(item)
        elif isinstance(item, dict):
            codes.add(item.get("reason") or item.get("reason_code") or item.get("code"))
    return codes


def _sent_count(result):
    value = result["sent"]
    return value if isinstance(value, int) else len(value)


# --- contract surface and policy [automation] ------------------------------------


def test_executor_contract_surface():
    for exc in (executor.ValidationError, executor.SendBlocked, executor.SendConflict):
        assert issubclass(exc, executor.ExecutorError)


def test_policy_automation_defaults_without_section(tmp_path):
    path = tmp_path / "no-automation.toml"
    path.write_text(MINIMAL_POLICY, encoding="utf-8")
    p = policy.load_policy(str(path))
    a = p.automation
    assert (a.mode, a.auto_send_enabled, a.alert_chat_id) == ("assist", False, "-5597335125")
    assert (a.followup_exchange_hours, a.followup_hh_working_days) == (20, 2)
    assert (a.max_followups, a.stale_send_minutes) == (2, 15)

    # the shipped 12-30 policy has no [automation] either: the same defaults
    p30 = policy.load_policy(str(POLICY_30))
    for field in ("mode", "auto_send_enabled", "alert_chat_id",
                  "followup_exchange_hours", "followup_hh_working_days",
                  "max_followups", "stale_send_minutes"):
        assert getattr(p30.automation, field) == getattr(a, field), field


def test_policy_2026_12_31_reads_automation_section():
    p = policy.load_policy(str(POLICY_31))
    a = p.automation
    assert a.mode == "assist"
    assert a.auto_send_enabled is False
    assert a.followup_exchange_hours == 20
    assert a.followup_hh_working_days == 2
    assert a.max_followups == 2
    assert a.stale_send_minutes == 15
    assert a.alert_chat_id == "-5597335125"


def test_policy_automation_section_is_validated(tmp_path):
    def _toml(value):
        # JSON string escaping is TOML-compatible for the values used here
        if isinstance(value, bool):
            return str(value).lower()
        if isinstance(value, str):
            return json.dumps(value)
        return str(value)

    def load_automation(**overrides):
        values = {"mode": "assist", "auto_send_enabled": False,
                  "followup_exchange_hours": 20, "followup_hh_working_days": 2,
                  "max_followups": 2, "stale_send_minutes": 15}
        values.update(overrides)
        section = "\n[automation]\n" + "\n".join(
            f"{key} = {_toml(value)}" for key, value in values.items()) + "\n"
        path = tmp_path / "automation.toml"
        path.write_text(MINIMAL_POLICY + section, encoding="utf-8")
        return policy.load_policy(str(path))

    # the whole allowed range loads
    for mode in ("assist", "shadow", "execute"):
        assert load_automation(mode=mode).automation.mode == mode
    assert load_automation(mode="execute",
                           auto_send_enabled=True).automation.auto_send_enabled is True
    assert load_automation(followup_exchange_hours=18).automation.followup_exchange_hours == 18
    assert load_automation(followup_exchange_hours=24).automation.followup_exchange_hours == 24
    assert load_automation(followup_hh_working_days=1).automation.followup_hh_working_days == 1
    assert load_automation(followup_hh_working_days=3).automation.followup_hh_working_days == 3
    assert load_automation(max_followups=1).automation.max_followups == 1
    assert load_automation(max_followups=2).automation.max_followups == 2
    assert load_automation(stale_send_minutes=1).automation.stale_send_minutes == 1

    # every contract breach is a ValueError
    for bad in (
        {"mode": "turbo"},
        {"auto_send_enabled": True},                      # auto-send outside execute mode
        {"mode": "shadow", "auto_send_enabled": True},
        {"followup_exchange_hours": 10},
        {"followup_exchange_hours": 25},
        {"followup_hh_working_days": 0},
        {"followup_hh_working_days": 5},
        {"max_followups": 0},
        {"max_followups": 3},
        {"max_followups": 2.5},
        {"stale_send_minutes": 0},
        {"stale_send_minutes": -5},
        {"mode": 1},                                      # wrong types
        {"auto_send_enabled": "true"},
        {"followup_exchange_hours": "20"},
    ):
        with pytest.raises(ValueError):
            load_automation(**bad)


# --- migration 004 ---------------------------------------------------------------


def test_migration_004_assist_columns_indexes_and_idempotency(tmp_path):
    conn = db.connect(str(tmp_path / "m004.db"))
    assert db.apply_migrations(conn) == ["001_init", "002_ingest", "003_triage", "004_assist"]
    assert db.apply_migrations(conn) == []  # idempotent

    response = _columns(conn, "response")
    assert {"send_key", "send_mode", "receipt", "last_attempt_at"} <= set(response)
    assert response["reconcile_required"]["notnull"] == 1
    assert str(response["reconcile_required"]["dflt_value"]) == "0"

    followup = _columns(conn, "followup")
    assert {"kind", "sent_at", "updated_at"} <= set(followup)
    assert followup["attempt_no"]["notnull"] == 1
    assert str(followup["attempt_no"]["dflt_value"]) == "1"

    outbox = _columns(conn, "alert_outbox")
    assert {"last_error", "updated_at"} <= set(outbox)
    assert outbox["attempts"]["notnull"] == 1
    assert str(outbox["attempts"]["dflt_value"]) == "0"

    # send_key carries a partial unique index: duplicates clash, NULLs coexist
    indexes = [row["sql"] for row in conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'index' AND tbl_name = 'response'"
        " AND sql IS NOT NULL")]
    send_key_indexes = [sql for sql in indexes if "send_key" in sql]
    assert send_key_indexes, "response needs an explicit send_key index"
    assert any("unique" in sql.lower() and "where" in sql.lower()
               for sql in send_key_indexes)
    # followup and alert_outbox gained their own indexes (names are not pinned)
    for table in ("followup", "alert_outbox"):
        assert conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'index' AND tbl_name = ?"
            " AND sql IS NOT NULL", (table,)).fetchone()[0] >= 1, table

    la, _ = service.get_or_create_listing(conn, source="kwork", external_id="a", title="t")
    lb, _ = service.get_or_create_listing(conn, source="kwork", external_id="b", title="t")
    ra = service.add_response(conn, la)
    service.add_response(conn, lb)  # two NULL send_keys already coexist
    conn.execute("UPDATE response SET send_key = 'dup' WHERE id = ?", (ra,))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE response SET send_key = 'dup' WHERE listing_id = ?", (lb,))


# --- evaluate_send ---------------------------------------------------------------


def test_evaluate_send_eligible_allow_and_extra_fit(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    lid = _allow(conn, pol, "501")
    extra = _extra_fit(conn, pol, "502")

    result = executor.evaluate_send(conn, lid, pol)
    assert set(result) == EVALUATE_KEYS
    assert result["eligible"] is True
    assert result["reasons"] == []
    assert result["auto_send_allowed"] is False  # assist mode keeps the switch off
    assert "execute_mode_disabled" in result["auto_send_reasons"]
    assert result["listing_id"] == lid
    assert (result["source"], result["external_id"]) == ("kwork", "501")
    assert result["url"] == "https://kwork.ru/projects/501/view"
    assert result["title"] == "Нужен парсер на Python"
    assert result["state"] == "unknown"
    assert result["review_state"] == "new"
    assert result["vertical"] == "python_automation"
    assert result["decision"] == "allow"
    assert result["fit"] == 4.0
    assert result["sendability"] == "free"
    assert result["priority"] == 5
    assert result["policy_version"] == pol.version
    assert result["proposal_id"] is not None
    assert result["proposal_version"] == 1
    assert result["response_status"] is None
    assert result["response_id"] is None
    assert result["send_mode"] is None
    assert result["quota_used_today"] == 0
    assert result["quota_left"] == pol.rules["max_auto_per_day"]

    # a triaged extra-fit listing with an agent first stage is sendable too
    extra_verdict = executor.evaluate_send(conn, extra, pol)
    assert extra_verdict["eligible"] is True
    assert extra_verdict["decision"] == "extra_fit"
    assert extra_verdict["auto_send_allowed"] is False


def test_evaluate_send_reasons(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    # every listing first: assess_all refreshes listing fields on each _allow
    allow = _allow(conn, pol, "601")
    closed = _allow(conn, pol, "602")
    expired = _allow(conn, pol, "603")
    skipped = _allow(conn, pol, "604")
    stale = _allow(conn, pol, "605")
    ambiguous = _listing(conn, "606", "Дизайн интерьера квартиры")
    _assess(conn, pol)  # ambiguous -> decision ambiguous, no proposal
    noncore_new = _extra_fit(conn, pol, "607", triaged=False, with_agent=False, proposal=False)
    noncore_triaged = _extra_fit(conn, pol, "608", triaged=True, with_agent=False, proposal=True)
    paid = _allow(conn, pol, "609")
    unknown = _allow(conn, pol, "610")
    inaccessible = _allow(conn, pol, "611")
    no_proposal = _allow(conn, pol, "612", proposal=False)
    answered = _allow(conn, pol, "613")
    lost_answer = _allow(conn, pol, "614")
    in_progress = _allow(conn, pol, "615")
    reconcile_case = _allow(conn, pol, "616")
    failed_ok = _allow(conn, pol, "617")
    draft_ok = _allow(conn, pol, "618")

    # manual overrides come last, so no later assessment refreshes them back
    conn.execute("UPDATE listing SET state = 'closed' WHERE id = ?", (closed,))
    conn.execute("UPDATE listing SET state = 'expired' WHERE id = ?", (expired,))
    conn.execute("UPDATE listing SET review_state = 'skipped' WHERE id = ?", (skipped,))
    conn.execute("UPDATE listing SET policy_version = '2026-12-30' WHERE id = ?", (stale,))
    conn.execute("UPDATE listing SET sendability = 'paid' WHERE id = ?", (paid,))
    conn.execute("UPDATE listing SET sendability = 'unknown' WHERE id = ?", (unknown,))
    conn.execute("UPDATE listing SET sendability = 'inaccessible' WHERE id = ?", (inaccessible,))

    # response shapes on otherwise eligible listings
    service.add_response(conn, answered, status="sent")
    service.add_response(conn, lost_answer, status="lost")
    service.add_response(conn, in_progress, status="sending")
    service.add_response(conn, reconcile_case, status="sending")
    conn.execute("UPDATE response SET reconcile_required = 1 WHERE listing_id = ?",
                 (reconcile_case,))
    service.add_response(conn, failed_ok, status="failed")
    service.add_response(conn, draft_ok, status="draft")

    # an unassessed listing: current policy version pinned, no assessment row at all
    no_assessment = _listing(conn, "619", "Нужен парсер на Python")
    conn.execute("UPDATE listing SET policy_version = ? WHERE id = ?",
                 (pol.version, no_assessment))

    cases = [
        (closed, "listing_closed"),
        (expired, "listing_closed"),
        (skipped, "listing_skipped"),
        (stale, "policy_version_stale"),
        (no_assessment, "no_assessment"),
        (ambiguous, "decision:ambiguous"),
        (noncore_new, "review_required"),
        (noncore_triaged, "acceptance_template_required"),
        (paid, "paid_responses_forbidden"),
        (unknown, "sendability_unknown"),
        (inaccessible, "sendability_inaccessible"),
        (no_proposal, "no_proposal"),
        (answered, "already_responded"),
        (lost_answer, "already_responded"),
        (in_progress, "send_in_progress"),
        (reconcile_case, "reconcile_required"),
    ]
    for lid, reason in cases:
        verdict = executor.evaluate_send(conn, lid, pol)
        assert reason in verdict["reasons"], (lid, reason, verdict["reasons"])
        assert verdict["eligible"] is False, reason

    # failed/draft responses do not block a resend
    for lid in (failed_ok, draft_ok):
        verdict = executor.evaluate_send(conn, lid, pol)
        assert verdict["eligible"] is True and verdict["reasons"] == []

    assert executor.evaluate_send(conn, allow, pol)["eligible"] is True


def test_evaluate_send_quota_and_execute_policy(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    xpol = _execute_policy(tmp_path)
    lid = _allow(conn, pol, "510")
    paid_lid = _allow(conn, pol, "511")
    conn.execute("UPDATE listing SET sendability = 'paid' WHERE id = ?", (paid_lid,))

    # two execute-mode offers sent today (a yesterday one must not count)
    today = _ts(_now())
    yesterday = _ts(_now() - timedelta(days=1))
    for external_id, sent_at in (("901", today), ("902", today), ("903", yesterday)):
        other = _listing(conn, external_id)
        conn.execute(
            "INSERT INTO response (listing_id, status, send_mode, sent_at, created_at,"
            " updated_at) VALUES (?, 'sent', 'execute', ?, ?, ?)",
            (other, sent_at, sent_at, sent_at))

    result = executor.evaluate_send(conn, lid, pol)
    assert result["quota_used_today"] == 2
    assert result["quota_left"] == 0
    assert result["auto_send_allowed"] is False
    assert "quota_exhausted" in result["auto_send_reasons"]

    # an execute policy alone does not help while the quota is spent
    still_blocked = executor.evaluate_send(conn, lid, xpol)
    assert still_blocked["auto_send_allowed"] is False
    assert "quota_exhausted" in still_blocked["auto_send_reasons"]

    # a paid channel reports its own auto-send reason under an execute policy
    paid = executor.evaluate_send(conn, paid_lid, xpol)
    assert paid["auto_send_allowed"] is False
    assert "sendability_paid" in paid["auto_send_reasons"]

    # with the quota free again the execute policy allows the send
    conn.execute("DELETE FROM response WHERE send_mode = 'execute'")
    ok = executor.evaluate_send(conn, lid, xpol)
    assert ok["auto_send_allowed"] is True
    assert ok["auto_send_reasons"] == []
    assert ok["quota_used_today"] == 0
    assert ok["quota_left"] == pol.rules["max_auto_per_day"]


# --- prepare / begin / mark_sent -------------------------------------------------


def test_prepare_begin_mark_sent_flow(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    lid = _allow(conn, pol, "520")
    now = datetime(2027, 1, 8, 12, 0, tzinfo=UTC)

    packet = executor.prepare_send(conn, lid, pol, now=now)
    assert set(packet) == PREPARE_KEYS
    assert (packet["status"], packet["send_mode"], packet["listing_id"]) == (
        "ready", "assist", lid)
    assert re.fullmatch(r"[0-9a-f]{32}", packet["send_key"])
    assert packet["text"] == "Возьмусь: Нужен парсер на Python"
    assert (packet["price"], packet["currency"], packet["proposal_version"]) == (
        5000, "RUB", 1)
    rid = packet["response_id"]
    row = conn.execute("SELECT * FROM response WHERE id = ?", (rid,)).fetchone()
    assert (row["status"], row["send_key"], row["send_mode"], row["proposal_id"]) == (
        "ready", packet["send_key"], "assist", packet["proposal_id"])
    ready_event = conn.execute(
        "SELECT * FROM event WHERE dedupe_key = ?",
        (f"response:{rid}:ready:{packet['send_key']}",)).fetchone()
    assert ready_event is not None
    assert (ready_event["entity_type"], ready_event["type"]) == ("response", "status_changed")
    assert json.loads(ready_event["data"]).get("phase") == "ready"
    events_after_prepare = conn.execute("SELECT COUNT(*) FROM event").fetchone()[0]

    # a ready response cannot jump straight to sent
    with pytest.raises(executor.SendConflict):
        executor.mark_sent(conn, lid, packet["send_key"], receipt="rcpt-x",
                           policy=pol, now=now)

    # re-preparing the same proposal is idempotent: same key, no new events
    again = executor.prepare_send(conn, lid, pol, now=now)
    assert (again["send_key"], again["response_id"]) == (packet["send_key"], rid)
    assert conn.execute("SELECT COUNT(*) FROM event").fetchone()[0] == events_after_prepare

    # assist policy refuses execute mode; a proposal-less listing is blocked
    with pytest.raises(executor.SendBlocked):
        executor.prepare_send(conn, lid, pol, mode="execute", now=now)
    bare = _allow(conn, pol, "521", proposal=False)
    with pytest.raises(executor.SendBlocked):
        executor.prepare_send(conn, bare, pol, now=now)

    # a foreign send key is rejected
    with pytest.raises(executor.SendConflict):
        executor.begin_send(conn, lid, "0" * 32, pol, now=now)

    begun = executor.begin_send(conn, lid, packet["send_key"], pol, now=now)
    assert set(begun) == PREPARE_KEYS
    assert (begun["status"], begun["send_key"]) == ("sending", packet["send_key"])
    row = conn.execute("SELECT * FROM response WHERE id = ?", (rid,)).fetchone()
    assert (row["status"], row["last_attempt_at"]) == ("sending", _ts(now))
    phases = _response_phases(conn, rid)
    assert "ready" in phases and "sending" in phases

    # once sending, the verdict flips to send_in_progress
    verdict = executor.evaluate_send(conn, lid, pol)
    assert verdict["eligible"] is False
    assert "send_in_progress" in verdict["reasons"]

    # an empty receipt never leaves the store
    with pytest.raises(executor.ValidationError):
        executor.mark_sent(conn, lid, packet["send_key"], receipt="", policy=pol, now=now)

    sent = executor.mark_sent(conn, lid, packet["send_key"], receipt="rcpt-1",
                              policy=pol, now=now)
    assert set(sent) == MARK_SENT_KEYS
    assert (sent["listing_id"], sent["response_id"], sent["status"]) == (lid, rid, "sent")
    assert (sent["receipt"], sent["sent_at"], sent["send_key"]) == (
        "rcpt-1", _ts(now), packet["send_key"])
    assert sent["followup_id"] is not None and sent["alert_queued"]
    row = conn.execute("SELECT * FROM response WHERE id = ?", (rid,)).fetchone()
    assert (row["status"], row["sent_at"], row["receipt"], row["reconcile_required"]) == (
        "sent", _ts(now), "rcpt-1", 0)
    ev = conn.execute(
        "SELECT * FROM event WHERE dedupe_key = ?",
        (f"response:{rid}:sent:{packet['send_key']}",)).fetchone()
    assert (ev["entity_type"], ev["entity_id"], ev["type"], ev["actor"]) == (
        "response", rid, "sent", "executor")
    assert {"send_key", "receipt", "channel", "send_mode", "proposal_id"} <= set(
        json.loads(ev["data"]))
    fu = conn.execute("SELECT * FROM followup WHERE id = ?",
                      (sent["followup_id"],)).fetchone()
    assert (fu["response_id"], fu["status"], fu["kind"], fu["attempt_no"], fu["due_at"]) == (
        rid, "open", "exchange", 1, "2027-01-09T08:00:00Z")  # now + 20h
    alert = conn.execute("SELECT * FROM alert_outbox WHERE alert_key = ?",
                         (f"sent:{lid}:{packet['send_key']}",)).fetchone()
    assert alert is not None and alert["status"] == "pending"

    # marking the same key again returns the same result and writes nothing new
    counts = _table_counts(conn)
    repeat = executor.mark_sent(conn, lid, packet["send_key"], receipt="rcpt-1",
                                policy=pol, now=now)
    assert (repeat["send_key"], repeat["status"], repeat["sent_at"],
            repeat["followup_id"]) == (packet["send_key"], "sent", _ts(now),
                                       sent["followup_id"])
    assert _table_counts(conn) == counts

    # a sent response cannot be begun again
    with pytest.raises(executor.SendConflict):
        executor.begin_send(conn, lid, packet["send_key"], pol, now=now)


def test_mark_sent_schedules_hh_followup_on_working_days(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    lid = _allow(conn, pol, "530", source="hh")
    friday = datetime(2027, 1, 1, 10, 0, tzinfo=UTC)

    packet = executor.prepare_send(conn, lid, pol, now=friday)
    executor.begin_send(conn, lid, packet["send_key"], pol, now=friday)
    sent = executor.mark_sent(conn, lid, packet["send_key"], receipt="rcpt-hh",
                              policy=pol, now=friday)
    fu = conn.execute("SELECT * FROM followup WHERE id = ?",
                      (sent["followup_id"],)).fetchone()
    assert fu["kind"] == "hh"
    # Friday + 2 working days: Monday counts as one, Tuesday as the second
    assert fu["due_at"] == "2027-01-05T10:00:00Z"


def test_begin_send_guards_execute_mode_and_reevaluation(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    xpol = _execute_policy(tmp_path)
    now = datetime(2027, 1, 8, 12, 0, tzinfo=UTC)

    # an execute-mode response cannot be begun while the policy is back in assist
    lid = _allow(conn, pol, "535")
    packet = executor.prepare_send(conn, lid, xpol, mode="execute", now=now)
    assert packet["send_mode"] == "execute"
    with pytest.raises(executor.SendBlocked):
        executor.begin_send(conn, lid, packet["send_key"], pol, now=now)
    assert executor.begin_send(
        conn, lid, packet["send_key"], xpol, now=now)["status"] == "sending"

    # begin re-evaluates: a listing closed after prepare is blocked
    closed = _allow(conn, pol, "536")
    key = executor.prepare_send(conn, closed, pol, now=now)["send_key"]
    conn.execute("UPDATE listing SET state = 'closed' WHERE id = ?", (closed,))
    with pytest.raises(executor.SendBlocked):
        executor.begin_send(conn, closed, key, pol, now=now)


# --- mark_failed / mark_unknown / reconcile / stale ------------------------------


def test_mark_failed_allows_a_fresh_attempt(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    now = datetime(2027, 1, 8, 12, 0, tzinfo=UTC)
    lid = _allow(conn, pol, "540")
    first = executor.prepare_send(conn, lid, pol, now=now)
    executor.begin_send(conn, lid, first["send_key"], pol, now=now)
    events = conn.execute("SELECT COUNT(*) FROM event").fetchone()[0]

    executor.mark_failed(conn, lid, first["send_key"], reason="канал недоступен", now=now)
    row = conn.execute("SELECT * FROM response WHERE listing_id = ?", (lid,)).fetchone()
    assert (row["status"], row["note"], row["reconcile_required"]) == (
        "failed", "канал недоступен", 0)
    assert conn.execute("SELECT COUNT(*) FROM event").fetchone()[0] > events

    # the next prepare starts over: a new key on the same ready response
    second = executor.prepare_send(conn, lid, pol, now=now)
    assert second["send_key"] != first["send_key"]
    assert second["response_id"] == first["response_id"]
    row = conn.execute("SELECT * FROM response WHERE listing_id = ?", (lid,)).fetchone()
    assert (row["status"], row["send_key"]) == ("ready", second["send_key"])

    # the dead key cannot be failed again
    with pytest.raises(executor.SendConflict):
        executor.mark_failed(conn, lid, first["send_key"], reason="ещё раз", now=now)


def test_mark_unknown_flags_reconciliation_and_lists_stale(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    now = datetime(2027, 1, 8, 12, 0, tzinfo=UTC)
    lid = _allow(conn, pol, "546")
    key = executor.prepare_send(conn, lid, pol, now=now)["send_key"]
    executor.begin_send(conn, lid, key, pol, now=now)

    executor.mark_unknown(conn, lid, key, reason="исход неизвестен", now=now)
    row = conn.execute("SELECT * FROM response WHERE listing_id = ?", (lid,)).fetchone()
    assert (row["status"], row["reconcile_required"], row["note"]) == (
        "sending", 1, "исход неизвестен")
    assert "reconcile_needed" in _response_phases(conn, row["id"])

    verdict = executor.evaluate_send(conn, lid, pol)
    assert {"send_in_progress", "reconcile_required"} <= set(verdict["reasons"])

    # a sending response is never re-begun
    with pytest.raises(executor.SendConflict):
        executor.begin_send(conn, lid, key, pol, now=now)

    # stale picks up the reconcile flag, an aged attempt and a NULL attempt alike
    old_lid = _allow(conn, pol, "547")
    old_key = executor.prepare_send(conn, old_lid, pol, now=now)["send_key"]
    executor.begin_send(conn, old_lid, old_key, pol, now=now)
    conn.execute(
        "UPDATE response SET last_attempt_at = ?, reconcile_required = 0"
        " WHERE send_key = ?", (_ts(now - timedelta(hours=2)), old_key))
    fresh_lid = _allow(conn, pol, "548")
    fresh_key = executor.prepare_send(conn, fresh_lid, pol, now=now)["send_key"]
    executor.begin_send(conn, fresh_lid, fresh_key, pol, now=now)
    null_lid = _listing(conn, "549", "Нужен парсер на Python")
    conn.execute(
        "INSERT INTO response (listing_id, status, created_at, updated_at)"
        " VALUES (?, 'sending', ?, ?)", (null_lid, _ts(now), _ts(now)))

    stale = executor.list_stale_sends(conn, pol, now=now)
    assert {item["listing_id"] for item in stale} == {lid, old_lid, null_lid}
    for field in ("listing_id", "response_id", "source", "external_id", "title", "url",
                  "send_key", "last_attempt_at", "reconcile_required", "note", "sent_at"):
        assert field in stale[0], field


def test_reconcile_send_sent_failed_and_errors(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    now = datetime(2027, 1, 8, 12, 0, tzinfo=UTC)

    sent_lid = _allow(conn, pol, "551")
    key_s = executor.prepare_send(conn, sent_lid, pol, now=now)["send_key"]
    executor.begin_send(conn, sent_lid, key_s, pol, now=now)
    reconciled = executor.reconcile_send(conn, sent_lid, "sent", receipt="rcpt-rec",
                                         policy=pol, now=now)
    assert reconciled["status"] == "sent"
    row = conn.execute("SELECT * FROM response WHERE listing_id = ?", (sent_lid,)).fetchone()
    assert (row["status"], row["receipt"], row["reconcile_required"]) == (
        "sent", "rcpt-rec", 0)
    assert conn.execute("SELECT COUNT(*) FROM followup WHERE response_id = ?",
                        (row["id"],)).fetchone()[0] == 1

    # a 'sent' resolution without a receipt still leaves a traceable one
    default_lid = _allow(conn, pol, "552")
    key_d = executor.prepare_send(conn, default_lid, pol, now=now)["send_key"]
    executor.begin_send(conn, default_lid, key_d, pol, now=now)
    executor.reconcile_send(conn, default_lid, "sent", policy=pol, now=now)
    row = conn.execute("SELECT * FROM response WHERE listing_id = ?",
                       (default_lid,)).fetchone()
    assert (row["status"], row["receipt"]) == ("sent", "reconciled: sent")

    failed_lid = _allow(conn, pol, "553")
    key_f = executor.prepare_send(conn, failed_lid, pol, now=now)["send_key"]
    executor.begin_send(conn, failed_lid, key_f, pol, now=now)
    executor.reconcile_send(conn, failed_lid, "failed", policy=pol, now=now)
    row = conn.execute("SELECT * FROM response WHERE listing_id = ?",
                       (failed_lid,)).fetchone()
    assert (row["status"], row["note"], row["reconcile_required"]) == (
        "failed", "reconciled: not sent", 0)

    # only sending responses reconcile; the resolution itself is validated first
    stuck_lid = _allow(conn, pol, "554")
    key_u = executor.prepare_send(conn, stuck_lid, pol, now=now)["send_key"]
    executor.begin_send(conn, stuck_lid, key_u, pol, now=now)
    with pytest.raises(executor.ValidationError):
        executor.reconcile_send(conn, stuck_lid, "bogus", policy=pol, now=now)
    with pytest.raises(executor.SendConflict):
        executor.reconcile_send(conn, sent_lid, "failed", policy=pol, now=now)
    with pytest.raises(executor.SendConflict):
        executor.reconcile_send(conn, failed_lid, "sent", policy=pol, now=now)
    with pytest.raises(executor.SendConflict):
        executor.mark_failed(conn, sent_lid, key_s, reason="уже отправлено", now=now)


# --- auto_send_tick --------------------------------------------------------------


def test_auto_send_tick_dry_run_changes_nothing(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    ids = [_allow(conn, pol, f"55{i}") for i in (1, 2, 3)]
    before = _table_counts(conn)

    result = executor.auto_send_tick(conn, pol, execute=False)
    assert set(result) == TICK_KEYS
    assert (result["mode"], result["execute"]) == ("assist", False)
    assert set(ids) <= _planned_ids(result)
    assert _sent_count(result) == 0
    assert _table_counts(conn) == before  # no response, event, followup or alert


def test_auto_send_tick_execute_mode_guards(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    xpol = _execute_policy(tmp_path)
    _allow(conn, pol, "560")

    # execute stays blocked while the policy lives in assist mode
    with pytest.raises(executor.SendBlocked):
        executor.auto_send_tick(conn, pol, execute=True, executor=lambda packet: "rcpt")
    # and an execute policy still needs an executor
    with pytest.raises(executor.ValidationError):
        executor.auto_send_tick(conn, xpol, execute=True, executor=None)


def test_auto_send_tick_sends_up_to_the_daily_quota(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    xpol = _execute_policy(tmp_path)
    ids = [_allow(conn, pol, f"57{i}") for i in (1, 2, 3)]
    extra = _extra_fit(conn, pol, "574")
    paid = _allow(conn, pol, "575")
    unknown = _allow(conn, pol, "576")
    # sendability overrides come last: assess_all refreshes them from the policy
    conn.execute("UPDATE listing SET sendability = 'paid' WHERE id = ?", (paid,))
    conn.execute("UPDATE listing SET sendability = 'unknown' WHERE id = ?", (unknown,))

    packets = []

    def fake(packet):
        packets.append(packet)
        return f"rcpt-{len(packets)}"

    result = executor.auto_send_tick(conn, xpol, execute=True, executor=fake)
    assert _sent_count(result) == 2  # max_auto_per_day
    assert len(packets) == 2
    assert (result["quota_used_today"], result["quota_left"]) == (2, 0)
    assert "quota_exhausted" in _skip_codes(result)
    for i, packet in enumerate(packets, start=1):
        row = conn.execute("SELECT * FROM response WHERE send_key = ?",
                           (packet["send_key"],)).fetchone()
        assert (row["status"], row["send_mode"], row["receipt"]) == (
            "sent", "execute", f"rcpt-{i}")
        assert conn.execute(
            "SELECT COUNT(*) FROM followup WHERE response_id = ?",
            (row["id"],)).fetchone()[0] == 1
        assert conn.execute(
            "SELECT 1 FROM alert_outbox WHERE alert_key = ?",
            (f"sent:{packet['listing_id']}:{packet['send_key']}",)).fetchone() is not None
    sent_ids = {packet["listing_id"] for packet in packets}
    assert sent_ids <= set(ids)
    # the quota-blocked listing, the extra-fit order and the blocked channels stay put
    for lid in (set(ids) - sent_ids) | {extra, paid, unknown}:
        assert conn.execute(
            "SELECT COUNT(*) FROM response WHERE listing_id = ?", (lid,)).fetchone()[0] == 0

    # a second tick finds nothing new to send
    packets.clear()
    again = executor.auto_send_tick(conn, xpol, execute=True, executor=fake)
    assert _sent_count(again) == 0 and packets == []
    assert "quota_exhausted" in _skip_codes(again)
    assert conn.execute("SELECT COUNT(*) FROM response").fetchone()[0] == 2


def test_auto_send_tick_survives_executor_errors(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    xpol = _execute_policy(tmp_path)
    _allow(conn, pol, "581")
    _allow(conn, pol, "582")
    packets = []

    def flaky(packet):
        packets.append(packet)
        if len(packets) == 1:
            raise RuntimeError("исполнитель упал")
        return {"receipt": "rcpt-dict"}  # dict receipts are accepted too

    result = executor.auto_send_tick(conn, xpol, execute=True, executor=flaky)
    assert _sent_count(result) == 1
    assert "executor_error" in _skip_codes(result)
    stuck = conn.execute("SELECT * FROM response WHERE status = 'sending'").fetchone()
    assert stuck is not None
    assert stuck["reconcile_required"] == 1 and stuck["note"]
    done = conn.execute("SELECT * FROM response WHERE status = 'sent'").fetchone()
    assert (done["send_mode"], done["receipt"]) == ("execute", "rcpt-dict")

    # the unknown listing is left alone on the next tick
    packets.clear()
    again = executor.auto_send_tick(conn, xpol, execute=True, executor=flaky)
    assert _sent_count(again) == 0 and packets == []
    still = conn.execute("SELECT * FROM response WHERE status = 'sending'").fetchone()
    assert (still["id"], still["note"], still["reconcile_required"]) == (
        stuck["id"], stuck["note"], stuck["reconcile_required"])


def test_auto_send_tick_empty_receipt_marks_unknown(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    xpol = _execute_policy(tmp_path)
    lid = _allow(conn, pol, "585")

    result = executor.auto_send_tick(conn, xpol, execute=True, executor=lambda packet: "")
    assert _sent_count(result) == 0
    assert "executor_error" in _skip_codes(result)
    row = conn.execute("SELECT * FROM response WHERE listing_id = ?", (lid,)).fetchone()
    assert (row["status"], row["reconcile_required"]) == ("sending", 1)


# --- subprocess_executor ---------------------------------------------------------


def test_subprocess_executor_runs_command_with_packet_stdin(tmp_path):
    ok = tmp_path / "echo_receipt.py"
    ok.write_text(
        "import json, sys\n"
        "packet = json.load(sys.stdin)\n"
        "print(json.dumps({'receipt': 'rcpt-' + packet['send_key'][:6]}))\n",
        encoding="utf-8")
    send = executor.subprocess_executor(f'"{sys.executable}" "{ok}"', timeout=60)
    assert send({"send_key": "abcdef0123456789", "listing_id": 1}) == "rcpt-abcdef"

    # a plain string on stdout is the receipt as well
    plain = tmp_path / "plain.py"
    plain.write_text("print('plain-receipt')\n", encoding="utf-8")
    plain_send = executor.subprocess_executor(f'"{sys.executable}" "{plain}"', timeout=60)
    assert plain_send({"send_key": "x"}) == "plain-receipt"

    # a failing command and an empty output are both runtime errors
    broken = tmp_path / "broken.py"
    broken.write_text("import sys\nsys.exit(3)\n", encoding="utf-8")
    broken_send = executor.subprocess_executor(f'"{sys.executable}" "{broken}"', timeout=60)
    with pytest.raises(RuntimeError):
        broken_send({"send_key": "x"})
    empty = tmp_path / "empty.py"
    empty.write_text("pass\n", encoding="utf-8")
    empty_send = executor.subprocess_executor(f'"{sys.executable}" "{empty}"', timeout=60)
    with pytest.raises(RuntimeError):
        empty_send({"send_key": "x"})
