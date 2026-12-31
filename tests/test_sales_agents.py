"""Offline contract tests for Sales OS MVP-2 agents (MA-087, part B).

Everything runs on tmp_path databases and self-written fixtures: no real
data/, _tools path or network call is ever touched. The tests pin the agreed
MVP-2 part-B contract (agents.py and the new CLI subcommands) and rely on the
parallel part-A slice (migration 003, policies/sales-2026-12-31.toml,
triage.py, queries.triage_queue/draft_queue, importer stats), so they fail
loudly until that code lands, exactly like the MVP-1 contract tests did.
"""

import io
import json
import sys
from pathlib import Path

import pytest

from sales_os import agents, cli, db, importer, policy, queries, service

POLICY_PATH = Path(__file__).parents[1] / "policies" / "sales-2026-12-31.toml"


def _db(tmp_path):
    conn = db.connect(str(tmp_path / "agents.db"))
    db.apply_migrations(conn)
    return conn


def _policy():
    return policy.load_policy(str(POLICY_PATH))


def _listing(conn, external_id, title, text="", source="kwork"):
    url = (f"https://kwork.ru/projects/{external_id}/view" if source == "kwork"
           else f"https://www.fl.ru/projects/{external_id}/")
    lid, _ = service.get_or_create_listing(
        conn, source=source, external_id=external_id, url=url,
        title=title, text=text)
    return lid


def _result(vertical, fit, **extra):
    """One agent assessment result, CLI-shaped minus the listing_id key."""
    return {"vertical": vertical, "fit": fit, "sendability": "free", "priority": 2,
            "reason_codes": ["тест"], "first_stage": None, "risks": None, **extra}


def _triage_job(conn, pol, listing_ids, policy_version=None):
    """A pending triage job built directly, so agent tests do not depend on the queue."""
    now = db.utc_now()
    cur = conn.execute(
        "INSERT INTO job (kind, payload, status, attempts, created_at, updated_at)"
        " VALUES ('triage', ?, 'pending', 0, ?, ?)",
        (json.dumps({"listing_ids": listing_ids,
                     "policy_version": policy_version or pol.version},
                    ensure_ascii=False), now, now))
    return cur.lastrowid


# --- contract surface -----------------------------------------------------------


def test_contract_constants_and_validation():
    assert agents.BATCH_MAX == 20
    assert agents.DEFAULT_BATCH_SIZE == 15
    assert agents.MAX_ATTEMPTS == 3
    assert agents.SENDABILITY_VALUES == ("free", "paid", "unknown", "inaccessible")
    assert issubclass(agents.ValidationError, agents.AgentError)
    assert issubclass(agents.IncompleteBatch, agents.AgentError)


def test_create_triage_batches_validates_size_and_limit(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    for size in (0, 21, True, "5", 2.5):
        with pytest.raises(agents.ValidationError):
            agents.create_triage_batches(conn, pol, size=size)
    with pytest.raises(agents.ValidationError):
        agents.create_triage_batches(conn, pol, limit=-1)
    with pytest.raises(agents.ValidationError):
        agents.claim_work_batch(conn, "bogus")
    with pytest.raises(agents.ValidationError):
        agents.claim_work_batch(conn, "detail", limit="5")


def test_agents_never_commit(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    lid = _listing(conn, "501", "Создать бота поддержки в Salebot", "описание")
    job_id = _triage_job(conn, pol, [lid])
    conn.commit()

    agents.claim_work_batch(conn, "triage", policy=pol)
    conn.rollback()  # a claim is not a commit: the job goes back to pending
    assert conn.execute(
        "SELECT status, attempts FROM job WHERE id = ?", (job_id,)
    ).fetchone()[:2] == ("pending", 0)

    agents.claim_work_batch(conn, "triage", policy=pol)
    agents.submit_assessment(
        conn, job_id, lid, _result("salebot", 4, first_stage="шаг"), policy=pol)
    conn.rollback()  # and neither is a submitted assessment
    assert conn.execute(
        "SELECT COUNT(*) FROM assessment WHERE source = 'agent'").fetchone()[0] == 0
    assert conn.execute(
        "SELECT review_state FROM listing WHERE id = ?", (lid,)).fetchone()[0] == "new"


# --- triage flow ---------------------------------------------------------------


def test_triage_flow_claim_submit_complete(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    lid_a = _listing(conn, "201", "Создать бота поддержки в Salebot", "текст заказа")
    lid_b = _listing(conn, "202", "Ещё бот в Salebot", "текст заказа")
    job_id = _triage_job(conn, pol, [lid_a, lid_b])
    conn.commit()

    batch = agents.claim_work_batch(conn, "triage", policy=pol)
    assert set(batch) == {"kind", "job_id", "policy_version", "policy", "items"}
    assert batch["kind"] == "triage" and batch["job_id"] == job_id
    assert batch["policy_version"] == pol.version
    assert set(batch["policy"]) == {"version", "rules", "verticals"}
    assert set(batch["policy"]["verticals"][0]) == {
        "key", "title", "core", "allowed_to_respond", "auto_send",
        "acceptance_template_required", "review_required"}
    assert {item["listing_id"] for item in batch["items"]} == {lid_a, lid_b}
    first = batch["items"][0]
    assert first["job_id"] == job_id
    assert "listing_id" in first["instructions"]
    for field in ("source", "external_id", "url", "title", "text", "budget_text",
                  "category", "state", "review_state", "vertical", "extra_fit",
                  "fit", "sendability", "priority", "policy_version",
                  "policy_decision", "reason_codes", "published_at",
                  "deadline_at", "duplicate_of"):
        assert field in first
    assert first["policy_decision"] is None  # nothing assessed yet
    assert first["sendability"] == "unknown" and first["fit"] is None  # 003 defaults
    assert conn.execute(
        "SELECT status, attempts FROM job WHERE id = ?", (job_id,)
    ).fetchone()[:2] == ("running", 1)
    assert agents.claim_work_batch(conn, "triage", policy=pol) is None  # job is running

    with pytest.raises(agents.IncompleteBatch) as exc:
        agents.complete_job(conn, job_id)
    assert str(lid_a) in str(exc.value) and str(lid_b) in str(exc.value)
    assert conn.execute(
        "SELECT status FROM job WHERE id = ?", (job_id,)).fetchone()[0] == "running"

    aid = agents.submit_assessment(
        conn, job_id, lid_a,
        _result("salebot", 4, first_stage="уточнить шаблон", fit_axes={"stack": 4}),
        policy=pol)
    assert isinstance(aid, int)
    row = conn.execute("SELECT * FROM assessment WHERE id = ?", (aid,)).fetchone()
    assert (row["source"], row["policy_version"], row["decision"]) == (
        "agent", pol.version, "extra_fit")
    assert row["sendability"] == "free" and row["priority"] == 2
    assert json.loads(row["reason_codes"]) == ["тест"]
    assert json.loads(row["fit_axes"]) == {"stack": 4}
    assert row["first_stage"] == "уточнить шаблон" and row["risks"] is None
    assert row["acceptance_template_required"] == 1 and row["review_required"] == 1
    listing = conn.execute("SELECT * FROM listing WHERE id = ?", (lid_a,)).fetchone()
    assert listing["review_state"] == "triaged"
    assert listing["vertical"] == "salebot" and listing["extra_fit"] == 1
    assert listing["fit"] == 4 and listing["sendability"] == "free"
    assert listing["priority"] == 2 and listing["policy_version"] == pol.version

    # a resubmit overwrites in place instead of adding a second agent row
    again = agents.submit_assessment(
        conn, job_id, lid_a, _result("salebot", 4, first_stage="другой шаг"),
        policy=pol)
    assert again == aid
    assert conn.execute(
        "SELECT COUNT(*) FROM assessment WHERE listing_id = ? AND source = 'agent'",
        (lid_a,)).fetchone()[0] == 1

    with pytest.raises(agents.IncompleteBatch):
        agents.complete_job(conn, job_id)  # lid_b is still unassessed

    agents.submit_assessment(conn, job_id, lid_b, _result(None, 0), policy=pol)
    assert conn.execute(
        "SELECT review_state FROM listing WHERE id = ?", (lid_b,)).fetchone()[0] == "skipped"
    done = agents.complete_job(conn, job_id)
    assert done == {"job_id": job_id, "status": "done", "processed": 2}
    assert json.loads(conn.execute(
        "SELECT result FROM job WHERE id = ?", (job_id,)).fetchone()[0])["listing_ids"] == [
        lid_a, lid_b]
    # assessed once per listing: the resubmit was deduped against the same key
    assert conn.execute(
        "SELECT COUNT(*) FROM event WHERE actor = 'agent' AND type = 'assessed'"
    ).fetchone()[0] == 2
    # the job is closed: no more submissions against it
    with pytest.raises(agents.ValidationError):
        agents.submit_assessment(conn, job_id, lid_b, _result(None, 0), policy=pol)


def test_submit_assessment_validates_the_result(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    lid = _listing(conn, "401", "Создать бота поддержки в Salebot", "описание")
    job_id = _triage_job(conn, pol, [lid])
    conn.commit()
    agents.claim_work_batch(conn, "triage", policy=pol)

    def bad(result, listing_id=lid):
        with pytest.raises(agents.ValidationError):
            agents.submit_assessment(conn, job_id, listing_id, result, policy=pol)

    full = _result("salebot", 4, first_stage="уточнить шаблон")
    bad(None)
    bad([])
    bad({**full, "surprise": 1})
    for key in ("vertical", "fit", "sendability", "priority", "reason_codes",
                "first_stage", "risks"):
        bad({k: v for k, v in full.items() if k != key})
    bad(_result("nope", 4, first_stage="шаг"))  # unknown vertical
    bad(_result("salebot", 4))  # non-core vertical without a first_stage
    bad(_result("salebot", True, first_stage="шаг"))
    bad(_result("salebot", 6, first_stage="шаг"))
    bad(_result("salebot", "4", first_stage="шаг"))
    bad(_result("salebot", 4, first_stage="шаг", sendability="cheap"))
    bad(_result("salebot", 4, first_stage="шаг", priority=True))
    bad(_result("salebot", 4, first_stage="шаг", priority=0))
    bad(_result("salebot", 4, first_stage="шаг", reason_codes="нет"))
    bad(_result("salebot", 4, first_stage="шаг", reason_codes=[1]))
    bad(_result("salebot", 4, first_stage="шаг", risks=[]))
    bad(_result("salebot", 4, first_stage="шаг", fit_axes=[]))

    with pytest.raises(agents.ValidationError):
        agents.submit_assessment(conn, 999, lid, full, policy=pol)  # no such job
    with pytest.raises(agents.ValidationError):
        agents.submit_assessment(conn, job_id, lid + 500, full, policy=pol)  # not in job
    fresh = _triage_job(conn, pol, [])  # pending, never claimed
    with pytest.raises(agents.ValidationError):
        agents.submit_assessment(conn, fresh, lid, full, policy=pol)


def test_submit_assessment_decisions(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    borderline = pol.rules["fit_borderline_min"]
    lids = {key: _listing(conn, f"30{i}", "Нужен парсер на Python", "описание")
            for i, key in enumerate(("allow", "ambig", "skip", "hold"), start=1)}
    conn.execute("UPDATE listing SET review_state = 'skipped' WHERE id = ?",
                  (lids["hold"],))
    job_id = _triage_job(conn, pol, list(lids.values()))
    agents.claim_work_batch(conn, "triage", policy=pol)

    agents.submit_assessment(conn, job_id, lids["allow"],
                             _result("python_automation", borderline), policy=pol)
    agents.submit_assessment(conn, job_id, lids["ambig"],
                             _result("python_automation", borderline - 1), policy=pol)
    agents.submit_assessment(conn, job_id, lids["skip"], _result(None, 0), policy=pol)
    agents.submit_assessment(conn, job_id, lids["hold"],
                             _result("python_automation", 5), policy=pol)

    rows = {row["listing_id"]: row for row in conn.execute(
        "SELECT * FROM assessment WHERE source = 'agent'")}
    assert rows[lids["allow"]]["decision"] == "allow"
    assert rows[lids["allow"]]["allowed_to_respond"] == 1
    assert rows[lids["allow"]]["acceptance_template_required"] == 0
    assert rows[lids["ambig"]]["decision"] == "ambiguous"
    assert rows[lids["skip"]]["decision"] == "skip"
    assert rows[lids["skip"]]["allowed_to_respond"] == 0
    reviews = {key: conn.execute(
        "SELECT review_state, vertical, extra_fit FROM listing WHERE id = ?",
        (lid,)).fetchone() for key, lid in lids.items()}
    assert reviews["allow"][:3] == ("triaged", "python_automation", 0)
    assert reviews["ambig"][0] == "triaged"  # ambiguous still counts as looked at
    assert reviews["skip"][:3] == ("skipped", None, 0)
    assert reviews["hold"][0] == "skipped"  # a manual skip is never auto-reopened


def test_submit_assessment_stale_policy_version_keeps_listing(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    lid = _listing(conn, "601", "Нужен парсер на Python", "описание")
    # the listing already lives on the current policy version with fresh state
    conn.execute(
        "UPDATE listing SET policy_version = ?, vertical = 'python_automation',"
        " fit = 4.5, sendability = 'paid', priority = 1, review_state = 'triaged'"
        " WHERE id = ?", (pol.version, lid))
    # a stale pending batch still carries the previous policy version
    job_id = _triage_job(conn, pol, [lid], policy_version="2026-12-30")
    conn.commit()
    agents.claim_work_batch(conn, "triage", policy=pol)

    aid = agents.submit_assessment(
        conn, job_id, lid, _result("salebot", 4, first_stage="уточнить шаблон"),
        policy=pol)
    # the old-version assessment is still stored as history...
    row = conn.execute("SELECT * FROM assessment WHERE id = ?", (aid,)).fetchone()
    assert (row["source"], row["policy_version"], row["decision"]) == (
        "agent", "2026-12-30", "extra_fit")
    assert row["vertical"] == "salebot" and row["fit"] == 4
    event = conn.execute(
        "SELECT * FROM event WHERE dedupe_key = ?",
        (f"agent:assessed:{lid}:2026-12-30",)).fetchone()
    assert event is not None and event["policy_version"] == "2026-12-30"
    # ...but the listing stays on the newer version, fields and review untouched
    listing = conn.execute("SELECT * FROM listing WHERE id = ?", (lid,)).fetchone()
    assert listing["policy_version"] == pol.version
    assert listing["vertical"] == "python_automation"
    assert listing["fit"] == 4.5 and listing["sendability"] == "paid"
    assert listing["priority"] == 1 and listing["review_state"] == "triaged"


def test_fail_job_requeues_until_max_attempts(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    lid = _listing(conn, "701", "Создать бота поддержки в Salebot", "описание")
    job_id = _triage_job(conn, pol, [lid])
    conn.commit()

    first = agents.fail_job(conn, job_id, error="до клейма")
    assert first == {"job_id": job_id, "status": "pending", "attempts": 0}
    for expected in ("pending", "pending", "failed"):
        agents.claim_work_batch(conn, "triage", policy=pol)
        out = agents.fail_job(conn, job_id, error="агент не справился")
        assert out["status"] == expected
    row = conn.execute("SELECT * FROM job WHERE id = ?", (job_id,)).fetchone()
    assert row["attempts"] == 3 and row["status"] == "failed"
    assert json.loads(row["result"])["error"] == "агент не справился"
    assert agents.claim_work_batch(conn, "triage", policy=pol) is None
    with pytest.raises(agents.ValidationError):
        agents.fail_job(conn, job_id)  # a failed job cannot fail again


# --- detail jobs ----------------------------------------------------------------


def test_detail_claim_and_submit(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    lid_a = _listing(conn, "801", "Бот в Salebot", "коротко")
    lid_b = _listing(conn, "802", "Бот в Salebot", "коротко")
    job_a = service.request_detail(conn, lid_a, reason="текст короче 80 символов")
    job_b = service.request_detail(conn, lid_b, reason="мало деталей")
    conn.commit()

    batch = agents.claim_work_batch(conn, "detail", limit=1)
    assert set(batch) == {"kind", "job_ids", "items"}
    assert batch["kind"] == "detail" and batch["job_ids"] == [job_a]
    item = batch["items"][0]
    assert (item["job_id"], item["listing_id"]) == (job_a, lid_a)
    assert item["reason"] == "текст короче 80 символов"
    assert item["title"] == "Бот в Salebot"  # listing context came along
    assert conn.execute("SELECT status FROM job WHERE id = ?",
                        (job_a,)).fetchone()[0] == "running"

    second = agents.claim_work_batch(conn, "detail", limit=99)  # clamped, no error
    assert second["job_ids"] == [job_b]
    assert agents.claim_work_batch(conn, "detail") is None  # nothing pending left

    out = agents.submit_detail(conn, job_a,
                               {"text": "полное описание заказа", "budget_text": "5 000 ₽"})
    assert out == {"job_id": job_a, "listing_id": lid_a, "status": "done",
                   "fields": ["text", "budget_text"]}
    listing = conn.execute("SELECT * FROM listing WHERE id = ?", (lid_a,)).fetchone()
    assert listing["text"] == "полное описание заказа"
    assert listing["budget_text"] == "5 000 ₽"
    assert listing["review_state"] == "new"  # the full text answered the question
    assert json.loads(conn.execute(
        "SELECT result FROM job WHERE id = ?", (job_a,)).fetchone()[0]) == {
        "text": "полное описание заказа", "budget_text": "5 000 ₽"}
    event = conn.execute("SELECT * FROM event WHERE dedupe_key = ?",
                         (f"job:{job_a}:detail_done",)).fetchone()
    assert event["actor"] == "agent"
    assert json.loads(event["data"])["fields"] == ["text", "budget_text"]

    # a title-only update leaves the needs_detail state in place
    agents.submit_detail(conn, job_b, {"title": "Бот в Salebot (уточнён)"})
    assert conn.execute("SELECT review_state FROM listing WHERE id = ?",
                        (lid_b,)).fetchone()[0] == "needs_detail"

    with pytest.raises(agents.ValidationError):
        agents.submit_detail(conn, job_a, {"text": "ещё раз"})  # job already done
    with pytest.raises(agents.ValidationError):
        agents.submit_detail(conn, job_b, {"surprise": 1})  # unknown field
    with pytest.raises(agents.ValidationError):
        agents.submit_detail(conn, job_b, {"text": "   "})  # nothing non-empty
    with pytest.raises(agents.ValidationError):
        agents.submit_detail(conn, job_b, "nope")  # not an object
    triage = _triage_job(conn, pol, [lid_a])
    with pytest.raises(agents.ValidationError):
        agents.submit_detail(conn, triage, {"text": "не тот тип job"})  # wrong kind


def test_detail_claim_builds_listing_context_once(tmp_path):
    conn = _db(tmp_path)
    lid = _listing(conn, "811", "Бот в Salebot", "текст")
    now = db.utc_now()
    job_ids = []
    for _ in range(2):  # two jobs pointing at one listing
        cur = conn.execute(
            "INSERT INTO job (kind, payload, status, attempts, created_at, updated_at)"
            " VALUES ('detail', ?, 'pending', 0, ?, ?)",
            (json.dumps({"listing_id": lid, "reason": "r"}, ensure_ascii=False),
             now, now))
        job_ids.append(cur.lastrowid)
    conn.commit()

    batch = agents.claim_work_batch(conn, "detail", limit=2)
    assert batch["job_ids"] == job_ids
    assert [item["job_id"] for item in batch["items"]] == job_ids
    # the shared listing context reaches every item, built only once
    assert all(item["listing_id"] == lid and item["title"] == "Бот в Salebot"
               for item in batch["items"])


def test_listing_context_truncates_long_text(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    lid = _listing(conn, "821", "Создать бота поддержки в Salebot", "x" * 5000)
    _triage_job(conn, pol, [lid])
    batch = agents.claim_work_batch(conn, "triage", policy=pol)
    assert len(batch["items"][0]["text"]) == 4000


# --- proposals ------------------------------------------------------------------


def test_save_proposal_versions_and_defaults(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    lid = _listing(conn, "901", "Нужен парсер на Python", "описание")
    # an unassessed listing is never allowed to respond
    with pytest.raises(agents.ValidationError) as exc:
        agents.save_proposal(conn, lid, {"text": "готов взяться"}, policy=pol)
    assert "decision" in str(exc.value)

    job_id = _triage_job(conn, pol, [lid])
    agents.claim_work_batch(conn, "triage", policy=pol)
    agents.submit_assessment(conn, job_id, lid, _result("python_automation", 4),
                             policy=pol)

    saved = agents.save_proposal(conn, lid, {
        "text": "  Сделаю парсер за 2 дня  ", "price": 5000, "currency": "RUB",
        "notes": "черновик", "assumptions": None, "proof_ids": []}, policy=pol)
    assert saved["proposal_id"] == saved["id"] and saved["version"] == 1
    assert saved["text"] == "Сделаю парсер за 2 дня"  # stored stripped
    assert saved["currency"] == "RUB" and saved["price"] == 5000
    assert saved["proof_ids"] == []
    again = agents.save_proposal(conn, lid, {"text": "Сделаю парсер за 3 дня"},
                                 policy=pol)
    assert again["version"] == 2
    assert [p["version"] for p in agents.list_proposals(conn, lid)] == [1, 2]
    assert agents.list_proposals(conn, lid)[0]["text"] == "Сделаю парсер за 2 дня"
    assert conn.execute(
        "SELECT COUNT(*) FROM event WHERE type = 'drafted' AND actor = 'agent'"
    ).fetchone()[0] == 2


def test_save_proposal_extra_fit_needs_assumptions_and_proofs(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    lid = _listing(conn, "902", "Бот в Salebot", "описание")
    job_id = _triage_job(conn, pol, [lid])
    agents.claim_work_batch(conn, "triage", policy=pol)
    agents.submit_assessment(conn, job_id, lid,
                             _result("salebot", 4, first_stage="уточнить шаблон"),
                             policy=pol)
    with pytest.raises(agents.ValidationError):
        agents.save_proposal(conn, lid, {"text": "возьмусь"}, policy=pol)
    with pytest.raises(agents.ValidationError):
        agents.save_proposal(conn, lid, {"text": "возьмусь", "assumptions": "опыт есть",
                                         "proof_ids": [""]}, policy=pol)
    saved = agents.save_proposal(conn, lid, {"text": "возьмусь",
                                             "assumptions": "опыт есть",
                                             "proof_ids": ["kwork:3281213"]}, policy=pol)
    assert saved["proof_ids"] == ["kwork:3281213"]
    assert json.loads(conn.execute(
        "SELECT proof_ids FROM proposal WHERE id = ?",
        (saved["proposal_id"],)).fetchone()[0]) == ["kwork:3281213"]


def test_save_proposal_validates_the_payload(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    lid = _listing(conn, "903", "Нужен парсер на Python", "описание")
    job_id = _triage_job(conn, pol, [lid])
    agents.claim_work_batch(conn, "triage", policy=pol)
    agents.submit_assessment(conn, job_id, lid, _result("python_automation", 4),
                             policy=pol)

    # the happy path first: everything after this fails on the payload, not the gate
    agents.save_proposal(conn, lid, {"text": "ok"}, policy=pol)

    def bad(payload):
        with pytest.raises(agents.ValidationError):
            agents.save_proposal(conn, lid, payload, policy=pol)

    bad({})
    bad({"text": "   "})
    bad({"text": "ок", "surprise": 1})
    bad({"text": "x" * (pol.rules.get("proposal_max_chars", 3000) + 1)})
    bad({"text": "ок", "price": -5})
    bad({"text": "ок", "price": True})
    bad({"text": "ок", "price": "500"})
    bad({"text": "ок", "currency": "GBP"})
    bad({"text": "ок", "proof_ids": "нет"})
    bad({"text": "ок", "proof_ids": [1]})
    bad({"text": "ок", "assumptions": 5})
    bad({"text": "ок", "notes": 7})
    with pytest.raises(agents.ValidationError):
        agents.save_proposal(conn, lid + 999, {"text": "ок"}, policy=pol)
    priceless = agents.save_proposal(conn, lid, {"text": "ок", "price": None},
                                     policy=pol)
    assert priceless["price"] is None and priceless["currency"] == "RUB"


# --- queues feeding batches (part-A integration) ---------------------------------


def test_queues_feed_batches_and_cross_post_context(tmp_path):
    conn = _db(tmp_path)
    pol = _policy()
    title = "Создать бота поддержки в Salebot"
    lid_kw = _listing(conn, "3281001", title, "описание заказа", source="kwork")
    lid_fl = _listing(conn, "1004", title, "описание заказа", source="flru")
    importer.apply_policy_and_duplicates(conn, pol)
    conn.commit()

    queue = queries.triage_queue(conn)
    assert {row["listing_id"] for row in queue} == {lid_kw, lid_fl}
    for field in ("listing_id", "source", "external_id", "url", "title", "text",
                  "budget_text", "state", "review_state", "vertical", "extra_fit",
                  "fit", "sendability", "priority", "decision", "reason_codes",
                  "published_at", "created_at"):
        assert field in queue[0]

    batches = agents.create_triage_batches(conn, pol)
    assert len(batches) == 1
    assert set(batches[0]) == {"job_id", "listing_ids", "size"}
    assert set(batches[0]["listing_ids"]) == {lid_kw, lid_fl}
    assert agents.create_triage_batches(conn, pol) == []  # pending job blocks re-batching
    job_id = batches[0]["job_id"]

    batch = agents.claim_work_batch(conn, "triage", policy=pol)
    by_id = {item["listing_id"]: item for item in batch["items"]}
    # the cross-post link shows each twin as a duplicate of the other
    assert by_id[lid_kw]["duplicate_of"] == ["1004"]
    assert by_id[lid_fl]["duplicate_of"] == ["3281001"]
    assert by_id[lid_kw]["policy_decision"] == "extra_fit"

    for item in batch["items"]:
        agents.submit_assessment(conn, job_id, item["listing_id"],
                                  _result("salebot", 4, first_stage="уточнить объём"),
                                  policy=pol)
    assert queries.triage_queue(conn) == []  # assessed listings leave the queue
    drafts = queries.draft_queue(conn)
    assert {row["listing_id"] for row in drafts} == {lid_kw, lid_fl}
    assert "policy_version" in drafts[0]
    done = agents.complete_job(conn, job_id)
    assert done == {"job_id": job_id, "status": "done", "processed": 2}


# --- CLI ------------------------------------------------------------------------


def test_cli_agent_flow(tmp_path, capsys, monkeypatch):
    db_path = str(tmp_path / "cli-agents.db")
    assert cli.main(["init", "--db", db_path, "--policy", str(POLICY_PATH)]) == 0
    capsys.readouterr()
    conn = db.connect(db_path)
    lid, _ = service.get_or_create_listing(
        conn, source="kwork", external_id="3280001",
        url="https://kwork.ru/projects/3280001/view",
        title="Создать бота поддержки в Salebot", text="описание заказа")
    conn.commit()
    conn.close()

    assert cli.main(["reassess", "--db", db_path, "--policy", str(POLICY_PATH),
                     "--json"]) == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["classified"] >= 1

    assert cli.main(["triage-queue", "--db", db_path]) == 0
    assert "3280001" in capsys.readouterr().out
    assert cli.main(["triage-queue", "--db", db_path, "--json"]) == 0
    assert [row["listing_id"] for row in json.loads(capsys.readouterr().out)] == [lid]

    assert cli.main(["batch-triage", "--db", db_path, "--policy", str(POLICY_PATH),
                     "--json"]) == 0
    batches = json.loads(capsys.readouterr().out)
    assert len(batches) == 1 and batches[0]["listing_ids"] == [lid]
    job_id = batches[0]["job_id"]

    assert cli.main(["work", "--db", db_path, "--policy", str(POLICY_PATH)]) == 0
    batch = json.loads(capsys.readouterr().out)
    assert batch["job_id"] == job_id
    assert batch["policy"]["version"] == _policy().version
    assert batch["items"][0]["listing_id"] == lid

    results = [{"listing_id": lid, "vertical": "salebot", "fit": 4,
                "sendability": "free", "priority": 2, "reason_codes": ["тест"],
                "first_stage": "уточнить шаблон", "risks": None}]
    monkeypatch.setattr(sys, "stdin",
                        io.StringIO(json.dumps(results, ensure_ascii=False)))
    assert cli.main(["submit-assessment", "--db", db_path, "--policy", str(POLICY_PATH),
                     "--job", str(job_id), "--file", "-"]) == 0
    assert json.loads(capsys.readouterr().out) == {"submitted": 1, "listing_ids": [lid]}

    assert cli.main(["complete-job", "--db", db_path, "--job", str(job_id)]) == 0
    out = capsys.readouterr().out
    assert f"job {job_id}" in out and "processed 1" in out

    assert cli.main(["draft-queue", "--db", db_path, "--json"]) == 0
    assert [row["listing_id"] for row in json.loads(capsys.readouterr().out)] == [lid]

    proposal = tmp_path / "proposal.json"
    proposal.write_text(json.dumps({
        "text": "Возьмусь, опыт с Salebot есть", "price": 4000,
        "assumptions": "опыт есть", "proof_ids": ["kwork:3281213"]},
        ensure_ascii=False), encoding="utf-8")
    assert cli.main(["save-proposal", "--db", db_path, "--policy", str(POLICY_PATH),
                     "--listing-id", str(lid), "--file", str(proposal)]) == 0
    saved = json.loads(capsys.readouterr().out)
    assert saved["proposal_id"] and saved["version"] == 1
    assert saved["proof_ids"] == ["kwork:3281213"]

    # no pending triage work left
    assert cli.main(["work", "--db", db_path, "--policy", str(POLICY_PATH)]) == 0
    assert json.loads(capsys.readouterr().out) == {"items": []}


def test_cli_detail_and_fail_job(tmp_path, capsys):
    db_path = str(tmp_path / "cli-detail.db")
    assert cli.main(["init", "--db", db_path, "--policy", str(POLICY_PATH)]) == 0
    capsys.readouterr()
    conn = db.connect(db_path)
    lid, _ = service.get_or_create_listing(
        conn, source="kwork", external_id="3280002",
        url="https://kwork.ru/projects/3280002/view",
        title="Сделать бота", text="коротко")
    job_id = service.request_detail(conn, lid, reason="мало текста")
    lid2, _ = service.get_or_create_listing(
        conn, source="kwork", external_id="3280003",
        url="https://kwork.ru/projects/3280003/view",
        title="Ещё бот", text="коротко")
    job2 = service.request_detail(conn, lid2, reason="мало текста")
    conn.commit()
    conn.close()

    assert cli.main(["work", "--db", db_path, "--kind", "detail"]) == 0
    batch = json.loads(capsys.readouterr().out)
    assert batch["kind"] == "detail" and batch["items"][0]["listing_id"] == lid

    detail = tmp_path / "detail.json"
    detail.write_text(json.dumps({"text": "полное описание заказа"}, ensure_ascii=False),
                      encoding="utf-8")
    assert cli.main(["submit-detail", "--db", db_path, "--job", str(job_id),
                     "--file", str(detail)]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "job_id": job_id, "listing_id": lid, "status": "done", "fields": ["text"]}

    assert cli.main(["work", "--db", db_path, "--kind", "detail"]) == 0
    capsys.readouterr()
    assert cli.main(["fail-job", "--db", db_path, "--job", str(job2),
                     "--error", "агент сломался", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "job_id": job2, "status": "pending", "attempts": 1}
    assert cli.main(["fail-job", "--db", db_path, "--job", str(job2)]) == 0
    assert "pending" in capsys.readouterr().out


def test_cli_submit_assessment_error_rolls_back(tmp_path, capsys):
    db_path = str(tmp_path / "cli-rollback.db")
    assert cli.main(["init", "--db", db_path, "--policy", str(POLICY_PATH)]) == 0
    capsys.readouterr()
    conn = db.connect(db_path)
    lid, _ = service.get_or_create_listing(
        conn, source="kwork", external_id="3280009",
        url="https://kwork.ru/projects/3280009/view",
        title="Создать бота поддержки в Salebot", text="описание")
    importer.apply_policy_and_duplicates(conn, _policy())
    conn.commit()
    conn.close()

    assert cli.main(["batch-triage", "--db", db_path, "--policy", str(POLICY_PATH),
                     "--json"]) == 0
    job_id = json.loads(capsys.readouterr().out)[0]["job_id"]
    assert cli.main(["work", "--db", db_path, "--policy", str(POLICY_PATH)]) == 0
    capsys.readouterr()

    path = tmp_path / "mixed.json"
    path.write_text(json.dumps([
        {"listing_id": lid, "vertical": "salebot", "fit": 4, "sendability": "free",
         "priority": 2, "reason_codes": ["тест"], "first_stage": "шаг", "risks": None},
        {"vertical": "salebot"},  # no listing_id: the whole batch must roll back
    ], ensure_ascii=False), encoding="utf-8")
    assert cli.main(["submit-assessment", "--db", db_path, "--policy", str(POLICY_PATH),
                     "--job", str(job_id), "--file", str(path)]) == 1
    assert "listing_id" in capsys.readouterr().err

    conn = db.connect(db_path)
    assert conn.execute(
        "SELECT COUNT(*) FROM assessment WHERE source = 'agent'").fetchone()[0] == 0
    assert conn.execute("SELECT status FROM job WHERE id = ?",
                        (job_id,)).fetchone()[0] == "running"
    conn.close()
