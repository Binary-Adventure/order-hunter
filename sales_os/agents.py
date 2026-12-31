"""Agent work layer for Sales OS MVP-2 (MA-087, part B): triage batches, agent
assessments, detail fetches and proposal drafts.

Nothing here commits: every function writes through the caller's connection,
and the CLI (or a test) owns the transaction. A malformed job, result or
payload raises ValidationError before anything is applied; complete_job raises
IncompleteBatch and leaves the triage job running for another attempt.
"""

import json
import sqlite3

from sales_os import queries
from sales_os.db import utc_now
from sales_os.policy import Policy, is_extra_fit
from sales_os.service import record_event

BATCH_MAX = 20
DEFAULT_BATCH_SIZE = 15
MAX_ATTEMPTS = 3
SENDABILITY_VALUES = ("free", "paid", "unknown", "inaccessible")

_TEXT_LIMIT = 4000
_ASSESSMENT_KEYS = frozenset((
    "vertical", "fit", "sendability", "priority", "reason_codes",
    "first_stage", "risks", "fit_axes",
))
_ASSESSMENT_REQUIRED = ("vertical", "fit", "sendability", "priority",
                        "reason_codes", "first_stage", "risks")
_DETAIL_KEYS = frozenset(("text", "title", "budget_text", "deadline_at", "note"))
_PROPOSAL_KEYS = frozenset(("text", "price", "currency", "assumptions", "proof_ids", "notes"))
_CURRENCIES = ("RUB", "USD", "EUR")
_TRIAGE_INSTRUCTIONS = (
    "return JSON results with listing_id, vertical, fit, sendability, priority,"
    " reason_codes, first_stage, risks, fit_axes"
)


class AgentError(Exception):
    """Base class for agent-contract failures."""


class ValidationError(AgentError):
    """A job, result or payload does not match the agent contract."""


class IncompleteBatch(AgentError):
    """A triage job cannot be completed: some assessments are missing."""


def _payload(row: sqlite3.Row) -> dict:
    """Job payload as a dict; a malformed or non-object payload reads as empty."""
    try:
        data = json.loads(row["payload"])
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _listing_row(conn: sqlite3.Connection, listing_id) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM listing WHERE id = ?", (listing_id,)).fetchone()
    if row is None:
        raise ValidationError(f"listing not found: {listing_id!r}")
    return row


def _latest_assessment(conn: sqlite3.Connection, listing_id: int,
                       policy_version: str | None) -> sqlite3.Row | None:
    """Latest assessment for the listing's policy version, agent over policy;
    a NULL policy version falls back to the latest assessment of any version."""
    rows = conn.execute(
        "SELECT * FROM assessment WHERE listing_id = ? ORDER BY id", (listing_id,)
    ).fetchall()
    if policy_version is not None:
        rows = [r for r in rows if r["policy_version"] == policy_version]
    agent_rows = [r for r in rows if r["source"] == "agent"]
    return agent_rows[-1] if agent_rows else (rows[-1] if rows else None)


def _reason_codes(row: sqlite3.Row | None) -> list:
    if row is None or not row["reason_codes"]:
        return []
    try:
        codes = json.loads(row["reason_codes"])
    except (TypeError, ValueError):
        return []
    return codes if isinstance(codes, list) else []


def _listing_context(conn: sqlite3.Connection, listing_id) -> dict:
    """Everything an agent needs about one listing, fit for a JSON payload."""
    row = _listing_row(conn, listing_id)
    duplicates = conn.execute(
        "SELECT external_id FROM listing WHERE id IN ("
        " SELECT listing_b_id FROM duplicate_link WHERE listing_a_id = ?"
        " UNION SELECT listing_a_id FROM duplicate_link WHERE listing_b_id = ?)"
        " ORDER BY id",
        (row["id"], row["id"])).fetchall()
    assessment = _latest_assessment(conn, row["id"], row["policy_version"])
    text = row["text"]
    return {
        "listing_id": row["id"],
        "source": row["source"],
        "external_id": row["external_id"],
        "url": row["url"],
        "title": row["title"],
        "text": text if text is None else text[:_TEXT_LIMIT],
        "budget_text": row["budget_text"],
        "category": row["category"],
        "state": row["state"],
        "review_state": row["review_state"],
        "vertical": row["vertical"],
        "extra_fit": row["extra_fit"],
        "fit": row["fit"],
        "sendability": row["sendability"],
        "priority": row["priority"],
        "policy_version": row["policy_version"],
        "policy_decision": assessment["decision"] if assessment is not None else None,
        "reason_codes": _reason_codes(assessment),
        "published_at": row["published_at"],
        "deadline_at": row["deadline_at"],
        "duplicate_of": [item["external_id"] for item in duplicates],
    }


def _policy_snapshot(policy: Policy) -> dict:
    """The policy facts an agent needs to judge a batch, keywords excluded."""
    return {
        "version": policy.version,
        "rules": dict(policy.rules),
        "verticals": [
            {"key": v.key, "title": v.title, "core": v.core,
             "allowed_to_respond": v.allowed_to_respond, "auto_send": v.auto_send,
             "acceptance_template_required": v.acceptance_template_required,
             "review_required": v.review_required}
            for v in policy.verticals
        ],
    }


def _busy_triage_ids(conn: sqlite3.Connection) -> set[int]:
    """Listing ids already covered by a pending or running triage job."""
    busy: set[int] = set()
    for row in conn.execute(
        "SELECT payload FROM job WHERE kind = 'triage'"
        " AND status IN ('pending', 'running')"
    ):
        ids = _payload(row).get("listing_ids")
        if isinstance(ids, list):
            busy.update(lid for lid in ids
                        if isinstance(lid, int) and not isinstance(lid, bool))
    return busy


def create_triage_batches(conn: sqlite3.Connection, policy: Policy, *,
                          size: int = DEFAULT_BATCH_SIZE,
                          limit: int | None = None) -> list[dict]:
    """Cut the triage queue into pending triage jobs of at most `size` listings.

    `limit` caps how many fresh listings are batched in this call; listings
    already inside a pending or running triage job are never re-batched.
    """
    if isinstance(size, bool) or not isinstance(size, int):
        raise ValidationError(f"size must be an integer: {size!r}")
    if not 1 <= size <= BATCH_MAX:
        raise ValidationError(f"size must be 1..{BATCH_MAX}: {size!r}")
    if limit is not None and (
            isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
        raise ValidationError(f"limit must be a non-negative integer: {limit!r}")
    busy = _busy_triage_ids(conn)
    ids = [row["listing_id"] for row in queries.triage_queue(conn, limit=100000)
           if row["listing_id"] not in busy]
    if limit is not None:
        ids = ids[:limit]
    batches: list[dict] = []
    now = utc_now()
    for start in range(0, len(ids), size):
        chunk = ids[start:start + size]
        cur = conn.execute(
            "INSERT INTO job (kind, payload, status, attempts, created_at, updated_at)"
            " VALUES ('triage', ?, 'pending', 0, ?, ?)",
            (json.dumps({"listing_ids": chunk, "policy_version": policy.version},
                        ensure_ascii=False), now, now))
        batches.append({"job_id": cur.lastrowid, "listing_ids": chunk, "size": len(chunk)})
    return batches


def claim_work_batch(conn: sqlite3.Connection, kind: str = "triage", *, policy=None,
                     limit: int = DEFAULT_BATCH_SIZE) -> dict | None:
    """Claim pending work as a JSON-ready batch; None when nothing is pending.

    triage claims the single oldest job (an agent answers it in one run);
    detail claims up to `limit` oldest jobs and shares one listing context
    per listing, whatever jobs point at it.
    """
    if kind not in ("triage", "detail"):
        raise ValidationError(f"unknown job kind: {kind!r}")
    now = utc_now()
    if kind == "triage":
        row = conn.execute(
            "SELECT * FROM job WHERE kind = 'triage' AND status = 'pending'"
            " ORDER BY id LIMIT 1").fetchone()
        if row is None:
            return None
        conn.execute(
            "UPDATE job SET status = 'running', attempts = attempts + 1, updated_at = ?"
            " WHERE id = ?", (now, row["id"]))
        payload = _payload(row)
        items = [{
            "job_id": row["id"],
            "listing_id": lid,
            **_listing_context(conn, lid),
            "instructions": _TRIAGE_INSTRUCTIONS,
        } for lid in payload.get("listing_ids") or []]
        return {
            "kind": "triage",
            "job_id": row["id"],
            "policy_version": payload.get("policy_version"),
            "policy": _policy_snapshot(policy) if policy is not None else None,
            "items": items,
        }
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValidationError(f"limit must be an integer: {limit!r}")
    limit = max(1, min(limit, BATCH_MAX))
    rows = conn.execute(
        "SELECT * FROM job WHERE kind = 'detail' AND status = 'pending'"
        " ORDER BY id LIMIT ?", (limit,)).fetchall()
    if not rows:
        return None
    contexts: dict[int, dict | None] = {}
    items: list[dict] = []
    job_ids: list[int] = []
    for row in rows:
        conn.execute(
            "UPDATE job SET status = 'running', attempts = attempts + 1, updated_at = ?"
            " WHERE id = ?", (now, row["id"]))
        job_ids.append(row["id"])
        payload = _payload(row)
        lid = payload.get("listing_id")
        if isinstance(lid, bool) or not isinstance(lid, int):
            lid = None
        item = {"job_id": row["id"], "listing_id": lid, "reason": payload.get("reason")}
        if lid is not None and lid not in contexts:
            # a job whose listing is gone keeps its row, like queries.detail_queue
            exists = conn.execute(
                "SELECT 1 FROM listing WHERE id = ?", (lid,)).fetchone()
            contexts[lid] = _listing_context(conn, lid) if exists is not None else None
        if contexts.get(lid):
            item.update(contexts[lid])
        items.append(item)
    return {"kind": "detail", "job_ids": job_ids, "items": items}


def _checked_assessment(result, verticals: dict) -> tuple:
    """Validated assessment fields; ValidationError on any contract breach."""
    if not isinstance(result, dict):
        raise ValidationError("assessment result must be a JSON object")
    unknown = set(result) - _ASSESSMENT_KEYS
    if unknown:
        raise ValidationError(f"unknown result keys: {', '.join(sorted(unknown))}")
    missing = [key for key in _ASSESSMENT_REQUIRED if key not in result]
    if missing:
        raise ValidationError(f"missing result keys: {', '.join(missing)}")
    vertical = result["vertical"]
    if vertical is not None and (not isinstance(vertical, str) or vertical not in verticals):
        raise ValidationError(f"unknown vertical: {vertical!r}")
    fit = result["fit"]
    if isinstance(fit, bool) or not isinstance(fit, (int, float)) or not 0 <= fit <= 5:
        raise ValidationError(f"fit must be a number 0..5: {fit!r}")
    sendability = result["sendability"]
    if sendability not in SENDABILITY_VALUES:
        raise ValidationError(f"sendability must be one of: {', '.join(SENDABILITY_VALUES)}")
    priority = result["priority"]
    if isinstance(priority, bool) or not isinstance(priority, int) or not 1 <= priority <= 5:
        raise ValidationError(f"priority must be an integer 1..5: {priority!r}")
    reason_codes = result["reason_codes"]
    if not isinstance(reason_codes, list) or not all(
            isinstance(code, str) for code in reason_codes):
        raise ValidationError("reason_codes must be a list of strings")
    first_stage = result["first_stage"]
    if first_stage is not None and not isinstance(first_stage, str):
        raise ValidationError("first_stage must be a string or null")
    risks = result["risks"]
    if risks is not None and not isinstance(risks, str):
        raise ValidationError("risks must be a string or null")
    fit_axes = result.get("fit_axes", {})
    if not isinstance(fit_axes, dict):
        raise ValidationError("fit_axes must be a JSON object")
    return vertical, fit, sendability, priority, reason_codes, first_stage, risks, fit_axes


def submit_assessment(conn: sqlite3.Connection, job_id, listing_id, result, *,
                      policy: Policy) -> int:
    """Store one agent assessment for a running triage job; returns the assessment id.

    The row upserts on (listing_id, policy_version, source='agent'), so a
    resubmit overwrites in place and created_at never changes. A submission
    for an older policy version than the listing's is still stored (with its
    event) as history, but the listing row and its review_state only move
    when the listing still lives on the job's version.
    """
    job = conn.execute("SELECT * FROM job WHERE id = ?", (job_id,)).fetchone()
    if job is None:
        raise ValidationError(f"job not found: {job_id}")
    if job["kind"] != "triage":
        raise ValidationError(f"job {job_id} is not a triage job")
    if job["status"] != "running":
        raise ValidationError(f"job {job_id} is not running: {job['status']}")
    payload = _payload(job)
    policy_version = payload.get("policy_version")
    if not isinstance(policy_version, str) or not policy_version:
        raise ValidationError(f"job {job_id} payload has no policy_version")
    listing_ids = payload.get("listing_ids")
    if (isinstance(listing_id, bool) or not isinstance(listing_id, int)
            or not isinstance(listing_ids, list) or listing_id not in listing_ids):
        raise ValidationError(f"listing {listing_id!r} is not part of job {job_id}")
    listing = _listing_row(conn, listing_id)
    verticals = {v.key: v for v in policy.verticals}
    (vertical, fit, sendability, priority, reason_codes, first_stage, risks,
     fit_axes) = _checked_assessment(result, verticals)
    vert = verticals.get(vertical)
    if vert is not None and not vert.core and not (first_stage or "").strip():
        # new territory needs a first step on record before any response
        raise ValidationError(f"vertical {vertical!r} requires a non-empty first_stage")
    if vertical is None:
        decision = "skip"
    elif vert.core:
        decision = "allow" if fit >= policy.rules["fit_borderline_min"] else "ambiguous"
    else:
        decision = "extra_fit"
    allowed_to_respond = 1 if vertical else 0
    extra_fit = 1 if (vert is not None and not vert.core) else 0
    acceptance = vert.acceptance_template_required if vert is not None else 0
    review = vert.review_required if vert is not None else 0
    now = utc_now()
    conn.execute(
        "INSERT INTO assessment (listing_id, policy_version, vertical, decision, fit,"
        " allowed_to_respond, acceptance_template_required, review_required, reason_codes,"
        " notes, source, created_at, sendability, priority, fit_axes, first_stage, risks)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'agent', ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (listing_id, policy_version, source) DO UPDATE SET"
        " vertical = excluded.vertical, decision = excluded.decision, fit = excluded.fit,"
        " allowed_to_respond = excluded.allowed_to_respond,"
        " acceptance_template_required = excluded.acceptance_template_required,"
        " review_required = excluded.review_required, reason_codes = excluded.reason_codes,"
        " notes = excluded.notes, sendability = excluded.sendability,"
        " priority = excluded.priority, fit_axes = excluded.fit_axes,"
        " first_stage = excluded.first_stage, risks = excluded.risks",
        (listing_id, policy_version, vertical, decision, fit, allowed_to_respond,
         acceptance, review, json.dumps(reason_codes, ensure_ascii=False), now,
         sendability, priority, json.dumps(fit_axes, ensure_ascii=False), first_stage,
         risks))
    # the assessment row and its event are history for the job's version; the
    # listing itself only moves when it still lives on that version (a newer
    # reassess already won, a stale pending batch must not roll it back)
    if listing["policy_version"] is None or listing["policy_version"] == policy_version:
        conn.execute(
            "UPDATE listing SET vertical = ?, extra_fit = ?, policy_version = ?, fit = ?,"
            " sendability = ?, priority = ?, updated_at = ? WHERE id = ?",
            (vertical, extra_fit, policy_version, fit, sendability, priority, now,
             listing_id))
        if decision == "skip":
            new_review = "skipped"
        elif listing["review_state"] in ("new", "needs_detail"):
            new_review = "triaged"
        else:
            new_review = None
        if new_review is not None:
            conn.execute(
                "UPDATE listing SET review_state = ?, updated_at = ? WHERE id = ?",
                (new_review, now, listing_id))
    record_event(
        conn, "listing", listing_id, "assessed", now, actor="agent",
        policy_version=policy_version,
        data={"source": "agent", "decision": decision, "vertical": vertical, "fit": fit,
              "sendability": sendability, "priority": priority,
              "reason_codes": reason_codes, "first_stage": first_stage},
        dedupe_key=f"agent:assessed:{listing_id}:{policy_version}")
    row = conn.execute(
        "SELECT id FROM assessment WHERE listing_id = ? AND policy_version = ?"
        " AND source = 'agent'", (listing_id, policy_version)).fetchone()
    return row[0]


def complete_job(conn: sqlite3.Connection, job_id) -> dict:
    """Mark a running triage job done once every listing has an agent assessment.

    IncompleteBatch leaves the job running, so the missing results can still
    arrive (or the job can be failed) afterwards.
    """
    job = conn.execute("SELECT * FROM job WHERE id = ?", (job_id,)).fetchone()
    if job is None:
        raise ValidationError(f"job not found: {job_id}")
    if job["kind"] != "triage":
        raise ValidationError(f"job {job_id} is not a triage job")
    if job["status"] != "running":
        raise ValidationError(f"job {job_id} is not running: {job['status']}")
    payload = _payload(job)
    listing_ids = payload.get("listing_ids") or []
    policy_version = payload.get("policy_version")
    missing = [
        lid for lid in listing_ids
        if conn.execute(
            "SELECT 1 FROM assessment WHERE listing_id = ? AND policy_version = ?"
            " AND source = 'agent'", (lid, policy_version)).fetchone() is None
    ]
    if missing:
        raise IncompleteBatch(f"job {job_id}: missing assessments for {missing}")
    now = utc_now()
    conn.execute(
        "UPDATE job SET status = 'done', result = ?, updated_at = ? WHERE id = ?",
        (json.dumps({"listing_ids": listing_ids, "completed_at": now},
                    ensure_ascii=False), now, job_id))
    return {"job_id": job["id"], "status": "done", "processed": len(listing_ids)}


def submit_detail(conn: sqlite3.Connection, job_id, result) -> dict:
    """Apply fetched detail fields to a running detail job's listing."""
    job = conn.execute("SELECT * FROM job WHERE id = ?", (job_id,)).fetchone()
    if job is None:
        raise ValidationError(f"job not found: {job_id}")
    if job["kind"] != "detail":
        raise ValidationError(f"job {job_id} is not a detail job")
    if job["status"] != "running":
        raise ValidationError(f"job {job_id} is not running: {job['status']}")
    payload = _payload(job)
    listing_id = payload.get("listing_id")
    ids = payload.get("listing_ids")
    if listing_id is None and isinstance(ids, list) and ids:
        listing_id = ids[0]
    if isinstance(listing_id, bool) or not isinstance(listing_id, int):
        raise ValidationError(f"job {job_id} payload has no usable listing_id")
    if not isinstance(result, dict):
        raise ValidationError("result must be a JSON object")
    unknown = set(result) - _DETAIL_KEYS
    if unknown:
        raise ValidationError(f"unknown result keys: {', '.join(sorted(unknown))}")
    updates: dict[str, str] = {}
    for key, value in result.items():
        if value is None:
            continue
        if not isinstance(value, str):
            raise ValidationError(f"{key} must be a string or null")
        if value.strip():
            updates[key] = value
    if not updates:
        raise ValidationError("result has no non-empty fields")
    now = utc_now()
    assignments = ", ".join(f"{name} = ?" for name in updates)
    conn.execute(
        f"UPDATE listing SET {assignments}, updated_at = ? WHERE id = ?",
        (*updates.values(), now, listing_id))
    if "text" in updates:
        # a full text answers the open question, so the listing goes back in play
        conn.execute(
            "UPDATE listing SET review_state = 'new', updated_at = ?"
            " WHERE id = ? AND review_state = 'needs_detail'", (now, listing_id))
    record_event(
        conn, "listing", listing_id, "status_changed", now, actor="agent",
        data={"detail_job": job_id, "fields": list(updates)},
        dedupe_key=f"job:{job_id}:detail_done")
    conn.execute(
        "UPDATE job SET status = 'done', result = ?, updated_at = ? WHERE id = ?",
        (json.dumps(result, ensure_ascii=False), now, job_id))
    return {"job_id": job_id, "listing_id": listing_id, "status": "done",
            "fields": list(updates)}


def fail_job(conn: sqlite3.Connection, job_id, error: str = "") -> dict:
    """Requeue a pending/running job, or fail it for good after MAX_ATTEMPTS."""
    job = conn.execute("SELECT * FROM job WHERE id = ?", (job_id,)).fetchone()
    if job is None:
        raise ValidationError(f"job not found: {job_id}")
    if job["status"] not in ("pending", "running"):
        raise ValidationError(f"job {job_id} is already {job['status']}")
    attempts = job["attempts"]
    status = "pending" if attempts < MAX_ATTEMPTS else "failed"
    now = utc_now()
    conn.execute(
        "UPDATE job SET status = ?, result = ?, updated_at = ? WHERE id = ?",
        (status, json.dumps({"error": str(error), "failed_at": now},
                            ensure_ascii=False), now, job_id))
    return {"job_id": job["id"], "status": status, "attempts": attempts}


def save_proposal(conn: sqlite3.Connection, listing_id, payload, *,
                  policy: Policy) -> dict:
    """Store one proposal version for a listing the agents may respond to.

    The listing's latest assessment (agent over policy) must allow a response;
    extra-fit verticals also need assumptions and proof ids on record.
    """
    listing = _listing_row(conn, listing_id)
    if not isinstance(payload, dict):
        raise ValidationError("payload must be a JSON object")
    unknown = set(payload) - _PROPOSAL_KEYS
    if unknown:
        raise ValidationError(f"unknown payload keys: {', '.join(sorted(unknown))}")
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ValidationError("payload.text must be a non-empty string")
    text = text.strip()
    max_chars = policy.rules.get("proposal_max_chars", 3000)
    if len(text) > max_chars:
        raise ValidationError(f"proposal text is {len(text)} chars, max is {max_chars}")
    price = payload.get("price")
    if price is not None and (isinstance(price, bool) or not isinstance(price, int)
                              or price < 0):
        raise ValidationError(f"price must be a non-negative integer or null: {price!r}")
    currency = payload.get("currency")
    if currency is None:
        currency = "RUB"
    if currency not in _CURRENCIES:
        raise ValidationError(f"currency must be one of: {', '.join(_CURRENCIES)}")
    assumptions = payload.get("assumptions")
    if assumptions is not None and not isinstance(assumptions, str):
        raise ValidationError("assumptions must be a string or null")
    proof_ids = payload.get("proof_ids")
    if proof_ids is None:
        proof_ids = []
    if not isinstance(proof_ids, list) or not all(
            isinstance(proof, str) and proof.strip() for proof in proof_ids):
        raise ValidationError("proof_ids must be a list of non-empty strings")
    notes = payload.get("notes")
    if notes is not None and not isinstance(notes, str):
        raise ValidationError("notes must be a string or null")
    assessment = _latest_assessment(conn, listing_id, listing["policy_version"])
    decision = assessment["decision"] if assessment is not None else None
    if decision not in ("allow", "extra_fit"):
        raise ValidationError(f"listing is not allowed to respond: decision={decision}")
    vertical = listing["vertical"]
    if vertical is None and assessment is not None:
        vertical = assessment["vertical"]
    if is_extra_fit(policy, vertical) and (not (assumptions or "").strip()
                                           or not proof_ids):
        raise ValidationError(
            "an extra-fit proposal needs non-empty assumptions and proof_ids")
    version = conn.execute(
        "SELECT COALESCE(MAX(version), 0) + 1 FROM proposal WHERE listing_id = ?",
        (listing_id,)).fetchone()[0]
    now = utc_now()
    cur = conn.execute(
        "INSERT INTO proposal (listing_id, version, price, currency, text, notes,"
        " created_at, assumptions, proof_ids) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (listing_id, version, price, currency, text, notes, now, assumptions,
         json.dumps(proof_ids, ensure_ascii=False)))
    proposal_id = cur.lastrowid
    record_event(
        conn, "listing", listing_id, "drafted", now, actor="agent",
        policy_version=listing["policy_version"],
        data={"proposal_id": proposal_id, "version": version,
              "price": price, "currency": currency},
        dedupe_key=f"proposal:{proposal_id}:drafted")
    row = conn.execute("SELECT * FROM proposal WHERE id = ?",
                       (proposal_id,)).fetchone()
    saved = dict(row)
    saved["proof_ids"] = proof_ids
    saved["proposal_id"] = proposal_id
    return saved


def list_proposals(conn: sqlite3.Connection, listing_id) -> list[dict]:
    """All proposal versions of a listing, oldest first."""
    proposals = []
    for row in conn.execute(
        "SELECT * FROM proposal WHERE listing_id = ? ORDER BY version", (listing_id,)
    ):
        item = dict(row)
        try:
            proofs = json.loads(item.get("proof_ids") or "null")
        except (TypeError, ValueError):
            proofs = None
        item["proof_ids"] = proofs if isinstance(proofs, list) else []
        proposals.append(item)
    return proposals
