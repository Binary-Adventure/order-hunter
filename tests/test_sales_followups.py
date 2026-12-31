"""Offline contract tests for Sales OS MVP-3 part B (MA-087): alerts,
follow-ups, reply/outcome bookkeeping, metrics and the new CLI subcommands.

Everything runs on tmp_path databases and self-written fixtures: no real
data/, _tools path or network call is ever touched (the telegram sender is
exercised through a monkeypatched urlopen). The tests pin the agreed MVP-3
part-B contract and rely on the parallel part-A slice (migration 004,
policy.automation, sales_os.executor), so they fail loudly until that code
lands, exactly like the MVP-2 contract tests did.
"""

import json
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sales_os import alerts, cli, db, followups, policy, queries, service

POLICY_PATH = Path(__file__).parents[1] / "policies" / "sales-2026-12-31.toml"


def _db(tmp_path):
    conn = db.connect(str(tmp_path / "mvp3.db"))
    db.apply_migrations(conn)
    return conn


def _policy():
    return policy.load_policy(str(POLICY_PATH))


def _listing(conn, external_id, title="Нужен парсер на Python", source="kwork"):
    url = (f"https://kwork.ru/projects/{external_id}/view" if source == "kwork"
           else f"https://example.com/{source}/{external_id}")
    lid, _ = service.get_or_create_listing(
        conn, source=source, external_id=external_id, url=url,
        title=title, text="описание заказа")
    return lid


def _sent_response(conn, lid, sent_at, channel="kwork"):
    """A listing with a sent response, the state every follow-up starts from."""
    rid = service.add_response(conn, lid, channel=channel, status="sent", sent_at=sent_at)
    service.record_event(conn, "response", rid, "sent", sent_at, actor="operator",
                         dedupe_key=f"response:{rid}:sent")
    return rid


# --- contract surface -----------------------------------------------------------


def test_contract_constants_and_validation():
    assert alerts.DEFAULT_CHAT_ID == "-5597335125"
    assert issubclass(followups.FollowupError, ValueError)
    assert followups.OUTCOMES == ("qualified", "won", "lost")


def test_add_working_days_skips_weekends():
    thu = datetime(2026, 12, 31, 10, 30, tzinfo=UTC)  # a Thursday
    assert followups.add_working_days(thu, 0) == thu
    assert followups.add_working_days(thu, 1) == datetime(2027, 1, 1, 10, 30, tzinfo=UTC)
    # Fri counts, Sat and Sun do not, so +2 lands on Monday
    out = followups.add_working_days(thu, 2)
    assert (out.weekday(), out.hour, out.minute) == (0, 10, 30)
    assert out.date() == datetime(2027, 1, 4).date()


# --- alerts ---------------------------------------------------------------------


def test_enqueue_alert_chat_defaults_and_dedupe(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    assert pol.automation.alert_chat_id == alerts.DEFAULT_CHAT_ID

    first = alerts.enqueue_alert(conn, "k1", "первое", policy=pol)
    assert isinstance(first, int)
    assert alerts.enqueue_alert(conn, "k1", "другой текст", policy=pol) is None
    row = alerts.pending_alerts(conn)[0]
    assert row["alert_key"] == "k1" and row["status"] == "pending"
    assert row["chat_id"] == pol.automation.alert_chat_id
    assert row["attempts"] == 0 and row["last_error"] is None

    assert alerts.enqueue_alert(conn, "k2", "второе") is not None  # no policy: default chat
    assert alerts.pending_alerts(conn)[1]["chat_id"] == alerts.DEFAULT_CHAT_ID

    with pytest.raises(ValueError):
        alerts.enqueue_alert(conn, "", "текст")
    with pytest.raises(ValueError):
        alerts.enqueue_alert(conn, "k3", "   ")
    with pytest.raises(ValueError):
        alerts.pending_alerts(conn, limit=0)


def test_deliver_alerts_dry_run_and_attempts(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    alerts.enqueue_alert(conn, "a1", "первое", policy=pol)
    alerts.enqueue_alert(conn, "a2", "второе", policy=pol)

    dry = alerts.deliver_alerts(conn)
    assert dry == {"dry_run": True, "items": alerts.pending_alerts(conn),
                   "sent": 0, "failed": 0}
    assert conn.execute(
        "SELECT COUNT(*) FROM alert_outbox WHERE status = 'pending'").fetchone()[0] == 2

    def sender(chat_id, text):
        if text == "второе":
            raise RuntimeError("сеть отвалилась")

    out = alerts.deliver_alerts(conn, sender=sender)
    assert out["dry_run"] is False and out["sent"] == 1 and out["failed"] == 1
    rows = {row["alert_key"]: row for row in conn.execute("SELECT * FROM alert_outbox")}
    assert rows["a1"]["status"] == "sent" and rows["a1"]["delivered_at"]
    assert rows["a1"]["attempts"] == 1 and rows["a1"]["last_error"] is None
    assert rows["a2"]["status"] == "pending" and rows["a2"]["attempts"] == 1
    assert "сеть отвалилась" in rows["a2"]["last_error"]

    # two more failures fail the alert for good (attempt 3 of 3)
    alerts.deliver_alerts(conn, sender=sender)
    alerts.deliver_alerts(conn, sender=sender)
    row = conn.execute("SELECT * FROM alert_outbox WHERE alert_key = 'a2'").fetchone()
    assert row["status"] == "failed" and row["attempts"] == 3


class _FakeResponse:
    def __init__(self, body):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps(self._body).encode("utf-8")


def test_telegram_sender_token_and_errors(monkeypatch):
    monkeypatch.delenv("BOT_TOKEN", raising=False)

    def boom(request, timeout=15):
        raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", None, None)

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    send = alerts.telegram_sender()  # no token anywhere: fails before any request
    with pytest.raises(RuntimeError, match="BOT_TOKEN"):
        send("-1", "текст")

    send = alerts.telegram_sender("secret-token")
    with pytest.raises(RuntimeError, match="403") as exc:
        send("-1", "текст")  # an HTTP failure carries the code, never the token
    assert "secret-token" not in str(exc.value)


def test_telegram_sender_posts_and_from_env(monkeypatch):
    seen = {}

    def fake_urlopen(request, timeout=15):
        seen["url"] = request.full_url
        seen["data"] = json.loads(request.data.decode("utf-8"))
        return _FakeResponse({"ok": True})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    send = alerts.telegram_sender("secret-token")
    send("-5597335125", "привет")  # a confirmed send returns None
    assert seen["url"] == "https://api.telegram.org/botsecret-token/sendMessage"
    assert seen["data"] == {"chat_id": "-5597335125", "text": "привет"}

    monkeypatch.setenv("BOT_TOKEN", "env-token")
    send = alerts.telegram_sender_from_env()
    send("-1", "текст")  # the env token was picked up, no missing-token error
    assert seen["data"]["chat_id"] == "-1"


# --- follow-up scheduling -------------------------------------------------------


def test_schedule_followup_kinds_and_open_dedupe(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    sent_at = "2026-12-31T10:00:00Z"
    lid = _listing(conn, "301")
    rid = _sent_response(conn, lid, sent_at)

    first = followups.schedule_followup(conn, rid, lid, sent_at, source="kwork",
                                        policy=pol)
    assert first["kind"] == "exchange" and first["status"] == "open"
    assert first["attempt_no"] == 1 and first["sent_at"] is None
    assert first["due_at"] == "2027-01-01T06:00:00Z"  # sent_at + 20h
    # an open follow-up is returned as is, nothing new is scheduled
    again = followups.schedule_followup(conn, rid, lid, sent_at, source="kwork",
                                        policy=pol)
    assert again["id"] == first["id"]
    assert conn.execute("SELECT COUNT(*) FROM followup").fetchone()[0] == 1

    # hh counts working days: Thursday + 2 lands on Monday
    lid_hh = _listing(conn, "302", source="hh")
    rid_hh = _sent_response(conn, lid_hh, sent_at, channel="hh")
    hh = followups.schedule_followup(conn, rid_hh, lid_hh, sent_at, source="hh",
                                     policy=pol)
    assert hh["kind"] == "hh" and hh["due_at"] == "2027-01-04T10:00:00Z"
    event = conn.execute("SELECT * FROM event WHERE dedupe_key = ?",
                         (f"followup:{hh['id']}:scheduled",)).fetchone()
    assert event is not None and event["actor"] == "executor"
    assert json.loads(event["data"])["attempt_no"] == 1

    with pytest.raises(ValueError):
        followups.schedule_followup(conn, rid_hh, lid_hh, None, source="hh", policy=pol)
    with pytest.raises(ValueError):
        followups.due_followups(conn, limit=-1)


def test_due_followups_and_scheduler(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    sent_at = "2026-12-01T10:00:00Z"
    lid = _listing(conn, "401")
    rid = _sent_response(conn, lid, sent_at)
    followups.schedule_followup(conn, rid, lid, sent_at, source="kwork", policy=pol)

    assert followups.due_followups(conn, now=datetime(2026, 12, 2, tzinfo=UTC)) == []
    due = followups.due_followups(conn, now="2026-12-02T06:00:01Z")
    assert len(due) == 1
    assert set(due[0]) == {"followup_id", "listing_id", "response_id", "due_at",
                           "kind", "attempt_no", "source", "external_id", "url",
                           "title", "channel", "sent_at", "status"}
    assert due[0]["due_at"] == "2026-12-02T06:00:00Z"
    assert due[0]["source"] == "kwork" and due[0]["channel"] == "kwork"
    assert due[0]["title"] == "Нужен парсер на Python"

    run = followups.run_followup_scheduler(conn, pol, limit=10)
    assert run["due"] == 1 and run["queued"] == 1
    alert = conn.execute(
        "SELECT * FROM alert_outbox WHERE alert_key = ?",
        (f"followup:{due[0]['followup_id']}:{due[0]['due_at']}",)).fetchone()
    assert alert is not None and "Follow-up #1" in alert["text"]
    assert alert["chat_id"] == pol.automation.alert_chat_id
    # a re-run enqueues nothing new (the alert_key dedupe holds)
    rerun = followups.run_followup_scheduler(conn, pol, limit=10)
    assert rerun["due"] == 1 and rerun["queued"] == 0


def test_mark_followup_sent_chains_until_max(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    lid = _listing(conn, "501")
    rid = _sent_response(conn, lid, "2026-12-01T10:00:00Z")
    first = followups.schedule_followup(conn, rid, lid, "2026-12-01T10:00:00Z",
                                        source="kwork", policy=pol)
    now = "2026-12-02T07:00:00Z"

    done = followups.mark_followup_sent(conn, first["id"], policy=pol, now=now)
    assert done["followup_id"] == first["id"] and done["status"] == "done"
    assert done["closed"] is False and isinstance(done["next_followup_id"], int)
    rows = conn.execute("SELECT * FROM followup ORDER BY id").fetchall()
    assert rows[0]["status"] == "done" and rows[0]["sent_at"] == now
    assert rows[1]["status"] == "open" and rows[1]["attempt_no"] == 2
    assert rows[1]["due_at"] == "2026-12-03T03:00:00Z"  # chained from `now`
    assert conn.execute(
        "SELECT COUNT(*) FROM event WHERE dedupe_key = ?",
        (f"followup:{first['id']}:sent",)).fetchone()[0] == 1

    # max_followups is 2: the second attempt closes the chain
    second = followups.mark_followup_sent(conn, done["next_followup_id"], policy=pol,
                                           now="2026-12-03T04:00:00Z")
    assert second["closed"] is True and second["next_followup_id"] is None
    assert conn.execute("SELECT COUNT(*) FROM followup").fetchone()[0] == 2
    with pytest.raises(followups.FollowupError):  # already done
        followups.mark_followup_sent(conn, done["next_followup_id"], policy=pol)
    with pytest.raises(followups.FollowupError):  # no such follow-up
        followups.mark_followup_sent(conn, 999999, policy=pol)


# --- replies and outcomes -------------------------------------------------------


def test_record_reply_cancels_and_alerts(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    lid = _listing(conn, "601")
    rid = _sent_response(conn, lid, "2026-12-01T10:00:00Z")
    fid = followups.schedule_followup(conn, rid, lid, "2026-12-01T10:00:00Z",
                                      source="kwork", policy=pol)["id"]

    out = followups.record_reply(conn, lid, note="написал в телегу", policy=pol)
    assert out["listing_id"] == lid and out["response_id"] == rid
    assert out["status"] == "replied" and out["followups_cancelled"] == 1
    assert isinstance(out["alert_id"], int)
    assert conn.execute("SELECT status FROM response WHERE id = ?",
                         (rid,)).fetchone()[0] == "replied"
    assert conn.execute("SELECT status, note FROM followup WHERE id = ?",
                        (fid,)).fetchone()[:2] == ("cancelled", "reply received")
    alert = conn.execute("SELECT * FROM alert_outbox WHERE id = ?",
                         (out["alert_id"],)).fetchone()
    assert alert["alert_key"] == f"reply:{rid}"
    assert "Ответ клиента" in alert["text"] and "написал в телегу" in alert["text"]
    assert conn.execute(
        "SELECT COUNT(*) FROM event WHERE type = 'replied' AND dedupe_key = ?",
        (f"response:{rid}:replied",)).fetchone()[0] == 1

    # a repeat call is idempotent: no new events, alerts or cancellations
    dup = followups.record_reply(conn, lid, note="ещё раз", policy=pol)
    assert dup == {"listing_id": lid, "response_id": rid, "status": "replied",
                   "followups_cancelled": 0, "alert_id": None, "duplicate": True}
    assert conn.execute("SELECT COUNT(*) FROM alert_outbox").fetchone()[0] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM event WHERE type = 'replied'").fetchone()[0] == 1

    # a response that was never sent cannot be replied to
    lid2 = _listing(conn, "602")
    service.add_response(conn, lid2, status="draft")
    with pytest.raises(followups.FollowupError):
        followups.record_reply(conn, lid2, policy=pol)
    with pytest.raises(followups.FollowupError):
        followups.record_reply(conn, 999999, policy=pol)


def test_record_outcome_transitions(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    lid = _listing(conn, "701")
    rid = _sent_response(conn, lid, "2026-12-01T10:00:00Z")
    fid = followups.schedule_followup(conn, rid, lid, "2026-12-01T10:00:00Z",
                                      source="kwork", policy=pol)["id"]

    with pytest.raises(followups.FollowupError):
        followups.record_outcome(conn, lid, "nope", policy=pol)

    out = followups.record_outcome(conn, lid, "qualified", note="диалог идёт",
                                   policy=pol)
    assert out["status"] == "qualified" and out["followups_cancelled"] == 1
    assert isinstance(out["alert_id"], int)
    assert "Итог qualified" in conn.execute(
        "SELECT text FROM alert_outbox WHERE id = ?",
        (out["alert_id"],)).fetchone()[0]

    # qualified may still become a final outcome
    won = followups.record_outcome(conn, lid, "won", note="взял заказ", policy=pol)
    assert won["status"] == "won" and won["followups_cancelled"] == 0
    dup = followups.record_outcome(conn, lid, "won", policy=pol)
    assert dup == {"listing_id": lid, "response_id": rid, "status": "won",
                   "followups_cancelled": 0, "alert_id": None, "duplicate": True}
    # won never flips to lost, nor back to a softer state
    with pytest.raises(followups.FollowupError):
        followups.record_outcome(conn, lid, "lost", policy=pol)
    with pytest.raises(followups.FollowupError):
        followups.record_outcome(conn, lid, "qualified", policy=pol)

    # an unsent response has no outcomes at all
    lid2 = _listing(conn, "702")
    service.add_response(conn, lid2, status="failed")
    for outcome in ("qualified", "won", "lost"):
        with pytest.raises(followups.FollowupError):
            followups.record_outcome(conn, lid2, outcome, policy=pol)
    with pytest.raises(followups.FollowupError):
        followups.record_outcome(conn, 999999, "won", policy=pol)
    # the cancelled follow-up is untouched by the outcome calls
    assert conn.execute("SELECT status FROM followup WHERE id = ?",
                        (fid,)).fetchone()[0] == "cancelled"


# --- metrics --------------------------------------------------------------------


def test_metrics_empty_db_and_validation(tmp_path):
    conn = _db(tmp_path)
    data = queries.metrics(conn)
    assert data["funnel"] == {"discovered": 0, "sent": 0, "replied": 0,
                              "qualified": 0, "won": 0, "lost": 0}
    assert data["conversion"] == {"sent": 0, "replied": 0, "qualified": 0, "won": 0,
                                  "reply_rate": 0.0, "win_rate": 0.0}
    assert data["latency_hours"] == {"published_to_sent_avg": None,
                                     "discovered_to_sent_avg": None, "samples": 0}
    assert data["sent_by_source"] == {} and data["sent_by_vertical"] == {}
    assert data["queues"] == {"detail_pending": 0, "triage_pending_jobs": 0,
                              "triage_pending_listings": 0, "draft_candidates": 0}
    assert data["responses_by_status"] == {} and data["skip_reasons"] == {}
    assert data["alerts"] == {"pending": 0, "sent": 0, "failed": 0}
    assert data["followups"] == {"open": 0, "due": 0, "done": 0, "cancelled": 0}
    today = datetime.now(UTC).date()
    assert len(data["daily"]) == 30 and data["daily"][0]["date"] == (
        today - timedelta(days=29)).isoformat()
    assert data["daily"][-1]["date"] == today.isoformat()
    assert data["daily"][0] == {"date": data["daily"][0]["date"], "discovered": 0,
                                "sent": 0, "replied": 0}

    for bad in (0, -3, True, "7", 2.5):
        with pytest.raises(ValueError):
            queries.metrics(conn, days=bad)


def test_metrics_counts_a_full_flow(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    sent_dt = datetime.now(UTC).replace(microsecond=0)
    sent_at = sent_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    published = (sent_dt - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    created = (sent_dt - timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
    lid = _listing(conn, "801")
    conn.execute(
        "UPDATE listing SET published_at = ?, created_at = ?, vertical = ?,"
        " policy_version = ? WHERE id = ?",
        (published, created, "python_automation", pol.version, lid))
    rid = _sent_response(conn, lid, sent_at)
    followups.schedule_followup(conn, rid, lid, sent_at, source="kwork", policy=pol)
    followups.record_reply(conn, lid, policy=pol)
    followups.record_outcome(conn, lid, "won", policy=pol)
    # a policy skip with a parseable reason, plus a broken one that is ignored;
    # the broken row needs its own listing (assessment is UNIQUE per listing+version)
    conn.execute(
        "INSERT INTO assessment (listing_id, policy_version, decision, reason_codes,"
        " source, created_at) VALUES (?, ?, 'skip', ?, 'policy', ?)",
        (lid, pol.version, json.dumps(["нет бюджета"]), db.utc_now()))
    lid_bad = _listing(conn, "809")
    conn.execute("UPDATE listing SET policy_version = ? WHERE id = ?",
                 (pol.version, lid_bad))
    conn.execute(
        "INSERT INTO assessment (listing_id, policy_version, decision, reason_codes,"
        " source, created_at) VALUES (?, ?, 'skip', 'not json', 'policy', ?)",
        (lid_bad, pol.version, db.utc_now()))
    # queue counters: one detail job, one pending triage job over two listings
    lid2 = _listing(conn, "802")
    service.request_detail(conn, lid2, reason="мало текста")
    now = db.utc_now()
    conn.execute(
        "INSERT INTO job (kind, payload, status, attempts, created_at, updated_at)"
        " VALUES ('triage', ?, 'pending', 0, ?, ?)",
        (json.dumps({"listing_ids": [lid, lid2], "policy_version": pol.version}),
         now, now))
    conn.commit()

    data = queries.metrics(conn)
    assert data["funnel"]["sent"] == 1 and data["funnel"]["replied"] == 1
    assert data["funnel"]["won"] == 1 and data["funnel"]["discovered"] == 0
    assert data["sent_by_source"] == {"kwork": 1}
    assert data["sent_by_vertical"] == {"python_automation": 1}
    assert data["conversion"]["reply_rate"] == 1.0
    assert data["conversion"]["win_rate"] == 1.0
    assert data["latency_hours"] == {"published_to_sent_avg": 2.0,
                                     "discovered_to_sent_avg": 4.0, "samples": 1}
    assert data["queues"]["detail_pending"] == 1
    assert data["queues"]["triage_pending_jobs"] == 1
    assert data["queues"]["triage_pending_listings"] == 2
    assert data["queues"]["draft_candidates"] == 0  # both fixtures have responses
    assert data["responses_by_status"] == {"won": 1}
    assert data["skip_reasons"] == {"нет бюджета": 1}
    assert data["alerts"]["pending"] == 2  # the reply and the outcome alert
    assert data["followups"] == {"open": 0, "due": 0, "done": 0, "cancelled": 1}
    today_row = next(item for item in data["daily"] if item["date"] == sent_at[:10])
    assert today_row["sent"] == 1 and today_row["replied"] == 1


# --- CLI ------------------------------------------------------------------------


def test_cli_followups_alerts_metrics_flow(tmp_path, capsys):
    db_path = str(tmp_path / "cli-mvp3.db")
    assert cli.main(["init", "--db", db_path, "--policy", str(POLICY_PATH)]) == 0
    capsys.readouterr()
    conn = db.connect(db_path)
    pol = _policy()
    lid = _listing(conn, "901")
    rid = _sent_response(conn, lid, "2026-12-01T10:00:00Z")
    first = followups.schedule_followup(conn, rid, lid, "2026-12-01T10:00:00Z",
                                         source="kwork", policy=pol)
    lid2 = _listing(conn, "902")
    rid2 = _sent_response(conn, lid2, "2026-12-01T10:00:00Z")
    second = followups.schedule_followup(conn, rid2, lid2, "2026-12-01T10:00:00Z",
                                         source="kwork", policy=pol)
    conn.commit()
    conn.close()

    # due list, plain and JSON
    assert cli.main(["followups", "--db", db_path]) == 0
    assert "kwork/901" in capsys.readouterr().out
    assert cli.main(["followups", "--db", db_path, "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert {row["followup_id"] for row in rows} == {first["id"], second["id"]}
    assert rows[0]["kind"] == "exchange" and rows[0]["status"] == "open"

    # the scheduler queues exactly one alert per follow-up, a re-run none
    assert cli.main(["followup-run", "--db", db_path, "--policy", str(POLICY_PATH),
                     "--json"]) == 0
    run = json.loads(capsys.readouterr().out)
    assert run["due"] == 2 and run["queued"] == 2
    assert cli.main(["followup-run", "--db", db_path, "--policy", str(POLICY_PATH),
                     "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["queued"] == 0

    # alerts list and a dry-run send: nothing is delivered or changed
    assert cli.main(["alerts", "--db", db_path, "--json"]) == 0
    pending = json.loads(capsys.readouterr().out)
    assert len(pending) == 2 and "Follow-up #1" in pending[0]["text"]
    assert cli.main(["alerts-send", "--db", db_path, "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is True and out["sent"] == 0 and len(out["items"]) == 2
    conn = db.connect(db_path)
    assert conn.execute(
        "SELECT COUNT(*) FROM alert_outbox WHERE status = 'pending'").fetchone()[0] == 2
    conn.close()

    # record-reply cancels the follow-up and enqueues the reply alert
    assert cli.main(["record-reply", "--db", db_path, "--listing-id", str(lid),
                     "--note", "клиент ответил", "--policy", str(POLICY_PATH),
                     "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "replied" and out["followups_cancelled"] == 1
    assert isinstance(out["alert_id"], int)
    assert cli.main(["record-reply", "--db", db_path, "--listing-id", str(lid),
                     "--json"]) == 0  # idempotent repeat
    dup = json.loads(capsys.readouterr().out)
    assert dup["duplicate"] is True and dup["alert_id"] is None

    assert cli.main(["record-outcome", "--db", db_path, "--listing-id", str(lid),
                     "--outcome", "won", "--json"]) == 0
    won = json.loads(capsys.readouterr().out)
    assert won["status"] == "won" and won["listing_id"] == lid

    # followup-sent closes one follow-up and chains the next attempt
    assert cli.main(["followup-sent", "--db", db_path, "--policy", str(POLICY_PATH),
                     "--id", str(second["id"]), "--json"]) == 0
    done = json.loads(capsys.readouterr().out)
    assert done["status"] == "done" and done["closed"] is False
    assert isinstance(done["next_followup_id"], int)

    # metrics CLI, text and JSON
    assert cli.main(["metrics", "--db", db_path]) == 0
    text = capsys.readouterr().out
    assert "cancelled: 1" in text and "won: 1" in text
    assert cli.main(["metrics", "--db", db_path, "--json", "--days", "7"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["days"] == 7 and len(data["daily"]) == 7
    assert data["funnel"]["won"] == 1 and data["funnel"]["sent"] == 2
    assert data["responses_by_status"] == {"sent": 1, "won": 1}
    assert cli.main(["metrics", "--db", db_path, "--days", "0"]) == 1
    assert "days" in capsys.readouterr().err


def test_cli_auto_send_and_reconcile_guards(tmp_path, capsys):
    db_path = str(tmp_path / "cli-guards.db")
    assert cli.main(["init", "--db", db_path, "--policy", str(POLICY_PATH)]) == 0
    capsys.readouterr()

    # --execute refuses to run without an executor command
    assert cli.main(["auto-send", "--db", db_path, "--policy", str(POLICY_PATH),
                     "--execute"]) == 1
    assert "--executor-cmd" in capsys.readouterr().err
    # a dry-run tick still commits and prints its plan as JSON
    assert cli.main(["auto-send", "--db", db_path, "--policy", str(POLICY_PATH),
                     "--json"]) == 0
    json.loads(capsys.readouterr().out)

    # reconcile without --list needs a listing and a resolution
    assert cli.main(["reconcile", "--db", db_path, "--policy", str(POLICY_PATH)]) == 1
    assert "reconcile needs" in capsys.readouterr().err


def test_cli_record_reply_without_response_fails_clean(tmp_path, capsys):
    db_path = str(tmp_path / "cli-noreply.db")
    assert cli.main(["init", "--db", db_path, "--policy", str(POLICY_PATH)]) == 0
    capsys.readouterr()
    conn = db.connect(db_path)
    lid = _listing(conn, "961")
    conn.commit()
    conn.close()

    assert cli.main(["record-reply", "--db", db_path, "--listing-id", str(lid),
                     "--json"]) == 1
    assert "no response" in capsys.readouterr().err
    conn = db.connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM alert_outbox").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM event").fetchone()[0] == 0
    conn.close()
