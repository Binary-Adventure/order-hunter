"""Sales OS CLI: init, import, ingest, report, show, health, queue, viewer."""

import argparse
import json
import sys
import tomllib
from pathlib import Path

from sales_os import db, importer, ingest, queries, viewer
from sales_os.policy import load_policy

ROOT = Path(__file__).resolve().parent.parent  # the order-hunter repo root
_TOOLS = ROOT.parent / "_tools" / "orders"
DEFAULT_DB = ROOT / "data" / "sales.db"
DEFAULT_POLICY = ROOT / "policies" / "sales-2026-12-30.toml"

_IMPORT_SOURCES = (
    ("hunter_db", "--hunter-db", ROOT / "data" / "hunter.db"),
    ("kwork_archive", "--kwork-archive", ROOT / "data" / "kwork-archive.json"),
    ("extra_feed", "--extra-feed", _TOOLS / "extra-feed.json"),
    ("flru_feed", "--flru-feed", _TOOLS / "flru-feed.json"),
    ("extra_orders", "--extra-orders", _TOOLS / "extra-orders.json"),
    ("orders_json", "--orders-json", _TOOLS / "orders.json"),
    ("funnel", "--funnel", ROOT.parent / ".memory" / "projects" / "freelance" / "funnel.md"),
)


def _hunter_config() -> dict:
    """hunter.toml of the legacy hunter package, when present; ingest defaults come from it."""
    path = ROOT / "hunter.toml"
    if not path.exists():
        return {}
    with open(path, "rb") as f:
        return tomllib.load(f)


def _tg_channels(config: dict) -> list[str]:
    sources = config.get("sources") or {}
    raw = (sources.get("tgchannel") or {}).get("channels")
    return [str(channel) for channel in raw] if isinstance(raw, list) else []


def _flru_category(config: dict) -> int | list[int] | None:
    sources = config.get("sources") or {}
    return (sources.get("flru") or {}).get("category")


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(prog="sales_os", description="Sales OS shadow store (MVP-0)")
    sub = p.add_subparsers(dest="cmd", required=True)

    init = sub.add_parser("init", help="create the database schema")
    init.add_argument("--db", default=str(DEFAULT_DB))
    init.add_argument("--policy", default=str(DEFAULT_POLICY))

    imp = sub.add_parser("import", help="import legacy sources (read-only)")
    imp.add_argument("--db", default=str(DEFAULT_DB))
    imp.add_argument("--policy", default=str(DEFAULT_POLICY))
    for _, flag, default in _IMPORT_SOURCES:
        imp.add_argument(flag, default=None, help=f"default: {default}")
    imp.add_argument("--json", action="store_true", help="print the summary as JSON")

    rep = sub.add_parser("report", help="print the funnel report")
    rep.add_argument("--db", default=str(DEFAULT_DB))
    rep.add_argument("--json", action="store_true", help="print the report as JSON")

    show = sub.add_parser("show", help="print one listing as JSON")
    show.add_argument("--db", default=str(DEFAULT_DB))
    show.add_argument("--source")
    show.add_argument("--external-id")
    show.add_argument("--url")

    hunter_cfg = _hunter_config()
    ing = sub.add_parser("ingest", help="unified ingestion: files + live sources (MVP-1)")
    ing.add_argument("--db", default=str(DEFAULT_DB))
    ing.add_argument("--policy", default=str(DEFAULT_POLICY))
    ing.add_argument("--sources",
                     default="kwork_archive,flru_feed,extra_feeds,flru_rss,tgchannel",
                     help="comma-separated source names")
    ing.add_argument("--kwork-archive", default=str(ROOT / "data" / "kwork-archive.json"))
    ing.add_argument("--flru-feed", default=str(_TOOLS / "flru-feed.json"))
    ing.add_argument("--extra-feed", default=str(_TOOLS / "extra-feed.json"))
    ing.add_argument("--channels", default=",".join(_tg_channels(hunter_cfg)),
                     help="comma-separated channels; default from hunter.toml")
    ing.add_argument("--category", type=int, default=_flru_category(hunter_cfg),
                     help="fl.ru RSS category; default from hunter.toml")
    ing.add_argument("--overlap-seconds", type=int, default=ingest.DEFAULT_OVERLAP_SECONDS)
    ing.add_argument("--no-network", action="store_true",
                     help="drop flru_rss and tgchannel sources")
    ing.add_argument("--json", action="store_true", help="print the summary as JSON")

    health = sub.add_parser("health", help="per-source ingestion health")
    health.add_argument("--db", default=str(DEFAULT_DB))
    health.add_argument("--json", action="store_true")

    queue = sub.add_parser("queue", help="detail-job queue")
    queue.add_argument("--db", default=str(DEFAULT_DB))
    queue.add_argument("--json", action="store_true")
    queue.add_argument("--status", default="pending")

    board = sub.add_parser("viewer", help="write the board as HTML")
    board.add_argument("--db", default=str(DEFAULT_DB))
    board.add_argument("--out", default=None,
                       help=f"default: {DEFAULT_DB.parent / 'board.html'}")

    args = p.parse_args(argv)
    try:
        return _run(args)
    except Exception as e:  # noqa: BLE001
        # CLI boundary: any failure becomes a stderr message + exit 1, not a traceback
        print(f"{type(e).__name__}: {e}", file=sys.stderr)
        return 1


def _run(args: argparse.Namespace) -> int:
    if args.cmd == "init":
        conn = db.connect(args.db)
        try:
            db.apply_migrations(conn)
            load_policy(args.policy)  # fail fast on a broken policy file
        finally:
            conn.close()
        print(f"schema ok: {args.db}")
        return 0
    if args.cmd == "import":
        _cmd_import(args)
        return 0
    if args.cmd == "report":
        conn = db.connect(args.db)
        try:
            _print_value(queries.report(conn), args.json)
        finally:
            conn.close()
        return 0
    if args.cmd == "show":
        return _cmd_show(args)
    if args.cmd == "ingest":
        return _cmd_ingest(args)
    if args.cmd == "health":
        return _cmd_health(args)
    if args.cmd == "queue":
        return _cmd_queue(args)
    if args.cmd == "viewer":
        return _cmd_viewer(args)
    raise ValueError(f"unknown command: {args.cmd}")


def _cmd_import(args: argparse.Namespace) -> None:
    conn = db.connect(args.db)
    try:
        db.apply_migrations(conn)
        policy = load_policy(args.policy)
        missing: list[str] = []
        paths: dict[str, str] = {}
        for name, _, default in _IMPORT_SOURCES:
            explicit = getattr(args, name)
            if explicit is not None:
                # an explicit path is passed through even when missing; the importer
                # records the failure as that source's error run
                paths[name] = explicit
            elif default.exists():
                paths[name] = str(default)
            else:
                missing.append(f"{name}: not found ({default})")
        result = importer.import_all(conn, policy, **paths)
        report = queries.report(conn)
    finally:
        conn.close()  # a clean close checkpoints the WAL, the db file is self-contained
    if args.json:
        payload = dict(result)
        payload["missing"] = missing
        payload["report"] = report
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return
    for name, stats in result["sources"].items():
        line = (f"{name}: {stats['status']} fetched={stats['fetched']} "
                f"imported={stats['imported']} skipped={stats['skipped']} "
                f"errors={stats['errors']}")
        if stats.get("note"):
            line += f" [{stats['note']}]"
        print(line)
    for entry in missing:
        print(entry)
    print(f"policy_version: {result['policy_version']}")
    print()
    _print_value(report, False)


def _cmd_show(args: argparse.Namespace) -> int:
    if not (args.url or (args.source and args.external_id)):
        raise ValueError("show needs --source and --external-id, or --url")
    conn = db.connect(args.db)
    try:
        data = queries.show_listing(conn, source=args.source,
                                    external_id=args.external_id, url=args.url)
    finally:
        conn.close()
    if data is None:
        raise ValueError(f"listing not found: {args.url or f'{args.source}/{args.external_id}'}")
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    return 0


def _stats_line(name: str, stats: dict) -> str:
    line = (f"{name}: {stats['status']} fetched={stats['fetched']} "
            f"imported={stats['imported']} skipped={stats['skipped']} "
            f"errors={stats['errors']}")
    if stats.get("note"):
        line += f" [{stats['note']}]"
    return line


def _cmd_ingest(args: argparse.Namespace) -> int:
    names = [name.strip() for name in args.sources.split(",") if name.strip()]
    if args.no_network:
        names = [n for n in names if n != "flru_rss" and not n.startswith("tgchannel")]
    channels = [c.strip() for c in (args.channels or "").split(",") if c.strip()]
    policy = load_policy(args.policy)  # a broken policy file stays fatal
    with ingest.acquire_lock(args.db):
        conn = db.connect(args.db)
        try:
            db.apply_migrations(conn)
            result = ingest.run_ingest(
                conn, policy, sources=names, channels=channels, category=args.category,
                paths={"kwork_archive": args.kwork_archive, "flru_feed": args.flru_feed,
                       "extra_feeds": args.extra_feed},
                overlap_seconds=args.overlap_seconds)
        finally:
            conn.close()  # a clean close checkpoints the WAL
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0
    for name, stats in result["sources"].items():
        print(_stats_line(name, stats))
    p = result["policy"]
    print(f"policy: classified={p['classified']} extra_fit={p['extra_fit']} "
          f"reassessed={p['reassessed']} cross_post_groups={p['cross_post_groups']} "
          f"duplicate_links={p['duplicate_links']}")
    return 0  # a failing source is recorded in health, never fatal


def _cmd_health(args: argparse.Namespace) -> int:
    conn = db.connect(args.db)
    try:
        rows = queries.source_health(conn)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2, default=str))
        return 0
    for row in rows:
        note = row.get("last_note") or row.get("last_error") or ""
        print(f"{row.get('source', '?')} | {row.get('last_status', '')} | "
              f"{row.get('last_ok_at') or '-'} | "
              f"failures={row.get('consecutive_failures', 0)} | "
              f"fetched/new={row.get('last_fetched', 0)}/{row.get('last_new', 0)} | {note}")
    return 0


def _cmd_queue(args: argparse.Namespace) -> int:
    conn = db.connect(args.db)
    try:
        rows = queries.detail_queue(conn, status=args.status)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2, default=str))
        return 0
    for row in rows:
        print(f"{row['job_id']} {row['job_status']} {row['source']}/{row['external_id']} "
              f"{row.get('vertical') or '-'} {row.get('review_state') or '-'} "
              f"{row.get('title') or '-'} [{row.get('reason') or ''}] {row.get('url') or ''}")
    return 0


def _cmd_viewer(args: argparse.Namespace) -> int:
    out = Path(args.out) if args.out else Path(args.db).parent / "board.html"
    conn = db.connect(args.db)
    try:
        count = viewer.write(conn, out)
    finally:
        conn.close()
    print(f"wrote {out} ({count} listings)")
    return 0


def _print_value(data, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    else:
        print("\n".join(_render(data)))


def _render(value, indent: int = 0) -> list[str]:
    """Flat text rendering for any JSON-shaped report value."""
    pad = " " * indent
    if isinstance(value, dict):
        lines: list[str] = []
        for key, item in value.items():
            if isinstance(item, (dict, list)):
                lines.append(f"{pad}{key}:")
                lines.extend(_render(item, indent + 2))
            else:
                lines.append(f"{pad}{key}: {item}")
        return lines
    if isinstance(value, list):
        lines = []
        for item in value:
            if isinstance(item, (dict, list)):
                lines.extend(_render(item, indent + 2))
            else:
                lines.append(f"{pad}- {item}")
        return lines
    return [f"{pad}{value}"]


if __name__ == "__main__":
    raise SystemExit(main())
