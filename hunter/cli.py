import argparse
import logging
import os
import sys
import time

from dotenv import load_dotenv

from hunter import channels, config, filters, store
from hunter.cycle import collect, run_cycle
from hunter.notify import budget_text, make_sender

log = logging.getLogger("hunter")


def dry_run(cfg: dict) -> None:
    batches = collect(cfg)
    orders = [o for batch in batches.values() for o in batch]
    hits = []
    for name, batch in batches.items():
        f = config.for_source(cfg, name)
        hits += [(o, why) for o in batch if (why := filters.match(o, f))]
    for o, why in hits:
        print(f"[{o.source}] {budget_text(o)} | {o.title}\n    {o.url}\n    совпало: {why}")
    print(f"{len(hits)} of {len(orders)} orders match")


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    p = argparse.ArgumentParser(prog="hunter")
    p.add_argument("--config", default="hunter.toml")
    sub = p.add_subparsers(dest="cmd", required=True)
    once = sub.add_parser("once", help="one cycle")
    once.add_argument("--dry-run", action="store_true", help="print matches, send and store nothing")
    run = sub.add_parser("run", help="cycle every interval_minutes")
    for sp in (once, run):
        sp.add_argument("--backfill", type=int, default=0, metavar="N", help="on a source's first run send its last N matches")
    ch = sub.add_parser("channels", help="list/add/remove Telegram channels in the config")
    ch.add_argument("action", choices=["list", "add", "remove"])
    ch.add_argument("names", nargs="*", help="@name, name, t.me/name or t.me/s/name")
    ch.add_argument("--source", choices=channels.SOURCES, default="tgchannel")
    args = p.parse_args(argv)

    try:
        cfg = config.load(args.config)
    except (OSError, ValueError) as e:
        p.error(f"{args.config}: {e} (copy hunter.example.toml to hunter.toml)")
    if args.cmd == "channels":
        if args.action == "list":
            for src in channels.SOURCES:
                scfg = cfg["sources"].get(src)
                if scfg is not None:
                    state = "on" if scfg.get("enabled", True) else "off"
                    print(f"{src} ({state}): {', '.join(scfg.get('channels', [])) or '-'}")
            return 0
        if not args.names:
            p.error("channels add/remove needs at least one channel or link")
        try:
            res = channels.edit(
                args.config, args.source,
                add=args.names if args.action == "add" else [],
                remove=args.names if args.action == "remove" else [],
            )
        except (OSError, ValueError) as e:
            p.error(str(e))
        if res["added"]:
            print("added:", ", ".join(res["added"]))
        elif args.action == "add":
            print("nothing added: already in the list")
        if res["enabled_changed"]:
            print(f"enabled [sources.{args.source}]")
        if res["removed"]:
            print("removed:", ", ".join(res["removed"]))
        if res["missing"]:
            print("not found:", ", ".join(res["missing"]))
        return 0
    if args.cmd == "once" and args.dry_run:
        dry_run(cfg)
        return 0

    load_dotenv(".env")
    token, chat_id = os.environ.get("BOT_TOKEN"), os.environ.get("CHAT_ID")
    if not token or not chat_id:
        p.error("BOT_TOKEN and CHAT_ID are required (copy .env.example to .env), or use once --dry-run")
    send = make_sender(token, chat_id)
    conn = store.connect(cfg["db_path"])
    state: dict = {}
    try:
        while True:
            try:
                store.cleanup(conn)
                n = run_cycle(cfg, conn, send, state, backfill=args.backfill)
                log.info("cycle done, sent %d", n)
            except Exception:
                if args.cmd == "once":
                    raise
                log.exception("cycle failed, next one in %d min", cfg["interval_minutes"])
            if args.cmd == "once":
                return 0
            args.backfill = 0
            time.sleep(cfg["interval_minutes"] * 60)
    except KeyboardInterrupt:
        return 0
