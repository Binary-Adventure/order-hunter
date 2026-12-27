import logging
import sqlite3
import time

from hunter import config, filters, store
from hunter.models import Order
from hunter.notify import format_order
from hunter.sources import OFF_BY_DEFAULT, SOURCES, TG_SOURCES, tgchannel

log = logging.getLogger("hunter")
MAX_PER_RUN = 20
EMPTY_WARN_AFTER = 3


def _fetch_parts(name: str, scfg: dict) -> dict[str, list[Order]]:
    if name in TG_SOURCES:
        return tgchannel.fetch_parts(scfg, source=name)
    return {name: SOURCES[name](scfg)}


def collect_parts(cfg: dict) -> dict[str, dict[str, list[Order]]]:
    result = {}
    for name, scfg in cfg["sources"].items():
        if not scfg.get("enabled", name not in OFF_BY_DEFAULT):
            continue
        try:
            result[name] = _fetch_parts(name, scfg)
        except Exception:
            log.exception("source %s failed, skipped", name)
            result[name] = {name: []}
    return result


def collect(cfg: dict) -> dict[str, list[Order]]:
    result = {}
    for name, parts in collect_parts(cfg).items():
        result[name] = [o for batch in parts.values() for o in batch]
        log.info("%s: %d fetched", name, len(result[name]))
    return result


def _watch_empty(name: str, orders: list[Order], state: dict, send) -> None:
    if orders:
        state[name] = 0
        state.pop(f"{name}:warned", None)
        return
    state[name] = state.get(name, 0) + 1
    warned = f"{name}:warned"
    if state[name] < EMPTY_WARN_AFTER or state.get(warned):
        return
    text = f"⚠ {name}: пусто {EMPTY_WARN_AFTER} раза подряд. Источник недоступен или изменилась разметка."
    try:
        send(text)
    except Exception:
        log.exception("warning about %s was not sent: %s", name, text)
        return
    state[warned] = True
    log.warning("%s", text)


def run_cycle(cfg: dict, conn: sqlite3.Connection, send, state: dict, backfill: int = 0, sleep=time.sleep) -> int:
    """One pass over all sources. Returns the number of orders sent."""
    queue: list[tuple[str, Order, str]] = []
    stats: dict[str, dict] = {}
    for name, parts in collect_parts(cfg).items():
        st = stats[name] = {
            "fetched": 0, "new": 0, "hits": 0, "sent": 0,
            "dropped": {"exclude": 0, "budget": 0, "unknown": 0, "include": 0},
        }
        f = config.for_source(cfg, name)
        hits = []
        for part_name, orders in parts.items():
            log.info("%s: %d fetched", part_name, len(orders))
            _watch_empty(part_name, orders, state, send)
            st["fetched"] += len(orders)
            # a part is a channel of tgchannel ("tgchannel:<channel>", ext_id "<channel>/<post>"); decided before marking
            prefix = part_name.split(":", 1)[1] + "/" if ":" in part_name else ""
            first_run = not store.has_rows(conn, name, prefix)
            part_hits = []
            for o in orders:
                if store.is_seen(conn, name, o.ext_id):
                    continue
                st["new"] += 1
                why, reason = filters.check(o, f)
                if why:
                    part_hits.append((name, o, why))
                else:
                    st["dropped"][reason] += 1
                    store.mark_seen(conn, name, o.ext_id)
            if first_run:
                # a new source or channel would flood the chat with a month of backlog; feeds are newest first
                for _, o, _ in part_hits[backfill:]:
                    store.mark_seen(conn, name, o.ext_id)
                part_hits = part_hits[:backfill]
            hits += part_hits
        st["hits"] = len(hits)
        queue += reversed(hits)

    sent = 0
    for name, o, _ in queue[:MAX_PER_RUN]:
        if sent:
            sleep(1)  # Bot API allows about one message per second into one chat
        try:
            send(format_order(o))
        except Exception:
            log.exception("send failed, %s stays unseen and is retried next run", o.url)
            break
        store.mark_seen(conn, name, o.ext_id, sent=True)
        log.info("sent %s %s", o.source, o.url)
        sent += 1
        stats[name]["sent"] += 1
    for name, st in stats.items():
        d = st["dropped"]
        log.info(
            "%s: fetched %d, new %d, hits %d, sent %d, dropped exclude=%d budget=%d unknown=%d include=%d",
            name, st["fetched"], st["new"], st["hits"], st["sent"],
            d["exclude"], d["budget"], d["unknown"], d["include"],
        )
    return sent
