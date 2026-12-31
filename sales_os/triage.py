"""Deterministic policy triage: every listing gets a sendability-aware verdict.

policy_assessment is a pure function of the policy file and the listing text;
assess_all persists those verdicts: one assessment row per (listing, policy
version), the cached triage fields on the listing, and reassessment events
when the policy version moves. Nothing here commits: the caller owns the
transaction, re-runs are idempotent via the assessment UNIQUE key and event
dedupe keys.
"""

import json
import sqlite3

from sales_os.db import utc_now
from sales_os.policy import (
    SENDABILITIES,
    Policy,
    classify,
    hard_stop,
    is_extra_fit,
    sendability_for,
)
from sales_os.service import record_event

# SENDABILITIES is re-exported from policy: it is the single canonical value set.
__all__ = [
    "FIT_ALLOW",
    "FIT_EXTRA",
    "FIT_SKIP",
    "PRIORITY_BY_SENDABILITY",
    "SENDABILITIES",
    "assess_all",
    "policy_assessment",
]

PRIORITY_BY_SENDABILITY = {"free": 4, "unknown": 3, "paid": 2, "inaccessible": 1}
FIT_ALLOW = 4.0
FIT_EXTRA = 3.0
FIT_SKIP = 0.0


def policy_assessment(
    policy: Policy,
    *,
    title: str | None = None,
    text: str | None = None,
    note: str | None = None,
    source: str | None = None,
    budget_text: str | None = None,
) -> dict:
    """Verdict for one listing under the policy; pure, no DB access.

    Branches, in order: hard stop -> skip; no vertical match -> ambiguous;
    non-core vertical -> extra_fit behind human review; core vertical ->
    allow when the fit clears rules.fit_borderline_min, ambiguous otherwise.
    Priority is sendability-driven: cheap channels first, skips always last.
    """
    text_all = " ".join(part for part in (title, text, note) if part)
    sendability = sendability_for(policy, source or "unknown")
    axes = {"vertical": None, "budget_known": bool(budget_text), "source": source}
    if hard_stop(policy, text_all):
        return {
            "vertical": None,
            "decision": "skip",
            "fit": FIT_SKIP,
            "sendability": sendability,
            "priority": 1,
            "allowed_to_respond": 0,
            "acceptance_template_required": 0,
            "review_required": 0,
            "reason_codes": ["hard_stop"],
            "fit_axes": axes,
        }
    key = classify(policy, text_all)
    if key is None:
        return {
            "vertical": None,
            "decision": "ambiguous",
            "fit": None,
            "sendability": sendability,
            "priority": min(5, PRIORITY_BY_SENDABILITY[sendability]),
            "allowed_to_respond": 0,
            "acceptance_template_required": 0,
            "review_required": 0,
            "reason_codes": ["no_vertical_match"],
            "fit_axes": axes,
        }
    vertical = next(v for v in policy.verticals if v.key == key)
    common = {
        "vertical": key,
        "sendability": sendability,
        "allowed_to_respond": int(vertical.allowed_to_respond),
        "acceptance_template_required": int(vertical.acceptance_template_required),
        "review_required": int(vertical.review_required),
        "fit_axes": {**axes, "vertical": key},
    }
    if is_extra_fit(policy, key):
        return {
            **common,
            "decision": "extra_fit",
            "fit": FIT_EXTRA,
            "priority": min(5, PRIORITY_BY_SENDABILITY[sendability] + 1),
            "reason_codes": ["extra_fit_vertical"],
        }
    fit = FIT_ALLOW
    decision = "allow" if fit >= policy.rules["fit_borderline_min"] else "ambiguous"
    return {
        **common,
        "decision": decision,
        "fit": fit,
        "priority": min(5, PRIORITY_BY_SENDABILITY[sendability] + (decision == "allow")),
        "reason_codes": ["vertical:" + key] if decision == "allow" else ["no_vertical_match"],
    }


def assess_all(conn: sqlite3.Connection, policy: Policy) -> dict:
    """Assess every listing under the policy and cache the result on the row.

    Idempotent for the same policy version: assessments and events are keyed,
    listing fields are simply refreshed. Reassessment events mark listings the
    policy version moved under (open ones) and skipped extra-fit orders the new
    policy wants back — flagged for manual review, never auto-unskipped.
    """
    stats = {"classified": 0, "extra_fit": 0, "ambiguous": 0, "skip": 0,
             "reassessed": 0, "reassessed_open": 0}
    rows = conn.execute(
        "SELECT id, title, text, note, budget_text, source, state, review_state,"
        " policy_version AS old_policy_version FROM listing"
    ).fetchall()
    now = utc_now()
    for row in rows:
        verdict = policy_assessment(
            policy, title=row["title"], text=row["text"], note=row["note"],
            source=row["source"], budget_text=row["budget_text"])
        decision = verdict["decision"]
        conn.execute(
            "INSERT OR IGNORE INTO assessment"
            " (listing_id, policy_version, vertical, decision, fit, allowed_to_respond,"
            " acceptance_template_required, review_required, reason_codes, notes, source,"
            " created_at, sendability, priority, fit_axes, first_stage, risks)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'policy', ?, ?, ?, ?, NULL, NULL)",
            (row["id"], policy.version, verdict["vertical"], decision, verdict["fit"],
             verdict["allowed_to_respond"], verdict["acceptance_template_required"],
             verdict["review_required"], json.dumps(verdict["reason_codes"], ensure_ascii=False),
             now, verdict["sendability"], verdict["priority"],
             json.dumps(verdict["fit_axes"], ensure_ascii=False)))
        conn.execute(
            "UPDATE listing SET vertical = ?, extra_fit = ?, policy_version = ?, fit = ?,"
            " sendability = ?, priority = ?, updated_at = ? WHERE id = ?",
            (verdict["vertical"], int(decision == "extra_fit"), policy.version, verdict["fit"],
             verdict["sendability"], verdict["priority"], now, row["id"]))
        record_event(
            conn, "listing", row["id"], "assessed", now, actor="import",
            policy_version=policy.version,
            data={"decision": decision, "fit": verdict["fit"],
                  "sendability": verdict["sendability"], "priority": verdict["priority"]},
            dedupe_key=f"policy:{policy.version}:assessed:{row['id']}")
        if verdict["vertical"] is not None:
            stats["classified"] += 1
        if decision == "extra_fit":
            stats["extra_fit"] += 1
        elif decision == "ambiguous":
            stats["ambiguous"] += 1
        elif decision == "skip":
            stats["skip"] += 1
        if (row["old_policy_version"] is not None
                and row["old_policy_version"] != policy.version
                and row["state"] != "closed"):
            event_id = record_event(
                conn, "listing", row["id"], "reassessed", now, actor="import",
                policy_version=policy.version,
                data={"from": row["old_policy_version"], "to": policy.version,
                      "decision": decision},
                dedupe_key=f"policy:{policy.version}:reassessed:{row['id']}")
            if event_id is not None:
                stats["reassessed_open"] += 1
                stats["reassessed"] += 1
        if decision == "extra_fit" and row["review_state"] == "skipped":
            # same dedupe key as the version-move event: one reassessed per listing
            event_id = record_event(
                conn, "listing", row["id"], "reassessed", now, actor="import",
                policy_version=policy.version,
                data={"vertical": verdict["vertical"], "previous": "skipped"},
                dedupe_key=f"policy:{policy.version}:reassessed:{row['id']}")
            if event_id is not None:
                stats["reassessed"] += 1
    return stats
