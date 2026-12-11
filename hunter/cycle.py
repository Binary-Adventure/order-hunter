import logging
import sqlite3
import time

from hunter import filters, store
from hunter.models import Order
from hunter.notify import format_order
from hunter.sources import OFF_BY_DEFAULT, SOURCES

log = logging.getLogger("hunter")
MAX_PER_RUN = 20
EMPTY_WARN_AFTER = 3


def collect(cfg: dict) -> dict[str, list[Order]]:
    result = {}
    for name, scfg in cfg["sources"].items():
        if not scfg.get("enabled", name not in OFF_BY_DEFAULT):
            continue
        try:
            result[name] = SOURCES[name](scfg)
        except Exception:
            log.exception("source %s failed, skipped", name)
            result[name] = []
        log.info("%s: %d fetched", name, len(result[name]))
    return result


def _watch_empty(name: str, orders: list[Order], state: dict, send) -> None:
    state[name] = 0 if orders else state.get(name, 0) + 1
    if state[name] == EMPTY_WARN_AFTER:
        try:
            send(f"⚠ {name}: пусто {EMPTY_WARN_AFTER} раза подряд. Источник недоступен или изменилась разметка.")
        except Exception:
            log.exception("warning about %s was not sent", name)


def run_cycle(cfg: dict, conn: sqlite3.Connection, send, state: dict, backfill: int = 0, sleep=time.sleep) -> int:
    """One pass over all sources. Returns the number of orders sent."""
    queue: list[tuple[Order, str]] = []
    for name, orders in collect(cfg).items():
        _watch_empty(name, orders, state, send)
        first_run = not store.has_rows(conn, name)
        hits = []
        for o in orders:
            if store.is_seen(conn, name, o.ext_id):
                continue
            why = filters.match(o, cfg["filters"])
            if why:
                hits.append((o, why))
            else:
                store.mark_seen(conn, name, o.ext_id)
        if first_run:
            # a new source would flood the chat with a month of backlog; feeds are newest first
            for o, _ in hits[backfill:]:
                store.mark_seen(conn, name, o.ext_id)
            hits = hits[:backfill]
        queue += reversed(hits)

    sent = 0
    for o, _ in queue[:MAX_PER_RUN]:
        if sent:
            sleep(1)  # Bot API allows about one message per second into one chat
        try:
            send(format_order(o))
        except Exception:
            log.exception("send failed, %s stays unseen and is retried next run", o.url)
            break
        store.mark_seen(conn, o.source, o.ext_id, sent=True)
        log.info("sent %s %s", o.source, o.url)
        sent += 1
    return sent
