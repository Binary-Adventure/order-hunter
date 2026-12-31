"""Sales OS CLI: init, import, ingest, report, show, health, queue, viewer, agent
jobs, sends, follow-ups, alerts, metrics."""

import argparse
import json
import sys
import tomllib
from pathlib import Path

from sales_os import (
    agents,
    alerts,
    db,
    executor,
    followups,
    importer,
    ingest,
    queries,
    viewer,
)
from sales_os.policy import load_policy

ROOT = Path(__file__).resolve().parent.parent  # the order-hunter repo root
_TOOLS = ROOT.parent / "_tools" / "orders"
DEFAULT_DB = ROOT / "data" / "sales.db"
DEFAULT_POLICY = ROOT / "policies" / "sales-2026-12-31.toml"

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

    reassess = sub.add_parser("reassess", help="re-run policy assessment and duplicate linking")
    reassess.add_argument("--db", default=str(DEFAULT_DB))
    reassess.add_argument("--policy", default=str(DEFAULT_POLICY))
    reassess.add_argument("--json", action="store_true", help="print the stats as JSON")

    tqueue = sub.add_parser("triage-queue", help="listings awaiting agent triage")
    tqueue.add_argument("--db", default=str(DEFAULT_DB))
    tqueue.add_argument("--json", action="store_true")
    tqueue.add_argument("--limit", type=int, default=50)

    dqueue = sub.add_parser("draft-queue", help="listings an agent may draft a proposal for")
    dqueue.add_argument("--db", default=str(DEFAULT_DB))
    dqueue.add_argument("--json", action="store_true")
    dqueue.add_argument("--limit", type=int, default=50)

    batch = sub.add_parser("batch-triage", help="cut the triage queue into pending jobs")
    batch.add_argument("--db", default=str(DEFAULT_DB))
    batch.add_argument("--policy", default=str(DEFAULT_POLICY))
    batch.add_argument("--size", type=int, default=agents.DEFAULT_BATCH_SIZE)
    batch.add_argument("--limit", type=int, default=None,
                       help="max listings to batch in this call")
    batch.add_argument("--json", action="store_true")

    work = sub.add_parser("work", help="claim one work batch as JSON for an agent")
    work.add_argument("--db", default=str(DEFAULT_DB))
    work.add_argument("--policy", default=str(DEFAULT_POLICY))
    work.add_argument("--kind", choices=("triage", "detail"), default="triage")
    work.add_argument("--limit", type=int, default=agents.DEFAULT_BATCH_SIZE)

    submit = sub.add_parser("submit-assessment", help="submit agent assessments for a triage job")
    submit.add_argument("--db", default=str(DEFAULT_DB))
    submit.add_argument("--policy", default=str(DEFAULT_POLICY))
    submit.add_argument("--job", type=int, required=True)
    submit.add_argument("--file", required=True, help="JSON results, '-' for stdin")

    complete = sub.add_parser("complete-job", help="mark a triage job done after its assessments")
    complete.add_argument("--db", default=str(DEFAULT_DB))
    complete.add_argument("--job", type=int, required=True)
    complete.add_argument("--json", action="store_true")

    sdetail = sub.add_parser("submit-detail", help="submit fetched detail for one detail job")
    sdetail.add_argument("--db", default=str(DEFAULT_DB))
    sdetail.add_argument("--job", type=int, required=True)
    sdetail.add_argument("--file", required=True, help="JSON object, '-' for stdin")

    fjob = sub.add_parser("fail-job", help="requeue or fail a job after an agent error")
    fjob.add_argument("--db", default=str(DEFAULT_DB))
    fjob.add_argument("--job", type=int, required=True)
    fjob.add_argument("--error", default="")
    fjob.add_argument("--json", action="store_true")

    sprop = sub.add_parser("save-proposal", help="store one proposal version for a listing")
    sprop.add_argument("--db", default=str(DEFAULT_DB))
    sprop.add_argument("--policy", default=str(DEFAULT_POLICY))
    sprop.add_argument("--listing-id", type=int, required=True)
    sprop.add_argument("--file", required=True, help="JSON payload, '-' for stdin")

    guard = sub.add_parser("send-guard", help="policy guard verdict for one listing")
    guard.add_argument("--db", default=str(DEFAULT_DB))
    guard.add_argument("--policy", default=str(DEFAULT_POLICY))
    guard.add_argument("--listing-id", type=int, required=True)
    guard.add_argument("--json", action="store_true")

    psend = sub.add_parser("prepare-send",
                           help="build an assisted send packet for a listing")
    psend.add_argument("--db", default=str(DEFAULT_DB))
    psend.add_argument("--policy", default=str(DEFAULT_POLICY))
    psend.add_argument("--listing-id", type=int, required=True)
    psend.add_argument("--proposal-id", type=int, default=None)

    bsend = sub.add_parser("begin-send", help="claim a send with a unique send key")
    bsend.add_argument("--db", default=str(DEFAULT_DB))
    bsend.add_argument("--policy", default=str(DEFAULT_POLICY))
    bsend.add_argument("--listing-id", type=int, required=True)
    bsend.add_argument("--send-key", required=True)

    msent = sub.add_parser("mark-sent", help="confirm a send with an operator receipt")
    msent.add_argument("--db", default=str(DEFAULT_DB))
    msent.add_argument("--policy", default=str(DEFAULT_POLICY))
    msent.add_argument("--listing-id", type=int, required=True)
    msent.add_argument("--send-key", required=True)
    msent.add_argument("--receipt", required=True)

    mfailed = sub.add_parser("mark-failed", help="record a failed send attempt")
    mfailed.add_argument("--db", default=str(DEFAULT_DB))
    mfailed.add_argument("--listing-id", type=int, required=True)
    mfailed.add_argument("--send-key", required=True)
    mfailed.add_argument("--reason", required=True)

    munknown = sub.add_parser("mark-unknown", help="record an unknown send result")
    munknown.add_argument("--db", default=str(DEFAULT_DB))
    munknown.add_argument("--listing-id", type=int, required=True)
    munknown.add_argument("--send-key", required=True)
    munknown.add_argument("--reason", default="")

    rec = sub.add_parser("reconcile", help="list or resolve stale sends")
    rec.add_argument("--db", default=str(DEFAULT_DB))
    rec.add_argument("--policy", default=str(DEFAULT_POLICY))
    rec.add_argument("--list", action="store_true", help="only list stale sends")
    rec.add_argument("--listing-id", type=int, default=None)
    rec.add_argument("--as", dest="resolution", choices=("sent", "failed"),
                     default=None, help="resolve the stale send as sent or failed")
    rec.add_argument("--receipt", default=None)
    rec.add_argument("--reason", default=None)
    rec.add_argument("--json", action="store_true")

    auto = sub.add_parser("auto-send", help="one auto-send scheduler tick")
    auto.add_argument("--db", default=str(DEFAULT_DB))
    auto.add_argument("--policy", default=str(DEFAULT_POLICY))
    auto.add_argument("--execute", action="store_true",
                     help="really send; without it the tick is a dry run")
    auto.add_argument("--limit", type=int, default=None)
    auto.add_argument("--executor-cmd", default=None,
                     help="command that performs one send; required with --execute")
    auto.add_argument("--json", action="store_true")

    flist = sub.add_parser("followups", help="follow-ups due now")
    flist.add_argument("--db", default=str(DEFAULT_DB))
    flist.add_argument("--json", action="store_true")
    flist.add_argument("--limit", type=int, default=50)

    frun = sub.add_parser("followup-run",
                          help="queue reminder alerts for due follow-ups")
    frun.add_argument("--db", default=str(DEFAULT_DB))
    frun.add_argument("--policy", default=str(DEFAULT_POLICY))
    frun.add_argument("--json", action="store_true")
    frun.add_argument("--limit", type=int, default=100)

    fsent = sub.add_parser("followup-sent",
                           help="mark a follow-up sent and chain the next attempt")
    fsent.add_argument("--db", default=str(DEFAULT_DB))
    fsent.add_argument("--policy", default=str(DEFAULT_POLICY))
    fsent.add_argument("--id", type=int, required=True, help="follow-up id")
    fsent.add_argument("--json", action="store_true")

    rreply = sub.add_parser("record-reply", help="a client replied to a response")
    rreply.add_argument("--db", default=str(DEFAULT_DB))
    rreply.add_argument("--policy", default=None)
    rreply.add_argument("--listing-id", type=int, required=True)
    rreply.add_argument("--note", default="")
    rreply.add_argument("--json", action="store_true")

    rout = sub.add_parser("record-outcome",
                          help="record qualification or a final outcome")
    rout.add_argument("--db", default=str(DEFAULT_DB))
    rout.add_argument("--policy", default=None)
    rout.add_argument("--listing-id", type=int, required=True)
    rout.add_argument("--outcome", choices=("qualified", "won", "lost"), required=True)
    rout.add_argument("--note", default="")
    rout.add_argument("--json", action="store_true")

    alist = sub.add_parser("alerts", help="pending system alerts")
    alist.add_argument("--db", default=str(DEFAULT_DB))
    alist.add_argument("--json", action="store_true")
    alist.add_argument("--limit", type=int, default=50)

    asend = sub.add_parser("alerts-send", help="deliver pending alerts")
    asend.add_argument("--db", default=str(DEFAULT_DB))
    asend.add_argument("--send", action="store_true",
                       help="really send via telegram; without it nothing is delivered")
    asend.add_argument("--limit", type=int, default=50)
    asend.add_argument("--json", action="store_true")

    metr = sub.add_parser("metrics", help="pipeline metrics for the last days")
    metr.add_argument("--db", default=str(DEFAULT_DB))
    metr.add_argument("--json", action="store_true")
    metr.add_argument("--days", type=int, default=30)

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
    if args.cmd == "reassess":
        return _cmd_reassess(args)
    if args.cmd == "triage-queue":
        return _cmd_triage_queue(args)
    if args.cmd == "draft-queue":
        return _cmd_draft_queue(args)
    if args.cmd == "batch-triage":
        return _cmd_batch_triage(args)
    if args.cmd == "work":
        return _cmd_work(args)
    if args.cmd == "submit-assessment":
        return _cmd_submit_assessment(args)
    if args.cmd == "complete-job":
        return _cmd_complete_job(args)
    if args.cmd == "submit-detail":
        return _cmd_submit_detail(args)
    if args.cmd == "fail-job":
        return _cmd_fail_job(args)
    if args.cmd == "save-proposal":
        return _cmd_save_proposal(args)
    if args.cmd == "send-guard":
        return _cmd_send_guard(args)
    if args.cmd == "prepare-send":
        return _cmd_prepare_send(args)
    if args.cmd == "begin-send":
        return _cmd_begin_send(args)
    if args.cmd == "mark-sent":
        return _cmd_mark_sent(args)
    if args.cmd == "mark-failed":
        return _cmd_mark_failed(args)
    if args.cmd == "mark-unknown":
        return _cmd_mark_unknown(args)
    if args.cmd == "reconcile":
        return _cmd_reconcile(args)
    if args.cmd == "auto-send":
        return _cmd_auto_send(args)
    if args.cmd == "followups":
        return _cmd_followups(args)
    if args.cmd == "followup-run":
        return _cmd_followup_run(args)
    if args.cmd == "followup-sent":
        return _cmd_followup_sent(args)
    if args.cmd == "record-reply":
        return _cmd_record_reply(args)
    if args.cmd == "record-outcome":
        return _cmd_record_outcome(args)
    if args.cmd == "alerts":
        return _cmd_alerts(args)
    if args.cmd == "alerts-send":
        return _cmd_alerts_send(args)
    if args.cmd == "metrics":
        return _cmd_metrics(args)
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


def _read_json_input(path: str):
    """A JSON document from stdin ('-') or a file; shape checks stay with the caller."""
    if path == "-":
        return json.load(sys.stdin)
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _cmd_reassess(args: argparse.Namespace) -> int:
    conn = db.connect(args.db)
    try:
        db.apply_migrations(conn)
        pol = load_policy(args.policy)
        stats = importer.apply_policy_and_duplicates(conn, pol)
        conn.commit()
    finally:
        conn.close()
    if args.json:
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0
    print(f"classified={stats.get('classified', 0)} extra_fit={stats.get('extra_fit', 0)} "
          f"ambiguous={stats.get('ambiguous', 0)} skip={stats.get('skip', 0)} "
          f"reassessed={stats.get('reassessed', 0)} "
          f"reassessed_open={stats.get('reassessed_open', 0)} "
          f"links={stats.get('duplicate_links', 0)}")
    return 0


def _cmd_triage_queue(args: argparse.Namespace) -> int:
    conn = db.connect(args.db)
    try:
        rows = queries.triage_queue(conn, limit=args.limit)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2, default=str))
        return 0
    for row in rows:
        print(f"{row['listing_id']} {row['decision']} {row['review_state']} "
              f"{row['source']}/{row['external_id']} "
              f"[{' '.join(row.get('reason_codes') or [])}] "
              f"{row.get('title') or '-'} {row.get('url') or ''}")
    return 0


def _cmd_draft_queue(args: argparse.Namespace) -> int:
    conn = db.connect(args.db)
    try:
        rows = queries.draft_queue(conn, limit=args.limit)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2, default=str))
        return 0
    for row in rows:
        print(f"{row['listing_id']} {row['decision']} fit={row.get('fit')} "
              f"{row['review_state']} {row['source']}/{row['external_id']} "
              f"{row.get('title') or '-'} {row.get('url') or ''}")
    return 0


def _cmd_batch_triage(args: argparse.Namespace) -> int:
    conn = db.connect(args.db)
    try:
        db.apply_migrations(conn)
        pol = load_policy(args.policy)
        batches = agents.create_triage_batches(conn, pol, size=args.size, limit=args.limit)
        conn.commit()
    finally:
        conn.close()
    if args.json:
        print(json.dumps(batches, ensure_ascii=False, indent=2))
        return 0
    for batch in batches:
        print(f"{batch['job_id']}: {batch['size']} ids")
    return 0


def _cmd_work(args: argparse.Namespace) -> int:
    pol = load_policy(args.policy) if args.kind == "triage" else None
    conn = db.connect(args.db)
    try:
        db.apply_migrations(conn)
        batch = agents.claim_work_batch(conn, args.kind, policy=pol, limit=args.limit)
        conn.commit()
    finally:
        conn.close()
    if batch is None:
        print('{"items": []}')
        return 0
    print(json.dumps(batch, ensure_ascii=False, indent=2, default=str))
    return 0


def _cmd_submit_assessment(args: argparse.Namespace) -> int:
    data = _read_json_input(args.file)
    if isinstance(data, dict):
        data = data.get("results")
    if not isinstance(data, list):
        raise agents.ValidationError('--file must be a JSON list of results, '
                                     'or {"results": [...]}')
    conn = db.connect(args.db)
    listing_ids: list[int] = []
    try:
        db.apply_migrations(conn)
        pol = load_policy(args.policy)
        for i, item in enumerate(data):
            if not isinstance(item, dict):
                raise agents.ValidationError(f"result {i} is not a JSON object")
            listing_id = item.pop("listing_id", None)
            if isinstance(listing_id, bool) or not isinstance(listing_id, int):
                raise agents.ValidationError(f"result {i}: listing_id must be an integer")
            agents.submit_assessment(conn, args.job, listing_id, item, policy=pol)
            listing_ids.append(listing_id)
        conn.commit()
    except Exception:
        conn.rollback()  # a bad result must not leave earlier items half-applied
        raise
    finally:
        conn.close()
    print(json.dumps({"submitted": len(listing_ids), "listing_ids": listing_ids},
                     ensure_ascii=False))
    return 0


def _cmd_complete_job(args: argparse.Namespace) -> int:
    conn = db.connect(args.db)
    try:
        db.apply_migrations(conn)
        result = agents.complete_job(conn, args.job)
        conn.commit()
    finally:
        conn.close()
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"job {result['job_id']}: {result['status']}, "
              f"processed {result['processed']}")
    return 0


def _cmd_submit_detail(args: argparse.Namespace) -> int:
    result = _read_json_input(args.file)
    conn = db.connect(args.db)
    try:
        db.apply_migrations(conn)
        done = agents.submit_detail(conn, args.job, result)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    print(json.dumps(done, ensure_ascii=False, indent=2))
    return 0


def _cmd_fail_job(args: argparse.Namespace) -> int:
    conn = db.connect(args.db)
    try:
        db.apply_migrations(conn)
        result = agents.fail_job(conn, args.job, error=args.error or "")
        conn.commit()
    finally:
        conn.close()
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"job {result['job_id']}: {result['status']}, "
              f"attempts {result['attempts']}")
    return 0


def _cmd_save_proposal(args: argparse.Namespace) -> int:
    payload = _read_json_input(args.file)
    conn = db.connect(args.db)
    try:
        db.apply_migrations(conn)
        pol = load_policy(args.policy)
        saved = agents.save_proposal(conn, args.listing_id, payload, policy=pol)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    print(json.dumps(saved, ensure_ascii=False, indent=2, default=str))
    return 0


def _run_db(args: argparse.Namespace, work):
    """Open, migrate, run work(conn), commit and close for a new-style command.

    A failure rolls back, so no command leaves half-applied writes behind;
    the shared main() turns the re-raised error into rc 1 on stderr.
    """
    conn = db.connect(args.db)
    try:
        db.apply_migrations(conn)
        result = work(conn)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return result


def _print_json(value) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def _cmd_send_guard(args: argparse.Namespace) -> int:
    pol = load_policy(args.policy)
    verdict = _run_db(args, lambda conn: executor.evaluate_send(
        conn, args.listing_id, policy=pol))
    _print_value(verdict, args.json)
    return 0


def _cmd_prepare_send(args: argparse.Namespace) -> int:
    pol = load_policy(args.policy)
    packet = _run_db(args, lambda conn: executor.prepare_send(
        conn, args.listing_id, pol, mode="assist", proposal_id=args.proposal_id))
    _print_json(packet)
    return 0


def _cmd_begin_send(args: argparse.Namespace) -> int:
    pol = load_policy(args.policy)
    result = _run_db(args, lambda conn: executor.begin_send(
        conn, args.listing_id, args.send_key, policy=pol))
    _print_json(result)
    return 0


def _cmd_mark_sent(args: argparse.Namespace) -> int:
    pol = load_policy(args.policy)
    result = _run_db(args, lambda conn: executor.mark_sent(
        conn, args.listing_id, args.send_key, receipt=args.receipt, policy=pol))
    _print_json(result)
    return 0


def _cmd_mark_failed(args: argparse.Namespace) -> int:
    result = _run_db(args, lambda conn: executor.mark_failed(
        conn, args.listing_id, args.send_key, reason=args.reason))
    _print_json(result)
    return 0


def _cmd_mark_unknown(args: argparse.Namespace) -> int:
    result = _run_db(args, lambda conn: executor.mark_unknown(
        conn, args.listing_id, args.send_key, reason=args.reason))
    _print_json(result)
    return 0


def _cmd_reconcile(args: argparse.Namespace) -> int:
    pol = load_policy(args.policy)
    if args.list:
        rows = _run_db(args, lambda conn: executor.list_stale_sends(conn, policy=pol))
        _print_value(rows, args.json)
        return 0
    if args.listing_id is None or args.resolution is None:
        raise ValueError("reconcile needs --listing-id and --as sent|failed")
    result = _run_db(args, lambda conn: executor.reconcile_send(
        conn, args.listing_id, args.resolution, policy=pol,
        receipt=args.receipt, reason=args.reason))
    _print_json(result)
    return 0


def _cmd_auto_send(args: argparse.Namespace) -> int:
    if args.execute and not args.executor_cmd:
        raise ValueError("--executor-cmd is required with --execute")
    pol = load_policy(args.policy)
    executor_fn = (executor.subprocess_executor(args.executor_cmd)
                   if args.executor_cmd else None)
    result = _run_db(args, lambda conn: executor.auto_send_tick(
        conn, pol, execute=args.execute, executor=executor_fn, limit=args.limit))
    _print_json(result)  # a dry-run tick prints its plan too
    return 0


def _cmd_followups(args: argparse.Namespace) -> int:
    rows = _run_db(args, lambda conn: followups.due_followups(conn, limit=args.limit))
    if args.json:
        _print_json(rows)
        return 0
    for row in rows:
        print(f"{row['followup_id']} #{row['attempt_no']} {row['kind']} "
              f"{row['source']}/{row['external_id']} due {row['due_at']} "
              f"| {row.get('title') or '-'} {row.get('url') or ''}")
    return 0


def _cmd_followup_run(args: argparse.Namespace) -> int:
    pol = load_policy(args.policy)
    result = _run_db(args, lambda conn: followups.run_followup_scheduler(
        conn, pol, limit=args.limit))
    if args.json:
        _print_json(result)
        return 0
    print(f"due={result['due']} queued={result['queued']}")
    return 0


def _cmd_followup_sent(args: argparse.Namespace) -> int:
    pol = load_policy(args.policy)
    result = _run_db(args, lambda conn: followups.mark_followup_sent(
        conn, args.id, policy=pol))
    if args.json:
        _print_json(result)
        return 0
    nxt = result["next_followup_id"] if result["next_followup_id"] else "none"
    print(f"followup {result['followup_id']}: done, next {nxt}")
    return 0


def _cmd_record_reply(args: argparse.Namespace) -> int:
    pol = load_policy(args.policy) if args.policy else None
    result = _run_db(args, lambda conn: followups.record_reply(
        conn, args.listing_id, note=args.note, policy=pol))
    if args.json:
        _print_json(result)
        return 0
    print(f"listing {result['listing_id']}: response {result['response_id']} "
          f"{result['status']}, followups cancelled {result['followups_cancelled']}")
    return 0


def _cmd_record_outcome(args: argparse.Namespace) -> int:
    pol = load_policy(args.policy) if args.policy else None
    result = _run_db(args, lambda conn: followups.record_outcome(
        conn, args.listing_id, args.outcome, note=args.note, policy=pol))
    if args.json:
        _print_json(result)
        return 0
    print(f"listing {result['listing_id']}: response {result['response_id']} "
          f"{result['status']}, followups cancelled {result['followups_cancelled']}")
    return 0


def _cmd_alerts(args: argparse.Namespace) -> int:
    rows = _run_db(args, lambda conn: alerts.pending_alerts(conn, limit=args.limit))
    if args.json:
        _print_json(rows)
        return 0
    for row in rows:
        print(f"{row['id']} {row['status']} -> {row.get('chat_id') or '-'} "
              f"| {row['text']}")
    return 0


def _cmd_alerts_send(args: argparse.Namespace) -> int:
    sender = alerts.telegram_sender_from_env() if args.send else None
    result = _run_db(args, lambda conn: alerts.deliver_alerts(
        conn, sender=sender, limit=args.limit))
    if args.json:
        _print_json(result)
        return 0
    mode = "dry-run" if result["dry_run"] else "send"
    print(f"alerts {mode}: sent={result['sent']} failed={result['failed']} "
          f"pending={len(result['items'])}")
    return 0


def _cmd_metrics(args: argparse.Namespace) -> int:
    data = _run_db(args, lambda conn: queries.metrics(conn, days=args.days))
    _print_value(data, args.json)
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
