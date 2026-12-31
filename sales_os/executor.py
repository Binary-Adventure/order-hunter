"""Send executor for Sales OS MVP-3 (MA-087, part A): the assist → execute
pipeline over response rows.

Nothing here commits: every function writes through the caller's connection,
and the CLI (or a test) owns the transaction. evaluate_send is the pure read
side; prepare_send / begin_send / mark_* advance one response through
ready → sending → sent / failed / reconcile, and auto_send_tick drives the
whole loop behind the execute flag. sales_os.followups and sales_os.alerts
are the part B halves of mark_sent.
"""

import json
import secrets
import sqlite3
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from sales_os import alerts, followups
from sales_os.db import utc_now
from sales_os.policy import Policy
from sales_os.service import add_response, record_event

_SENT_STATUSES = ("sent", "replied", "qualified", "won", "lost")


class ExecutorError(Exception):
    """Base class for send-pipeline failures."""


class SendBlocked(ExecutorError):
    """The listing is not sendable right now, or the automation is off."""


class SendConflict(ExecutorError):
    """The response row is not in the state this call expected."""


class ValidationError(ExecutorError):
    """A call argument does not match the executor contract."""


def _ts(value: str | datetime | None) -> str:
    """Canonical store timestamp: None means now; a naive datetime is UTC already."""
    if value is None:
        return utc_now()
    if isinstance(value, datetime):
        moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value)


def _quota(conn: sqlite3.Connection, policy: Policy) -> tuple[int, int]:
    """Auto-send quota for today: execute-mode responses already proven sent."""
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    used = conn.execute(
        "SELECT COUNT(*) FROM response WHERE send_mode = 'execute'"
        " AND status IN ('sent', 'replied', 'qualified', 'won', 'lost')"
        " AND substr(sent_at, 1, 10) = ?", (today,)).fetchone()[0]
    return used, max(0, policy.rules["max_auto_per_day"] - used)


def evaluate_send(conn: sqlite3.Connection, listing_id, policy: Policy) -> dict:
    """Pure read-side send guard: why this listing may (not) be responded to,
    and whether the automation may click send on its own. Changes nothing."""
    reasons: list[str] = []
    listing = conn.execute("SELECT * FROM listing WHERE id = ?", (listing_id,)).fetchone()
    row = dict(listing) if listing is not None else {}
    vertical = row.get("vertical")
    decision = fit = priority = sendability = None
    proposal = response = None
    if listing is None:
        reasons.append("listing_not_found")
    else:
        if row["policy_version"] != policy.version:
            reasons.append("policy_version_stale")
        if row["state"] in ("closed", "expired"):
            reasons.append("listing_closed")
        if row["review_state"] == "skipped":
            reasons.append("listing_skipped")
        assessment = conn.execute(
            "SELECT * FROM assessment WHERE listing_id = ? AND policy_version = ?"
            " ORDER BY CASE source WHEN 'agent' THEN 0 ELSE 1 END, id DESC LIMIT 1",
            (listing_id, row["policy_version"])).fetchone()
        if assessment is None:
            reasons.append("no_assessment")
        else:
            decision = assessment["decision"]
            vertical = assessment["vertical"] or vertical
            fit = assessment["fit"]
            priority = assessment["priority"]
            if decision not in ("allow", "extra_fit"):
                reasons.append(f"decision:{decision}")
            vert = {v.key: v for v in policy.verticals}.get(vertical)
            if vert is None or not assessment["allowed_to_respond"]:
                reasons.append("vertical_not_allowed")
            if vert is not None and vert.review_required and row["review_state"] != "triaged":
                reasons.append("review_required")
            if vert is not None and vert.acceptance_template_required and conn.execute(
                "SELECT 1 FROM assessment WHERE listing_id = ? AND policy_version = ?"
                " AND source = 'agent' AND first_stage IS NOT NULL AND TRIM(first_stage) != ''"
                " LIMIT 1", (listing_id, row["policy_version"])).fetchone() is None:
                reasons.append("acceptance_template_required")
        sendability = row.get("sendability") or "unknown"
        if sendability == "paid":
            reasons.append("paid_responses_forbidden")
        elif sendability != "free":
            reasons.append(f"sendability_{sendability}")
        proposal = conn.execute(
            "SELECT * FROM proposal WHERE listing_id = ? AND text IS NOT NULL"
            " AND TRIM(text) != '' ORDER BY version DESC LIMIT 1", (listing_id,)).fetchone()
        if proposal is None:
            reasons.append("no_proposal")
        response = conn.execute(
            "SELECT * FROM response WHERE listing_id = ?", (listing_id,)).fetchone()
        if response is not None:
            if response["status"] == "sending":
                reasons.append("send_in_progress")
            elif response["status"] in _SENT_STATUSES:
                reasons.append("already_responded")
            if response["reconcile_required"]:
                reasons.append("reconcile_required")
    used, quota_left = _quota(conn, policy)
    auto_send_reasons: list[str] = []
    if policy.automation.mode != "execute":
        auto_send_reasons.append("execute_mode_disabled")
    if not policy.automation.auto_send_enabled:
        auto_send_reasons.append("auto_send_disabled")
    if quota_left == 0:
        auto_send_reasons.append("quota_exhausted")
    if sendability is not None and sendability != "free":
        auto_send_reasons.append(f"sendability_{sendability}")
    return {
        "eligible": not reasons,
        "reasons": reasons,
        "auto_send_allowed": not reasons and not auto_send_reasons,
        "auto_send_reasons": auto_send_reasons,
        "listing_id": listing_id,
        "source": row.get("source"),
        "external_id": row.get("external_id"),
        "url": row.get("url"),
        "title": row.get("title"),
        "state": row.get("state"),
        "review_state": row.get("review_state"),
        "vertical": vertical,
        "decision": decision,
        "fit": fit if fit is not None else row.get("fit"),
        "sendability": sendability,
        "priority": priority if priority is not None else row.get("priority"),
        "policy_version": row.get("policy_version"),
        "proposal_id": proposal["id"] if proposal is not None else None,
        "proposal_version": proposal["version"] if proposal is not None else None,
        "response_status": response["status"] if response is not None else None,
        "response_id": response["id"] if response is not None else None,
        "send_mode": response["send_mode"] if response is not None else None,
        "quota_used_today": used,
        "quota_left": quota_left,
    }


def _chosen_proposal(conn: sqlite3.Connection, listing_id, proposal_id) -> sqlite3.Row:
    """The proposal to send: an explicit id (validated) or the latest version with text."""
    if proposal_id is not None:
        row = conn.execute(
            "SELECT * FROM proposal WHERE id = ? AND listing_id = ?",
            (proposal_id, listing_id)).fetchone()
        if row is None or not (row["text"] or "").strip():
            raise ValidationError(f"proposal {proposal_id!r} has no text for listing {listing_id}")
        return row
    row = conn.execute(
        "SELECT * FROM proposal WHERE listing_id = ? AND text IS NOT NULL AND TRIM(text) != ''"
        " ORDER BY version DESC LIMIT 1", (listing_id,)).fetchone()
    if row is None:  # evaluate_send already refused the listing; guard for direct calls
        raise SendBlocked("no_proposal")
    return row


def _response_by_listing(conn: sqlite3.Connection, listing_id) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM response WHERE listing_id = ?", (listing_id,)).fetchone()
    if row is None:
        raise SendConflict("no response")
    return row


def _proposal_for_response(conn: sqlite3.Connection, response: sqlite3.Row) -> sqlite3.Row | None:
    """The response's proposal, or the listing's latest proposal with text."""
    if response["proposal_id"] is not None:
        row = conn.execute(
            "SELECT * FROM proposal WHERE id = ?", (response["proposal_id"],)).fetchone()
        if row is not None:
            return row
    return conn.execute(
        "SELECT * FROM proposal WHERE listing_id = ? AND text IS NOT NULL AND TRIM(text) != ''"
        " ORDER BY version DESC LIMIT 1", (response["listing_id"],)).fetchone()


def _send_packet(listing: sqlite3.Row, response: sqlite3.Row,
                 proposal: sqlite3.Row | None, status: str, checks: dict) -> dict:
    """The JSON-ready packet a sender (human or subprocess) consumes."""
    prop = dict(proposal) if proposal is not None else {}
    return {
        "listing_id": listing["id"],
        "response_id": response["id"],
        "send_key": response["send_key"],
        "send_mode": response["send_mode"],
        "channel": listing["source"],
        "url": listing["url"],
        "title": listing["title"],
        "text": prop.get("text"),
        "price": prop.get("price"),
        "currency": prop.get("currency"),
        "proposal_id": prop.get("id"),
        "proposal_version": prop.get("version"),
        "status": status,
        "checks": checks,
    }


def prepare_send(conn: sqlite3.Connection, listing_id, policy: Policy, *,
                 mode: str = "assist", proposal_id=None, now=None) -> dict:
    """Stage a ready packet for one listing; idempotent while the stored
    response is already ready on the same proposal."""
    if mode not in ("assist", "execute"):
        raise ValidationError(f"mode must be 'assist' or 'execute': {mode!r}")
    if mode == "execute" and (policy.automation.mode != "execute"
                              or not policy.automation.auto_send_enabled):
        raise SendBlocked("execute_mode_disabled")
    now = _ts(now)
    checks = evaluate_send(conn, listing_id, policy)
    if not checks["eligible"]:
        raise SendBlocked("; ".join(checks["reasons"]))
    listing = conn.execute("SELECT * FROM listing WHERE id = ?", (listing_id,)).fetchone()
    proposal = _chosen_proposal(conn, listing_id, proposal_id)
    response = conn.execute(
        "SELECT * FROM response WHERE listing_id = ?", (listing_id,)).fetchone()
    if (response is not None and response["status"] == "ready"
            and response["proposal_id"] == proposal["id"] and response["send_key"]):
        return _send_packet(listing, response, proposal, response["status"], checks)
    send_key = secrets.token_hex(16)
    if response is None:
        rid = add_response(conn, listing_id, channel=listing["source"], status="ready",
                           is_offer=1, proposal_id=proposal["id"], sent_at=None)
        conn.execute(
            "UPDATE response SET send_key = ?, send_mode = ?, updated_at = ? WHERE id = ?",
            (send_key, mode, now, rid))
    else:
        rid = response["id"]
        conn.execute(
            "UPDATE response SET status = 'ready', send_key = ?, send_mode = ?,"
            " proposal_id = ?, receipt = NULL, reconcile_required = 0,"
            " last_attempt_at = NULL, updated_at = ? WHERE id = ?",
            (send_key, mode, proposal["id"], now, rid))
    record_event(conn, "response", rid, "status_changed", now, actor="executor",
                 data={"phase": "ready", "send_mode": mode, "send_key": send_key,
                       "proposal_id": proposal["id"]},
                 dedupe_key=f"response:{rid}:ready:{send_key}")
    response = conn.execute("SELECT * FROM response WHERE id = ?", (rid,)).fetchone()
    return _send_packet(listing, response, proposal, "ready", checks)


def begin_send(conn: sqlite3.Connection, listing_id, send_key, policy: Policy, *,
               now=None) -> dict:
    """Flip a ready packet to sending; the send_key proves the caller holds
    the very packet that was prepared."""
    response = _response_by_listing(conn, listing_id)
    if response["send_key"] != send_key:
        raise SendConflict("send_key mismatch")
    if response["status"] != "ready":
        raise SendConflict(f"response status is {response['status']}")
    checks = evaluate_send(conn, listing_id, policy)
    if not checks["eligible"]:
        raise SendBlocked("; ".join(checks["reasons"]))
    if response["send_mode"] == "execute" and (policy.automation.mode != "execute"
                                               or not policy.automation.auto_send_enabled):
        raise SendBlocked("execute_mode_disabled")
    now = _ts(now)
    conn.execute(
        "UPDATE response SET status = 'sending', last_attempt_at = ?, reconcile_required = 0,"
        " updated_at = ? WHERE id = ?", (now, now, response["id"]))
    record_event(conn, "response", response["id"], "status_changed", now, actor="executor",
                 data={"phase": "sending", "send_key": send_key},
                 dedupe_key=f"response:{response['id']}:sending:{send_key}")
    response = conn.execute(
        "SELECT * FROM response WHERE id = ?", (response["id"],)).fetchone()
    listing = conn.execute("SELECT * FROM listing WHERE id = ?", (listing_id,)).fetchone()
    return _send_packet(listing, response, _proposal_for_response(conn, response),
                        "sending", checks)


def mark_sent(conn: sqlite3.Connection, listing_id, send_key, *, receipt, policy: Policy,
              now=None) -> dict:
    """Record a delivered response: status sent, followup scheduled, alert queued."""
    if not isinstance(receipt, str) or not receipt.strip():
        raise ValidationError("receipt must be a non-empty string")
    response = _response_by_listing(conn, listing_id)
    if response["send_key"] != send_key:
        raise SendConflict("send_key mismatch")
    if response["status"] == "sent":  # idempotent replay: no second event or followup
        follow = conn.execute(
            "SELECT id FROM followup WHERE response_id = ? ORDER BY id LIMIT 1",
            (response["id"],)).fetchone()
        return {"listing_id": listing_id, "response_id": response["id"], "status": "sent",
                "sent_at": response["sent_at"], "receipt": response["receipt"],
                "send_key": send_key,
                "followup_id": follow[0] if follow is not None else None}
    if response["status"] != "sending":
        raise SendConflict(f"response status is {response['status']}")
    now = _ts(now)
    listing = conn.execute("SELECT * FROM listing WHERE id = ?", (listing_id,)).fetchone()
    conn.execute(
        "UPDATE response SET status = 'sent', sent_at = ?, receipt = ?, reconcile_required = 0,"
        " updated_at = ? WHERE id = ?", (now, receipt, now, response["id"]))
    record_event(conn, "response", response["id"], "sent", now, actor="executor",
                 data={"send_key": send_key, "receipt": receipt, "channel": listing["source"],
                       "send_mode": response["send_mode"],
                       "proposal_id": response["proposal_id"]},
                 dedupe_key=f"response:{response['id']}:sent:{send_key}")
    followup = followups.schedule_followup(
        conn, response["id"], listing_id, now, source=listing["source"], policy=policy)
    alert_text = (f"Отправлен отклик: {listing['title']} | {listing['source']}"
                  f" {listing['external_id']} | {listing['url']} | receipt: {receipt}")
    queued = alerts.enqueue_alert(
        conn, f"sent:{listing_id}:{send_key}", alert_text, policy=policy)
    return {"listing_id": listing_id, "response_id": response["id"], "status": "sent",
            "sent_at": now, "receipt": receipt, "send_key": send_key,
            "followup_id": followup["id"], "alert_queued": bool(queued)}


def mark_failed(conn: sqlite3.Connection, listing_id, send_key, *, reason,
                now=None) -> dict:
    """A prepared or sending packet that could not be delivered at all."""
    if not isinstance(reason, str):
        raise ValidationError("reason must be a string")
    response = _response_by_listing(conn, listing_id)
    if response["send_key"] != send_key:
        raise SendConflict("send_key mismatch")
    if response["status"] not in ("ready", "sending"):
        raise SendConflict(f"response status is {response['status']}")
    now = _ts(now)
    conn.execute(
        "UPDATE response SET status = 'failed', note = ?, reconcile_required = 0,"
        " updated_at = ? WHERE id = ?", (reason, now, response["id"]))
    record_event(conn, "response", response["id"], "status_changed", now, actor="executor",
                 data={"phase": "failed", "reason": reason, "send_key": send_key},
                 dedupe_key=f"response:{response['id']}:failed:{send_key}")
    return {"listing_id": listing_id, "response_id": response["id"], "status": "failed",
            "reason": reason}


def mark_unknown(conn: sqlite3.Connection, listing_id, send_key, *,
                 reason="outcome unknown", now=None) -> dict:
    """A send that neither succeeded nor clearly failed: stays sending and
    flags reconcile_required for the human loop."""
    response = _response_by_listing(conn, listing_id)
    if response["send_key"] != send_key:
        raise SendConflict("send_key mismatch")
    if response["status"] != "sending":
        raise SendConflict(f"response status is {response['status']}")
    now = _ts(now)
    conn.execute(
        "UPDATE response SET reconcile_required = 1, note = ?, updated_at = ? WHERE id = ?",
        (reason, now, response["id"]))
    record_event(conn, "response", response["id"], "status_changed", now, actor="executor",
                 data={"phase": "reconcile_needed", "reason": reason, "send_key": send_key},
                 dedupe_key=f"response:{response['id']}:unknown:{send_key}")
    return {"listing_id": listing_id, "response_id": response["id"], "status": "sending",
            "reconcile_required": 1, "reason": reason}


def reconcile_send(conn: sqlite3.Connection, listing_id, resolution, *, receipt=None,
                   reason=None, policy: Policy, now=None) -> dict:
    """Resolve a reconcile_required send by hand: mark it sent or failed."""
    if resolution not in ("sent", "failed"):
        raise ValidationError(f"resolution must be 'sent' or 'failed': {resolution!r}")
    response = _response_by_listing(conn, listing_id)
    if response["status"] != "sending":
        raise SendConflict(f"response status is {response['status']}")
    if resolution == "sent":
        return mark_sent(conn, listing_id, response["send_key"],
                         receipt=receipt or "reconciled: sent", policy=policy, now=now)
    now = _ts(now)
    note = reason or "reconciled: not sent"
    conn.execute(
        "UPDATE response SET status = 'failed', reconcile_required = 0, note = ?,"
        " updated_at = ? WHERE id = ?", (note, now, response["id"]))
    record_event(conn, "response", response["id"], "status_changed", now, actor="executor",
                 data={"phase": "failed", "reason": note, "send_key": response["send_key"],
                       "reconciled": True},
                 dedupe_key=f"response:{response['id']}:reconciled_failed:{response['send_key']}")
    return {"listing_id": listing_id, "response_id": response["id"], "status": "failed",
            "reason": note}


def list_stale_sends(conn: sqlite3.Connection, policy: Policy, *, now=None) -> list[dict]:
    """Sending responses that need a human look: flagged for reconcile, never
    attempted, or attempted longer than stale_send_minutes ago."""
    now = _ts(now)
    cutoff = (datetime.strptime(now, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
              - timedelta(minutes=policy.automation.stale_send_minutes)
              ).strftime("%Y-%m-%dT%H:%M:%SZ")
    return [dict(row) for row in conn.execute(
        "SELECT l.id AS listing_id, r.id AS response_id, l.source, l.external_id, l.title,"
        " l.url, r.send_key, r.last_attempt_at, r.reconcile_required, r.note, r.sent_at"
        " FROM response r JOIN listing l ON l.id = r.listing_id"
        " WHERE r.status = 'sending' AND (r.reconcile_required = 1 OR r.last_attempt_at IS NULL"
        " OR r.last_attempt_at < ?) ORDER BY r.id", (cutoff,))]


def subprocess_executor(cmd: str, timeout: int = 300) -> Callable[[dict], str]:
    """Build a sender that pipes the packet as JSON to `cmd` and returns the
    receipt: the stdout as-is for plain text or non-object JSON, the "receipt"
    field of a JSON object answer — and an error when an object answer comes
    without a receipt (a dry-run report must never pose as one)."""
    def send(packet: dict) -> str:
        try:
            proc = subprocess.run(
                cmd, shell=True, input=json.dumps(packet, ensure_ascii=False),
                capture_output=True, text=True, encoding="utf-8", timeout=timeout,
                check=False)
        except subprocess.TimeoutExpired as e:
            raise RuntimeError(f"executor timed out after {timeout}s: {cmd}") from e
        if proc.returncode != 0:
            raise RuntimeError(
                f"executor failed with rc={proc.returncode}: {(proc.stderr or '').strip()}")
        stdout = (proc.stdout or "").strip()
        if not stdout:
            raise RuntimeError("executor produced no output")
        try:
            parsed = json.loads(stdout)
        except ValueError:
            return stdout
        if not isinstance(parsed, dict):
            return stdout  # a bare JSON string/number stays a plain-text receipt
        receipt = parsed.get("receipt")
        if not isinstance(receipt, str) or not receipt.strip():
            # a JSON object is an executor's structured answer (e.g. a dry-run
            # report): without a receipt it must never pose as one
            raise RuntimeError("executor returned no receipt")
        return receipt
    return send


def auto_send_tick(conn: sqlite3.Connection, policy: Policy, *, execute=False,
                   executor: Callable | None = None, limit=None, now=None) -> dict:
    """Plan (and optionally run) the auto-send batch: listings with a sendable
    proposal and no live response. execute=False only reads (the plan shows
    what assist would send); execute=True sends through `executor` while the
    quota lasts, and every executor failure parks its response for reconcile."""
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int)
                              or limit < 0):
        raise ValidationError(f"limit must be a non-negative integer: {limit!r}")
    now = _ts(now)
    verticals = {v.key: v for v in policy.verticals}
    planned: list[dict] = []
    skipped: list[dict] = []
    # unlike the draft queue (no proposal yet), candidates here already carry
    # a proposal with text; a failed response leaves the listing in play
    candidates = conn.execute(
        "SELECT l.id AS listing_id FROM listing l"
        " WHERE EXISTS (SELECT 1 FROM proposal p WHERE p.listing_id = l.id"
        "  AND p.text IS NOT NULL AND TRIM(p.text) != '')"
        " AND NOT EXISTS (SELECT 1 FROM response r WHERE r.listing_id = l.id"
        "  AND r.status != 'failed')"
        " ORDER BY COALESCE(l.priority, 0) DESC, l.id LIMIT ?",
        (1000 if limit is None else limit,)).fetchall()
    for row in candidates:
        checks = evaluate_send(conn, row["listing_id"], policy)
        if checks["decision"] != "allow":  # extra-fit verticals never auto-send
            continue
        vert = verticals.get(checks["vertical"])
        if checks["eligible"] and vert is not None and vert.auto_send:
            planned.append(checks)  # mode and quota gate only the execute loop
        else:
            skipped.append({"listing_id": row["listing_id"], "reasons": checks["reasons"],
                            "auto_send_reasons": checks["auto_send_reasons"],
                            "reason": (checks["reasons"] or checks["auto_send_reasons"]
                                       or [None])[0]})
    if not execute:
        used, quota_left = _quota(conn, policy)
        return {"mode": policy.automation.mode, "execute": False, "planned": planned,
                "skipped": skipped, "sent": [], "quota_used_today": used,
                "quota_left": quota_left}
    if policy.automation.mode != "execute" or not policy.automation.auto_send_enabled:
        raise SendBlocked("execute_mode_disabled")
    if executor is None:
        raise ValidationError("executor is required for execute")
    sent: list[dict] = []
    for checks in planned:
        listing_id = checks["listing_id"]
        # re-check before every send: earlier sends move the quota and the guards
        fresh = evaluate_send(conn, listing_id, policy)
        if not fresh["eligible"] or not fresh["auto_send_allowed"]:
            skipped.append({"listing_id": listing_id, "reasons": fresh["reasons"],
                            "auto_send_reasons": fresh["auto_send_reasons"],
                            "reason": (fresh["reasons"] or fresh["auto_send_reasons"]
                                       or [None])[0]})
            continue
        packet = prepare_send(conn, listing_id, policy, mode="execute", now=now)
        packet = begin_send(conn, listing_id, packet["send_key"], policy, now=now)
        try:
            raw = executor(packet)
            receipt = raw.get("receipt") if isinstance(raw, dict) else raw
            if not isinstance(receipt, str) or not receipt.strip():
                raise RuntimeError("executor returned no receipt")
            sent.append(mark_sent(conn, listing_id, packet["send_key"], receipt=receipt,
                                  policy=policy, now=now))
        except Exception as e:  # noqa: BLE001 — any executor failure leaves the outcome unknown
            unknown = mark_unknown(conn, listing_id, packet["send_key"],
                                   reason=f"{type(e).__name__}: {e}", now=now)
            skipped.append({"listing_id": listing_id, "reasons": ["executor_error"],
                            "response_id": unknown["response_id"],
                            "reason": "executor_error"})
    used, quota_left = _quota(conn, policy)
    return {"mode": policy.automation.mode, "execute": True, "planned": planned,
            "skipped": skipped, "sent": sent, "quota_used_today": used,
            "quota_left": quota_left}
