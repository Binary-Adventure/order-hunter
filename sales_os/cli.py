"""Sales OS CLI: init, import, report, show (MVP-0 shadow store)."""

import argparse
import json
import sys
from pathlib import Path

from sales_os import db, importer, queries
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
