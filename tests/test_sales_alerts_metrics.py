"""Offline contract tests for Sales OS MVP-3 alerts, metrics, viewer and CLI
(MA-087, part D).

Everything runs on tmp_path databases and self-written fixtures: no real
data/, _tools path or network call is ever touched (alerts.telegram_sender is
never called). The tests pin the agreed MVP-3 contract for alerts.py,
queries.metrics, the viewer follow-up/alert sections and the new CLI commands,
written in parallel as parts A/B/C, so they fail loudly until that code lands.
"""

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sales_os import (
    agents,
    alerts,
    cli,
    db,
    executor,
    followups,
    importer,
    policy,
    queries,
    service,
    viewer,
)

POLICY_31 = Path(__file__).parents[1] / "policies" / "sales-2026-12-31.toml"
_MIGRATIONS = Path(__file__).parents[1] / "sales_os" / "migrations"

METRICS_KEYS = frozenset((
    "generated_at", "days", "funnel", "sent_by_source", "sent_by_vertical",
    "conversion", "latency_hours", "queues", "responses_by_status", "alerts",
    "followups", "source_health", "skip_reasons", "daily",
))
TICK_KEYS = frozenset((
    "mode", "execute", "planned", "skipped", "sent", "quota_used_today", "quota_left",
))


def _db(tmp_path, name="sales.db"):
    conn = db.connect(str(tmp_path / name))
    db.apply_migrations(conn)
    return conn


def _policy():
    return policy.load_policy(str(POLICY_31))


def _ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _now() -> datetime:
    return datetime.now(UTC)


def _listing(conn, external_id, title="Нужен парсер на Python", **kwargs):
    lid, _ = service.get_or_create_listing(
        conn, source="kwork", external_id=external_id,
        url=f"https://kwork.ru/projects/{external_id}/view", title=title, **kwargs)
    return lid


def _allow(conn, pol, external_id, proposal=True):
    """A core python_automation listing with a policy assessment and a proposal."""
    lid = _listing(conn, external_id)
    importer.apply_policy_and_duplicates(conn, pol)
    if proposal:
        agents.save_proposal(conn, lid, {"text": f"Возьмусь: {external_id}", "price": 5000,
                                         "currency": "RUB"}, policy=pol)
    return lid


def _execute_policy_path(tmp_path):
    """The 12-31 policy with [automation] switched to execute + auto-send."""
    text = POLICY_31.read_text(encoding="utf-8")
    text = re.sub(r'mode\s*=\s*["\']assist["\']', 'mode = "execute"', text)
    text = re.sub(r'auto_send_enabled\s*=\s*false', 'auto_send_enabled = true', text)
    path = tmp_path / "policy-execute.toml"
    path.write_text(text, encoding="utf-8")
    return path


def _planned_ids(result):
    ids = set()
    for item in result["planned"]:
        ids.add(item if isinstance(item, int) else item.get("listing_id"))
    return ids


def _response_status(db_path, listing_id):
    conn = db.connect(db_path)
    try:
        return conn.execute("SELECT status FROM response WHERE listing_id = ?",
                            (listing_id,)).fetchone()[0]
    finally:
        conn.close()


def _cli_prepare_begin(db_path, capsys, listing_id):
    """prepare-send + begin-send through the CLI; returns the send key."""
    assert cli.main(["prepare-send", "--db", db_path, "--policy", str(POLICY_31),
                     "--listing-id", str(listing_id)]) == 0
    key = json.loads(capsys.readouterr().out)["send_key"]
    assert cli.main(["begin-send", "--db", db_path, "--policy", str(POLICY_31),
                     "--listing-id", str(listing_id), "--send-key", key]) == 0
    capsys.readouterr()
    return key


# --- alerts ----------------------------------------------------------------------


def test_enqueue_alert_dedupes_and_resolves_chat_id(tmp_path):
    conn = _db(tmp_path, "alerts.db")
    pol = _policy()
    assert alerts.DEFAULT_CHAT_ID == "-5597335125"
    assert callable(alerts.telegram_sender)          # never called: it would hit the network
    assert callable(alerts.telegram_sender_from_env)

    first = alerts.enqueue_alert(conn, "sent:1:abc", "Отправлен отклик", policy=pol)
    assert isinstance(first, int)
    assert alerts.enqueue_alert(conn, "sent:1:abc", "Отправлен отклик", policy=pol) is None
    assert conn.execute("SELECT COUNT(*) FROM alert_outbox").fetchone()[0] == 1
    row = conn.execute("SELECT * FROM alert_outbox").fetchone()
    assert (row["status"], row["chat_id"]) == ("pending", "-5597335125")
    assert row["created_at"] and row["updated_at"]

    # an explicit chat id wins, a policy-less call falls back to the default
    alerts.enqueue_alert(conn, "reply:2", "Ответ", chat_id="-100500", policy=pol)
    assert conn.execute("SELECT chat_id FROM alert_outbox WHERE alert_key = 'reply:2'"
                        ).fetchone()[0] == "-100500"
    alerts.enqueue_alert(conn, "outcome:3:won", "Победа")
    assert conn.execute("SELECT chat_id FROM alert_outbox WHERE alert_key = 'outcome:3:won'"
                        ).fetchone()[0] == alerts.DEFAULT_CHAT_ID


def test_pending_alerts_returns_pending_in_order(tmp_path):
    conn = _db(tmp_path, "alerts.db")
    pol = _policy()
    for i in range(3):
        alerts.enqueue_alert(conn, f"k{i}", f"текст {i}", policy=pol)

    rows = alerts.pending_alerts(conn)
    assert [row["alert_key"] for row in rows] == ["k0", "k1", "k2"]
    assert [row["alert_key"] for row in alerts.pending_alerts(conn, limit=2)] == ["k0", "k1"]


def test_deliver_alerts_dry_run_changes_nothing(tmp_path):
    conn = _db(tmp_path, "alerts.db")
    pol = _policy()
    alerts.enqueue_alert(conn, "k1", "текст", policy=pol)

    result = alerts.deliver_alerts(conn)
    assert set(result) == {"dry_run", "items", "sent", "failed"}
    assert result["dry_run"] is True
    assert result["sent"] == 0 and result["failed"] == 0
    items = result["items"]
    assert (items if isinstance(items, int) else len(items)) == 1  # seen, not touched
    row = conn.execute("SELECT * FROM alert_outbox").fetchone()
    assert (row["status"], row["attempts"], row["delivered_at"]) == ("pending", 0, None)


def test_deliver_alerts_success_marks_sent(tmp_path):
    conn = _db(tmp_path, "alerts.db")
    pol = _policy()
    alerts.enqueue_alert(conn, "ok", "хороший текст", policy=pol)
    calls = []

    def ok_sender(*args, **kwargs):
        calls.append((args, kwargs))
        return "delivered"

    result = alerts.deliver_alerts(conn, sender=ok_sender)
    assert result["dry_run"] is False
    assert (result["sent"], result["failed"]) == (1, 0)
    assert len(calls) == 1
    row = conn.execute("SELECT * FROM alert_outbox").fetchone()
    assert row["status"] == "sent" and row["delivered_at"] is not None
    assert row["attempts"] == 1 and row["last_error"] is None


def test_deliver_alerts_failure_lifecycle_until_failed(tmp_path):
    conn = _db(tmp_path, "alerts.db")
    pol = _policy()
    alerts.enqueue_alert(conn, "bad", "плохой текст", policy=pol)

    def broken(*args, **kwargs):
        raise RuntimeError("сеть отвалилась")

    for attempt in (1, 2):
        result = alerts.deliver_alerts(conn, sender=broken)
        assert result["failed"] == 1
        row = conn.execute("SELECT * FROM alert_outbox").fetchone()
        assert row["attempts"] == attempt
        assert row["status"] == "pending"  # two failures keep it pending
        assert row["last_error"]

    third = alerts.deliver_alerts(conn, sender=broken)
    assert third["failed"] == 1
    row = conn.execute("SELECT * FROM alert_outbox").fetchone()
    assert (row["status"], row["attempts"]) == ("failed", 3)  # the third failure is final

    # a failed alert is never retried, even by a healthy sender
    fourth = alerts.deliver_alerts(conn, sender=lambda *a, **k: "ok")
    assert fourth["sent"] == 0
    row = conn.execute("SELECT * FROM alert_outbox").fetchone()
    assert (row["status"], row["attempts"]) == ("failed", 3)


def test_deliver_alerts_continues_after_one_failure(tmp_path):
    conn = _db(tmp_path, "alerts.db")
    pol = _policy()
    alerts.enqueue_alert(conn, "a", "обычный текст", policy=pol)
    alerts.enqueue_alert(conn, "b", "сломается", policy=pol)

    def flaky(*args, **kwargs):
        if "сломается" in json.dumps([args, kwargs], ensure_ascii=False):
            raise RuntimeError("не ушло")
        return "ok"

    result = alerts.deliver_alerts(conn, sender=flaky)
    assert (result["sent"], result["failed"]) == (1, 1)
    statuses = {row["alert_key"]: row["status"] for row in
                conn.execute("SELECT alert_key, status FROM alert_outbox")}
    assert statuses == {"a": "sent", "b": "pending"}


# --- metrics ---------------------------------------------------------------------


def test_metrics_on_an_empty_database(tmp_path):
    conn = _db(tmp_path, "empty.db")
    m = queries.metrics(conn)
    assert set(m) == METRICS_KEYS
    assert m["days"] == 30 and m["generated_at"]
    assert m["funnel"] == {"discovered": 0, "sent": 0, "replied": 0, "qualified": 0,
                           "won": 0, "lost": 0}
    assert m["sent_by_source"] == {} and m["sent_by_vertical"] == {}
    assert m["conversion"] == {"sent": 0, "replied": 0, "qualified": 0, "won": 0,
                               "reply_rate": 0, "win_rate": 0}
    assert set(m["latency_hours"]) == {"published_to_sent_avg", "discovered_to_sent_avg",
                                       "samples"}
    assert m["latency_hours"]["samples"] == 0
    assert m["queues"] == {"detail_pending": 0, "triage_pending_jobs": 0,
                           "triage_pending_listings": 0, "draft_candidates": 0}
    assert m["responses_by_status"] == {}
    assert m["alerts"] == {"pending": 0, "sent": 0, "failed": 0}
    assert m["followups"] == {"open": 0, "due": 0, "done": 0, "cancelled": 0}
    assert m["source_health"] == [] and m["skip_reasons"] == {}
    assert len(m["daily"]) == 30
    assert set(m["daily"][0]) == {"date", "discovered", "sent", "replied"}

    week = queries.metrics(conn, days=7)
    assert week["days"] == 7 and len(week["daily"]) == 7
    with pytest.raises(ValueError):
        queries.metrics(conn, days=0)
    with pytest.raises(ValueError):
        queries.metrics(conn, days=-1)


def _pipeline(tmp_path):
    """A sent-then-replied-then-won response plus the queue/health/skip rows
    metrics reports on, built only through the public service/executor calls."""
    conn = _db(tmp_path, "metrics.db")
    pol = _policy()
    now = _now()
    sent_lid = _listing(conn, "801", published_at=_ts(now - timedelta(hours=2)))
    draft_lid = _listing(conn, "802", "Парсер сайтов на Python")
    detail_lid = _listing(conn, "803", "Интеграция с CRM через API")
    stop_lid = _listing(conn, "804", "Скрипт для обхода капчи")
    importer.apply_policy_and_duplicates(conn, pol)
    agents.save_proposal(conn, sent_lid, {"text": "Возьмусь за парсер", "price": 5000},
                         policy=pol)
    for lid in (sent_lid, draft_lid, detail_lid, stop_lid):
        service.record_event(conn, "listing", lid, "discovered", _ts(now))
    packet = executor.prepare_send(conn, sent_lid, pol)
    executor.begin_send(conn, sent_lid, packet["send_key"], pol)
    sent = executor.mark_sent(conn, sent_lid, packet["send_key"], receipt="rcpt-m",
                              policy=pol)
    service.request_detail(conn, detail_lid, reason="мало текста")
    now_str = db.utc_now()
    conn.execute(
        "INSERT INTO job (kind, payload, status, attempts, created_at, updated_at)"
        " VALUES ('triage', ?, 'pending', 0, ?, ?)",
        (json.dumps({"listing_ids": [draft_lid, detail_lid],
                     "policy_version": pol.version}, ensure_ascii=False), now_str, now_str))
    conn.execute(
        "INSERT INTO source_state (source, last_status, updated_at)"
        " VALUES ('kwork', 'ok', ?)", (now_str,))
    conn.commit()
    return conn, pol, sent_lid, sent


def test_metrics_counts_funnel_conversion_queues_and_daily(tmp_path):
    conn, pol, lid, _sent = _pipeline(tmp_path)

    m = queries.metrics(conn)
    assert m["funnel"]["discovered"] == 4
    assert (m["funnel"]["sent"], m["funnel"]["replied"], m["funnel"]["won"]) == (1, 0, 0)
    assert m["sent_by_source"] == {"kwork": 1}
    assert m["sent_by_vertical"] == {"python_automation": 1}
    assert m["responses_by_status"] == {"sent": 1}
    assert (m["conversion"]["sent"], m["conversion"]["replied"],
            m["conversion"]["won"]) == (1, 0, 0)
    assert m["conversion"]["reply_rate"] == 0.0 and m["conversion"]["win_rate"] == 0.0
    assert m["alerts"] == {"pending": 1, "sent": 0, "failed": 0}  # the sent:* alert
    assert m["followups"] == {"open": 1, "due": 0, "done": 0, "cancelled": 0}
    assert m["latency_hours"]["samples"] >= 1
    assert m["latency_hours"]["published_to_sent_avg"] >= 0  # published 2h before the send
    assert m["latency_hours"]["discovered_to_sent_avg"] >= 0
    queues = m["queues"]
    assert (queues["detail_pending"], queues["triage_pending_jobs"],
            queues["triage_pending_listings"], queues["draft_candidates"]) == (1, 1, 2, 1)
    assert m["skip_reasons"].get("hard_stop") == 1
    assert [row["source"] for row in m["source_health"]] == ["kwork"]
    assert len(m["daily"]) == 30
    assert m["daily"][-1]["date"] == _now().strftime("%Y-%m-%d")
    assert m["daily"][-1]["discovered"] >= 1 and m["daily"][-1]["sent"] >= 1

    followups.record_reply(conn, lid, note="клиент ответил", policy=pol)
    m = queries.metrics(conn)
    assert m["funnel"]["replied"] == 1
    assert m["conversion"]["reply_rate"] == 1.0 and m["conversion"]["win_rate"] == 0.0
    assert m["followups"]["cancelled"] == 1 and m["followups"]["open"] == 0
    assert m["alerts"]["pending"] == 2  # sent + reply alerts

    followups.record_outcome(conn, lid, "won", note="выигран", policy=pol)
    m = queries.metrics(conn)
    assert m["funnel"]["won"] == 1
    assert m["conversion"]["win_rate"] == 1.0
    assert m["responses_by_status"] == {"won": 1}
    assert m["alerts"]["pending"] == 3  # + the outcome alert
    assert m["daily"][-1]["replied"] >= 1


# --- viewer MVP-3 ----------------------------------------------------------------


def test_viewer_board_shows_due_followups_and_pending_alerts(tmp_path):
    conn, _pol, lid, sent = _pipeline(tmp_path)
    # push the follow-up into the due window so both new sections have rows
    past = _ts(_now() - timedelta(hours=2))
    conn.execute("UPDATE followup SET due_at = ? WHERE id = ?",
                 (past, sent["followup_id"]))
    conn.commit()

    html = viewer.render(conn)
    assert "Follow-up" in html and "Алерты" in html
    assert past in html  # the due timestamp is on the board
    assert f"sent:{lid}:{sent['send_key']}" in html  # and so is the alert key
    # still a self-contained offline page
    assert 'src="http' not in html.lower()
    assert "@import" not in html.lower()
    for tag in re.findall(r"<link[^>]*>", html, re.IGNORECASE):
        assert "http" not in tag.lower()


def test_viewer_survives_empty_and_pre_004_databases(tmp_path):
    html = viewer.render(_db(tmp_path, "viewer-empty.db"))
    assert "<html" in html  # an empty database renders, sections stay empty

    # a database from before migration 004 must not break the board either
    old = db.connect(str(tmp_path / "viewer-003.db"))
    for name in ("001_init.sql", "002_ingest.sql", "003_triage.sql"):
        old.executescript((_MIGRATIONS / name).read_text(encoding="utf-8"))
    html = viewer.render(old)
    assert "<html" in html


# --- CLI -------------------------------------------------------------------------


def test_cli_mvp3_send_followup_alert_metrics_flow(tmp_path, capsys):
    db_path = str(tmp_path / "cli-mvp3.db")
    assert cli.main(["init", "--db", db_path, "--policy", str(POLICY_31)]) == 0
    capsys.readouterr()
    conn = db.connect(db_path)
    pol = _policy()
    main_lid = _allow(conn, pol, "3290001")       # the full send -> reply -> won path
    failed_lid = _allow(conn, pol, "3290002")
    unknown_lid = _allow(conn, pol, "3290003")
    recon_failed_lid = _allow(conn, pol, "3290004")
    recon_sent_lid = _allow(conn, pol, "3290005")
    spare_lid = _allow(conn, pol, "3290006")      # stays free for the auto-send dry run
    conn.commit()
    conn.close()

    # send-guard clears an eligible listing
    assert cli.main(["send-guard", "--db", db_path, "--policy", str(POLICY_31),
                     "--listing-id", str(main_lid), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["eligible"] is True

    # prepare -> begin -> mark-sent
    assert cli.main(["prepare-send", "--db", db_path, "--policy", str(POLICY_31),
                     "--listing-id", str(main_lid)]) == 0
    packet = json.loads(capsys.readouterr().out)
    key = packet["send_key"]
    assert re.fullmatch(r"[0-9a-f]{32}", key)

    assert cli.main(["begin-send", "--db", db_path, "--policy", str(POLICY_31),
                     "--listing-id", str(main_lid), "--send-key", key]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "sending"

    assert cli.main(["mark-sent", "--db", db_path, "--policy", str(POLICY_31),
                     "--listing-id", str(main_lid), "--send-key", key,
                     "--receipt", "rcpt-cli-1"]) == 0
    marked = json.loads(capsys.readouterr().out)
    assert marked["status"] == "sent" and marked["followup_id"] is not None
    followup_id = marked["followup_id"]

    # mark-failed / mark-unknown on their own listings
    key_f = _cli_prepare_begin(db_path, capsys, failed_lid)
    assert cli.main(["mark-failed", "--db", db_path, "--listing-id", str(failed_lid),
                     "--send-key", key_f, "--reason", "канал недоступен"]) == 0
    capsys.readouterr()
    assert _response_status(db_path, failed_lid) == "failed"

    key_u = _cli_prepare_begin(db_path, capsys, unknown_lid)
    assert cli.main(["mark-unknown", "--db", db_path, "--listing-id", str(unknown_lid),
                     "--send-key", key_u, "--reason", "исход неизвестен"]) == 0
    capsys.readouterr()
    assert _response_status(db_path, unknown_lid) == "sending"

    # reconcile: the stale list shows the unknown send, then both resolutions
    assert cli.main(["reconcile", "--db", db_path, "--policy", str(POLICY_31),
                     "--list"]) == 0
    assert key_u in capsys.readouterr().out

    _key_rf = _cli_prepare_begin(db_path, capsys, recon_failed_lid)
    assert cli.main(["reconcile", "--db", db_path, "--policy", str(POLICY_31),
                     "--listing-id", str(recon_failed_lid), "--as", "failed",
                     "--reason", "не отправлено"]) == 0
    capsys.readouterr()
    assert _response_status(db_path, recon_failed_lid) == "failed"

    _key_rs = _cli_prepare_begin(db_path, capsys, recon_sent_lid)
    assert cli.main(["reconcile", "--db", db_path, "--policy", str(POLICY_31),
                     "--listing-id", str(recon_sent_lid), "--as", "sent",
                     "--receipt", "rcpt-recon"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "sent"

    # follow-ups: force one due, run the scheduler, close it, then reply and win
    conn = db.connect(db_path)
    past = _ts(_now() - timedelta(hours=2))
    conn.execute("UPDATE followup SET due_at = ? WHERE id = ?", (past, followup_id))
    conn.commit()
    conn.close()

    assert cli.main(["followups", "--db", db_path, "--json", "--limit", "10"]) == 0
    due = json.loads(capsys.readouterr().out)
    assert followup_id in [row.get("followup_id", row.get("id")) for row in due]

    assert cli.main(["followup-run", "--db", db_path, "--policy", str(POLICY_31),
                     "--json"]) == 0
    run = json.loads(capsys.readouterr().out)
    assert run["due"] >= 1 and run["queued"] >= 1

    assert cli.main(["followup-sent", "--db", db_path, "--policy", str(POLICY_31),
                     "--id", str(followup_id), "--json"]) == 0
    done = json.loads(capsys.readouterr().out)
    assert done["status"] == "done" and done["closed"] is False
    assert done["next_followup_id"] is not None

    assert cli.main(["record-reply", "--db", db_path, "--listing-id", str(main_lid),
                     "--note", "клиент ответил", "--json"]) == 0
    capsys.readouterr()
    assert _response_status(db_path, main_lid) == "replied"

    assert cli.main(["record-outcome", "--db", db_path, "--policy", str(POLICY_31),
                     "--listing-id", str(main_lid), "--outcome", "won",
                     "--note", "выигран", "--json"]) == 0
    capsys.readouterr()
    assert _response_status(db_path, main_lid) == "won"

    # alerts: queued and visible, delivery stays a dry run without --send
    assert cli.main(["alerts", "--db", db_path, "--json"]) == 0
    assert f"sent:{main_lid}:{key}" in capsys.readouterr().out
    assert cli.main(["alerts-send", "--db", db_path, "--json"]) == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["dry_run"] is True and dry["sent"] == 0

    # metrics sees the whole funnel
    assert cli.main(["metrics", "--db", db_path, "--json"]) == 0
    metrics = json.loads(capsys.readouterr().out)
    assert set(metrics["funnel"]) == {"discovered", "sent", "replied", "qualified",
                                      "won", "lost"}
    assert metrics["funnel"]["won"] == 1

    # auto-send: a dry run plans; --execute without an executor command fails
    assert cli.main(["auto-send", "--db", db_path, "--policy", str(POLICY_31),
                     "--json"]) == 0
    tick = json.loads(capsys.readouterr().out)
    assert set(tick) == TICK_KEYS
    assert tick["execute"] is False and tick["mode"] == "assist"
    assert spare_lid in _planned_ids(tick)

    xpol_path = _execute_policy_path(tmp_path)
    assert cli.main(["auto-send", "--db", db_path, "--policy", str(xpol_path),
                     "--execute", "--json"]) == 1
    assert capsys.readouterr().err

    # the MVP-0..2 commands still work next to the new ones
    assert cli.main(["report", "--db", db_path, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["listings_total"] == 6
    assert cli.main(["triage-queue", "--db", db_path, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert cli.main(["health", "--db", db_path, "--json"]) == 0
    capsys.readouterr()
