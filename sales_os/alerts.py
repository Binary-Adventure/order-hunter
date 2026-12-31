"""System alert outbox for Sales OS MVP-3 (MA-087, part B): enqueue, list, deliver.

Nothing here commits: every function writes through the caller's connection,
and the CLI (or a test) owns the transaction. The telegram sender never logs
or raises the bot token; delivery failures travel as RuntimeError messages.
"""

import json
import os
import sqlite3
import urllib.error
import urllib.request
from pathlib import Path

from sales_os.db import utc_now

DEFAULT_CHAT_ID = "-5597335125"
ROOT = Path(__file__).resolve().parent.parent  # the order-hunter repo root

_MAX_ATTEMPTS = 3
_ERROR_LIMIT = 500


def enqueue_alert(conn: sqlite3.Connection, alert_key: str, text: str, *,
                  chat_id: str | None = None, policy=None) -> int | None:
    """Insert one pending alert; None when alert_key was already enqueued.

    The chat comes from the argument, then the policy automation target,
    then DEFAULT_CHAT_ID.
    """
    if not isinstance(alert_key, str) or not alert_key.strip():
        raise ValueError("alert_key must be a non-empty string")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("text must be a non-empty string")
    chat = chat_id
    if chat is None and policy is not None:
        chat = policy.automation.alert_chat_id
    if chat is None:
        chat = DEFAULT_CHAT_ID
    now = utc_now()
    cur = conn.execute(
        "INSERT OR IGNORE INTO alert_outbox"
        " (alert_key, chat_id, text, status, created_at, updated_at)"
        " VALUES (?, ?, ?, 'pending', ?, ?)",
        (alert_key, chat, text, now, now))
    return cur.lastrowid if cur.rowcount else None


def pending_alerts(conn: sqlite3.Connection, limit: int = 50) -> list[dict]:
    """Pending alerts, oldest first, every alert_outbox column."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        # tests expect ValueError for a malformed limit, not TypeError
        raise ValueError(f"limit must be a positive integer: {limit!r}")
    return [dict(row) for row in conn.execute(
        "SELECT * FROM alert_outbox WHERE status = 'pending' ORDER BY id LIMIT ?",
        (limit,))]


def deliver_alerts(conn: sqlite3.Connection, *, sender=None, limit: int = 50,
                   now: str | None = None) -> dict:
    """Deliver pending alerts through sender(chat_id, text).

    A dry run (sender None) changes nothing. A real run marks each alert
    sent, or re-queues it with the error until _MAX_ATTEMPTS fail it for
    good; one bad alert never stops the rest of the run.
    """
    pending = pending_alerts(conn, limit)
    if sender is None:
        return {"dry_run": True, "items": pending, "sent": 0, "failed": 0}
    stamp = now or utc_now()
    sent = failed = 0
    for item in pending:
        try:
            sender(item["chat_id"], item["text"])
        except Exception as e:  # noqa: BLE001 — a delivery error is recorded, not raised
            failed += 1
            attempts = (item["attempts"] or 0) + 1
            status = "failed" if attempts >= _MAX_ATTEMPTS else "pending"
            conn.execute(
                "UPDATE alert_outbox SET attempts = ?, last_error = ?, status = ?,"
                " updated_at = ? WHERE id = ?",
                (attempts, str(e)[:_ERROR_LIMIT], status, stamp, item["id"]))
            continue
        sent += 1
        conn.execute(
            "UPDATE alert_outbox SET status = 'sent', delivered_at = ?,"
            " attempts = attempts + 1, last_error = NULL, updated_at = ? WHERE id = ?",
            (stamp, stamp, item["id"]))
    return {"dry_run": False, "items": pending, "sent": sent, "failed": failed}


def telegram_sender(token: str | None = None, *, timeout: int = 15):
    """A sender(chat_id, text) that posts through the Telegram Bot API.

    The token comes from the argument or BOT_TOKEN; it never appears in
    errors. HTTP and network failures raise RuntimeError with the status
    code or reason only. Never call this in tests.
    """
    def send(chat_id: str, text: str) -> None:
        bot_token = token or os.environ.get("BOT_TOKEN")
        if not bot_token:
            raise RuntimeError("BOT_TOKEN is not configured")
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{bot_token}/sendMessage",
            data=json.dumps({"chat_id": chat_id, "text": text},
                            ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"telegram sendMessage failed: HTTP {e.code}") from e
        except urllib.error.URLError as e:
            raise RuntimeError(f"telegram sendMessage failed: {e.reason}") from e
        if not body.get("ok"):
            raise RuntimeError(
                f"telegram sendMessage failed: {body.get('description', 'unconfirmed')}")
    return send


def telegram_sender_from_env():
    """telegram_sender with BOT_TOKEN from the environment or order-hunter/.env.

    dotenv values are never printed; a missing token only fails at send time.
    """
    from dotenv import load_dotenv  # lazy: the module itself stays stdlib-only
    load_dotenv(ROOT / ".env", override=False)
    return telegram_sender(os.environ.get("BOT_TOKEN"))
