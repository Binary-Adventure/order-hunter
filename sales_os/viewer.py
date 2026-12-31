"""Offline HTML board over the Sales OS store (MA-087 MVP-1/2/3, part C).

One static page, inline CSS/JS only, no external fonts/scripts/images and no
network access; every DB value is escaped with html.escape(quote=True).

MVP-2: listing.fit / sendability / priority, the triage and draft queues,
read straight from SQL so the viewer does not depend on helper timing;
survives pre-003 databases by checking the actual columns first.
MVP-3: follow-up and pending-alert sections plus response funnel metrics;
migration 004 columns (kind/attempt_no/attempts) degrade to dashes when
absent, and a schema without the tables shows empty sections, never a crash.
"""

import html
import json
import os
import sqlite3
from pathlib import Path

from sales_os import queries
from sales_os.db import utc_now

_TITLE_CLIP = 200
_QUEUE_LIMIT = 50
_MINI_QUEUE_LIMIT = 30
_DRAFT_SCAN_LIMIT = 100000
_DASH = "—"
_REVIEW_ORDER = ("new", "needs_detail", "triaged", "skipped")
_STATE_ORDER = ("open", "closed", "expired", "unknown")
_RESPONSE_ORDER = (
    "draft", "ready", "sending", "sent", "failed", "replied", "qualified", "won", "lost",
)
_SENDABILITY_ORDER = ("free", "paid", "unknown", "inaccessible")
_SENDABILITY_LABELS = {
    "free": ("бесплатно", "ok"),
    "paid": ("платно", "warn"),
    "unknown": ("?", "muted"),
    "inaccessible": ("недоступно", "err"),
}
# Migration 003 columns: absent on an older database, detected via PRAGMA.
_NEW_LISTING_COLS = ("fit", "sendability", "priority")


def _e(value) -> str:
    """Escape any DB value for HTML text and attribute contexts; None -> ''."""
    return html.escape("" if value is None else str(value), quote=True)


def _show(value) -> str:
    """Escaped cell text; None/'' becomes a dash placeholder."""
    return _e(value) if value not in (None, "") else _DASH


def _num(value) -> str:
    """Count cell: zero/None is quieter as a dash."""
    return str(value) if value else _DASH


def _kpi_value(value) -> str:
    """KPI number; a missing count (schema too old) shows as a dash."""
    return str(value) if value is not None else _DASH


def _clip(text: str, limit: int = _TITLE_CLIP) -> str:
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _is_url(value) -> bool:
    return str(value or "").lower().startswith(("http://", "https://"))


def _sendability_cell(value) -> str:
    """Labeled sendability (free/paid/unknown/inaccessible); other -> raw."""
    entry = _SENDABILITY_LABELS.get(str(value or ""))
    if entry is None:
        return _show(value)
    label, cls = entry
    return f'<span class="{cls}">{_e(label)}</span>'


def render(conn: sqlite3.Connection) -> str:
    """The full board as one HTML page string; touches no files."""
    return _page(_collect(conn))


def write(conn: sqlite3.Connection, out_path: str | Path) -> int:
    """Render the board and save it atomically to out_path (UTF-8, parents created).

    Returns the number of listings. The page is written to a temporary file
    next to out_path and moved into place, so a crash never leaves a
    half-written board behind.
    """
    if not str(out_path).strip():
        raise ValueError("out_path must not be empty")
    data = _collect(conn)
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(_page(data), encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return len(data["listings"])


def _table_columns(conn: sqlite3.Connection, table: str) -> set:
    """Actual column names of a table; later-migration columns may be absent."""
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _new_listing_select(cols: set) -> str:
    """'l.fit, l.sendability, l.priority,' limited to the columns that exist."""
    return "".join(f" l.{name}," for name in _NEW_LISTING_COLS if name in cols)


def _listing_fields(cols: set) -> str:
    """Listing columns for queue views: identity + content + 003 columns."""
    fields = "id AS listing_id, source, external_id, title, url, vertical, policy_version"
    return fields + "".join(f", {name}" for name in _NEW_LISTING_COLS if name in cols)


def _listing_sql(cols: set) -> str:
    return (
        " SELECT l.id, l.source, l.external_id, l.url, l.title, l.budget_text, l.vertical,"
        " l.extra_fit, l.state, l.review_state, l.published_at, l.created_at,"
        + _new_listing_select(cols)
        + " r.status AS response_status,"
        " (SELECT COUNT(*) FROM duplicate_link d"
        "   WHERE d.listing_a_id = l.id OR d.listing_b_id = l.id) AS dup_count,"
        " (SELECT COUNT(*) FROM sighting s WHERE s.listing_id = l.id) AS sightings"
        " FROM listing l LEFT JOIN response r ON r.listing_id = l.id"
        " ORDER BY l.published_at DESC, l.id DESC"
    )


def _collect(conn: sqlite3.Connection) -> dict:
    cols = _table_columns(conn, "listing")
    queue, queue_total = _detail_queue(conn, cols)
    triage, triage_total = _triage_queue(conn, cols)
    draft, draft_total = _draft_queue(conn)
    followups, followup_open, followup_due = _followup_queue(conn)
    alerts, alerts_pending = _alert_queue(conn)
    return {
        "generated_at": utc_now(),
        "report": queries.report(conn),
        "sources": _source_health(conn),
        "queue": queue,
        "queue_total": queue_total,
        "triage": triage,
        "triage_total": triage_total,
        "draft": draft,
        "draft_total": draft_total,
        "followups": followups,
        "followup_open": followup_open,
        "followup_due": followup_due,
        "alerts": alerts,
        "alerts_pending": alerts_pending,
        "metrics": _response_metrics(conn),
        "fit_count": _count_fit(conn, cols),
        "sendability": _sendability_breakdown(conn, cols),
        "cols": cols,
        "listings": [dict(row) for row in conn.execute(_listing_sql(cols))],
    }


def _source_health(conn: sqlite3.Connection) -> list | None:
    """source_state rows for the health table; None when the table is missing.

    Migration 002 (source health) lands separately from this viewer, and its
    exact column names are not pinned yet, so each field is picked from a
    shortlist of candidates present in the actual table.
    """
    try:
        rows = conn.execute("SELECT * FROM source_state ORDER BY source").fetchall()
    except sqlite3.OperationalError:
        return None

    def pick(row: sqlite3.Row, *names: str):
        keys = row.keys()
        for name in names:
            if name in keys:
                return row[name]
        return None

    return [
        {
            "source": pick(row, "source", "name"),
            "status": pick(row, "last_status", "status"),
            "last_run_at": pick(row, "last_run_at", "last_attempt_at"),
            "last_ok_at": pick(row, "last_ok_at"),
            "last_error_at": pick(row, "last_error_at"),
            "failures": pick(row, "consecutive_failures", "failures"),
            "fetched": pick(row, "last_fetched", "fetched"),
            "new": pick(row, "last_new", "new", "new_listings"),
            "total_runs": pick(row, "total_runs", "runs"),
            "total_errors": pick(row, "total_errors", "errors"),
            "note": pick(row, "last_note", "note"),
            "error": pick(row, "last_error", "error"),
        }
        for row in rows
    ]


def _payload(raw) -> dict:
    """Job payload as a dict; broken JSON or a non-object becomes empty."""
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _pending_jobs(conn: sqlite3.Connection, kind: str) -> list | None:
    """All pending job rows of one kind (id, payload); None without `job`."""
    try:
        return conn.execute(
            "SELECT id, payload FROM job WHERE kind = ? AND status = 'pending'"
            " ORDER BY id",
            (kind,),
        ).fetchall()
    except sqlite3.OperationalError:
        return None


def _detail_queue(conn: sqlite3.Connection, cols: set) -> tuple[list | None, int]:
    """Pending detail jobs (first _QUEUE_LIMIT) as view rows + their total."""
    jobs = _pending_jobs(conn, "detail")
    if jobs is None:
        return None, 0
    view = []
    for row in jobs[:_QUEUE_LIMIT]:
        payload = _payload(row["payload"])
        view.append({
            "id": row["id"],
            "reason": payload.get("reason"),
            **_resolve_job_listing(conn, payload, cols),
        })
    return view, len(jobs)


def _triage_queue(conn: sqlite3.Connection, cols: set) -> tuple[list | None, int]:
    """Pending triage jobs unfolded into listing rows (first _MINI_QUEUE_LIMIT).

    Every payload listing_ids entry becomes its own row; the total counts all
    listing_ids across pending triage jobs. A job without a usable listing_ids
    falls back to the single-row payload resolution.
    """
    jobs = _pending_jobs(conn, "triage")
    if jobs is None:
        return None, 0
    rows: list = []
    total = 0
    for job in jobs:
        payload = _payload(job["payload"])
        ids = payload.get("listing_ids")
        if isinstance(ids, list) and ids:
            ids = [i for i in ids if i is not None]
            total += len(ids)
            for listing_id in ids:
                if len(rows) < _MINI_QUEUE_LIMIT:
                    row = _triage_listing_row(conn, listing_id, cols)
                    if row is not None:
                        rows.append(row)
            continue
        total += 1
        if len(rows) < _MINI_QUEUE_LIMIT:
            resolved = _resolve_job_listing(conn, payload, cols)
            rows.append({
                **resolved,
                "decision": _last_decision(
                    conn, resolved.get("listing_id"), resolved.get("policy_version")
                ),
            })
    return rows, total


def _triage_listing_row(conn: sqlite3.Connection, listing_id, cols: set) -> dict | None:
    """One triage row for a listing id; None when the id resolves to nothing."""
    row = conn.execute(
        f"SELECT {_listing_fields(cols)} FROM listing WHERE id = ?",
        (listing_id,),
    ).fetchone()
    if row is None:
        return None
    listing = dict(row)
    listing["decision"] = _last_decision(conn, listing_id, listing.get("policy_version"))
    return listing


def _last_decision(conn: sqlite3.Connection, listing_id, policy_version) -> str | None:
    """Decision of the listing's latest assessment at its policy version;
    agent assessments beat policy ones, then the newest id (as draft_queue)."""
    if listing_id is None:
        return None
    row = conn.execute(
        "SELECT decision FROM assessment WHERE listing_id = ? AND policy_version = ?"
        " ORDER BY CASE source WHEN 'agent' THEN 0 ELSE 1 END, id DESC LIMIT 1",
        (listing_id, policy_version),
    ).fetchone()
    return row[0] if row is not None else None


def _resolve_job_listing(conn: sqlite3.Connection, payload: dict, cols: set) -> dict:
    """The job's listing fields: by listing_id, or source/external_id from the
    payload; whatever identity the payload itself carries as a fallback."""
    fields = _listing_fields(cols)
    row = None
    if payload.get("listing_id") is not None:
        row = conn.execute(
            f"SELECT {fields} FROM listing WHERE id = ?",
            (payload["listing_id"],),
        ).fetchone()
    elif payload.get("source") and payload.get("external_id"):
        row = conn.execute(
            f"SELECT {fields} FROM listing WHERE source = ? AND external_id = ?",
            (payload["source"], payload["external_id"]),
        ).fetchone()
    if row is not None:
        return dict(row)
    resolved = {
        "listing_id": payload.get("listing_id"),
        "source": payload.get("source"),
        "external_id": payload.get("external_id"),
        "title": payload.get("title"),
        "url": payload.get("url"),
        "vertical": payload.get("vertical"),
        "policy_version": payload.get("policy_version"),
    }
    for name in _NEW_LISTING_COLS:
        resolved[name] = payload.get(name)
    return resolved


def _draft_queue(conn: sqlite3.Connection) -> tuple[list | None, int | None]:
    """Draft-ready listings straight from queries.draft_queue (no duplicate
    condition to drift from); first _MINI_QUEUE_LIMIT rows + the full total.
    (None, None) when the schema is too old for the helper's query."""
    try:
        rows = queries.draft_queue(conn, limit=_DRAFT_SCAN_LIMIT)
    except sqlite3.OperationalError:
        return None, None
    return rows[:_MINI_QUEUE_LIMIT], len(rows)


# A sent/replied/won proof event may sit on the response or on its listing
# (legacy imports write listing events), same as queries._OFFER_SENT_EVENT.
_EVENT_METRIC_SQL = (
    " SELECT COUNT(DISTINCT r.id) FROM response r WHERE EXISTS ("
    " SELECT 1 FROM event e WHERE e.type = ? AND ("
    " (e.entity_type = 'response' AND e.entity_id = r.id)"
    " OR (e.entity_type = 'listing' AND e.entity_id = r.listing_id)))"
)


def _response_metrics(conn: sqlite3.Connection) -> dict:
    """Sent/replied/won response counts and the reply rate in percent; every
    value is None when the schema cannot be queried (rendered as dashes)."""
    metrics: dict = {"sent": None, "replied": None, "won": None, "reply_rate": None}
    try:
        for key in ("sent", "replied", "won"):
            metrics[key] = conn.execute(_EVENT_METRIC_SQL, (key,)).fetchone()[0]
    except sqlite3.OperationalError:
        return metrics
    if metrics["sent"]:
        metrics["reply_rate"] = round(100 * metrics["replied"] / metrics["sent"])
    return metrics


def _followup_queue(
    conn: sqlite3.Connection,
) -> tuple[list | None, int | None, int | None]:
    """Open follow-ups (first _MINI_QUEUE_LIMIT, earliest due first) + open
    and due counts; kind/attempt_no exist only after migration 004."""
    cols = _table_columns(conn, "followup")
    extra = "".join(f", f.{name}" for name in ("kind", "attempt_no") if name in cols)
    sql = (
        " SELECT f.id, f.due_at, l.source, l.external_id, l.url, l.title,"
        " r.status AS response_status, r.channel" + extra
        + " FROM followup f"
        " JOIN listing l ON l.id = f.listing_id"
        " LEFT JOIN response r ON r.id = f.response_id"
        " WHERE f.status = 'open'"
        " ORDER BY f.due_at, f.id"
    )
    try:
        rows = [dict(row) for row in conn.execute(sql + " LIMIT ?", (_MINI_QUEUE_LIMIT,))]
        open_count = conn.execute(
            "SELECT COUNT(*) FROM followup WHERE status = 'open'"
        ).fetchone()[0]
        due_count = conn.execute(
            "SELECT COUNT(*) FROM followup WHERE status = 'open' AND due_at <= ?",
            (utc_now(),),
        ).fetchone()[0]
    except sqlite3.OperationalError:
        return None, None, None
    return rows, int(open_count), int(due_count)


def _alert_queue(conn: sqlite3.Connection) -> tuple[list | None, int | None]:
    """Pending alerts (first _MINI_QUEUE_LIMIT) + the pending total; attempts
    exists only after migration 004."""
    cols = _table_columns(conn, "alert_outbox")
    extra = ", attempts" if "attempts" in cols else ""
    sql = (
        " SELECT alert_key, chat_id, text, created_at" + extra
        + " FROM alert_outbox WHERE status = 'pending' ORDER BY id"
    )
    try:
        rows = [dict(row) for row in conn.execute(sql + " LIMIT ?", (_MINI_QUEUE_LIMIT,))]
        pending = conn.execute(
            "SELECT COUNT(*) FROM alert_outbox WHERE status = 'pending'"
        ).fetchone()[0]
    except sqlite3.OperationalError:
        return None, None
    return rows, int(pending)


def _count_fit(conn: sqlite3.Connection, cols: set) -> int | None:
    """Listings with a non-NULL fit; None when the column does not exist."""
    if "fit" not in cols:
        return None
    return conn.execute(
        "SELECT COUNT(*) FROM listing WHERE fit IS NOT NULL"
    ).fetchone()[0]


def _sendability_breakdown(conn: sqlite3.Connection, cols: set) -> list | None:
    """Sendability chip counts; None when the column does not exist."""
    if "sendability" not in cols:
        return None
    counts = {
        row[0]: row[1]
        for row in conn.execute(
            "SELECT sendability, COUNT(*) FROM listing GROUP BY sendability"
        )
    }
    return _ordered(counts, _SENDABILITY_ORDER)


def _page(data: dict) -> str:
    page_top = (
        _PAGE_TOP.replace("__CSS__", _CSS)
        .replace("__GENERATED__", _e(data["generated_at"]))
    )
    parts = [
        page_top,
        _summary_html(data),
        _sources_html(data["sources"]),
        _queue_html(data["queue"], data["queue_total"], data["triage_total"]),
        _mini_queue_html(
            "triage-queue", "Триаж-очередь", data["triage"], data["triage_total"]
        ),
        _mini_queue_html(
            "draft-queue", "Готовы к черновику", data["draft"], data["draft_total"]
        ),
        _followups_html(data),
        _alerts_html(data),
        _listings_html(data),
    ]
    if data["listings"]:
        parts.append(f"<script>\n{_SCRIPT}\n</script>")
    parts.append(_PAGE_BOTTOM)
    return "\n".join(parts)


def _ordered(mapping: dict, order: tuple) -> list:
    """GROUP BY output in a fixed logical order, unknown keys last (by name)."""
    def sort_key(item):
        name = item[0]
        return (order.index(name) if name in order else len(order), name)
    return sorted(mapping.items(), key=sort_key)


def _chips(counts: list) -> str:
    return "".join(
        f'<span class="chip"><b>{value}</b>{_e(key)}</span>' for key, value in counts
    )


def _summary_html(data: dict) -> str:
    report = data["report"]
    events = report["events_by_type"]
    events_detail = ", ".join(f"{name} {value}" for name, value in sorted(events.items()))
    kpis = (
        ("листингов", report["listings_total"], ""),
        ("extra-fit", report["extra_fit_listings"], ""),
        ("с fit", data["fit_count"], ""),
        ("в триаже", data["triage_total"], "listing_ids в pending jobs kind='triage'"),
        ("к черновику", data["draft_total"],
         "allow/extra_fit, review new/triaged, без proposal/response"),
        ("follow-up", data["followup_open"],
         "followup status='open'; due: due_at <= now"),
        ("алерты", data["alerts_pending"], "alert_outbox status='pending'"),
        ("откликов", report["responses_total"], ""),
        ("связей дублей", report["duplicate_links"], ""),
        ("событий", sum(events.values()), events_detail or "нет"),
    )
    kpi_parts = []
    for label, value, detail in kpis:
        title_attr = f' title="{_e(detail)}"' if detail else ""
        kpi_parts.append(
            f'<span class="kpi"{title_attr}><b>{_kpi_value(value)}</b>'
            f"<span>{_e(label)}</span></span>"
        )
    funnel = data["metrics"]
    funnel_chips = [
        ("отправлено", _kpi_value(funnel["sent"])),
        ("ответов", _kpi_value(funnel["replied"])),
        ("сделок", _kpi_value(funnel["won"])),
        ("reply rate", f'{funnel["reply_rate"]}%' if funnel["reply_rate"] is not None
         else _DASH),
    ]
    groups = (
        ("По источникам", sorted(report["listings_by_source"].items())),
        ("По review", _ordered(report["listings_by_review"], _REVIEW_ORDER)),
        ("По state", _ordered(report["listings_by_state"], _STATE_ORDER)),
        ("По sendability", data["sendability"]),
        ("Отклики по статусам", _ordered(report["responses_by_status"], _RESPONSE_ORDER)),
        ("Воронка", funnel_chips if funnel["sent"] is not None else None),
    )
    group_html = "".join(
        f'<div><h3>{_e(title)}</h3><p class="chips">{_chips(counts)}</p></div>'
        for title, counts in groups
        if counts
    )
    return (
        '<section id="summary" aria-label="Сводка"><h2>Сводка</h2>'
        f'<div class="kpis">{"".join(kpi_parts)}</div>'
        f'<div class="groups">{group_html}</div></section>'
    )


def _pair(left, right) -> str:
    """'a / b' cell with zeros filled in; a dash when both sides are missing."""
    if left is None and right is None:
        return _DASH
    return f"{_e(0 if left is None else left)} / {_e(0 if right is None else right)}"


def _sources_html(sources: list | None) -> str:
    head = (
        '<section id="sources" aria-label="Здоровье источников">'
        "<h2>Здоровье источников</h2>"
    )
    if sources is None:
        return head + (
            '<p class="empty">Таблица source_state отсутствует — старая схема'
            " без миграции 002.</p></section>"
        )
    if not sources:
        return head + '<p class="empty">Источники ещё не запускались.</p></section>'
    rows = []
    for s in sources:
        status = s["status"] if s["status"] not in (None, "") else "never"
        cls = {"ok": "ok", "error": "err"}.get(str(status), "")
        note_bits = []
        if s["note"]:
            note_bits.append(str(s["note"]))
        if s["error"]:
            note_bits.append(f"ошибка: {s['error']}")
        rows.append(
            f"<tr><td>{_e(s['source'])}</td>"
            f'<td class="{cls}">{_e(status)}</td>'
            f"<td>{_show(s['last_run_at'])}</td><td>{_show(s['last_ok_at'])}</td>"
            f"<td>{_show(s['last_error_at'])}</td><td>{_show(s['failures'])}</td>"
            f"<td>{_pair(s['fetched'], s['new'])}</td>"
            f"<td>{_pair(s['total_runs'], s['total_errors'])}</td>"
            f"<td>{_e(' · '.join(note_bits)) if note_bits else _DASH}</td></tr>"
        )
    header = (
        "<tr><th>Источник</th><th>Статус</th><th>Последний запуск</th>"
        "<th>Последний OK</th><th>Последняя ошибка</th><th>Ошибок подряд</th>"
        "<th>fetched / new</th><th>Запуски / ошибки</th><th>Заметка / ошибка</th></tr>"
    )
    return (
        head + '<div class="table-wrap"><table><thead>' + header + "</thead><tbody>"
        + "".join(rows) + "</tbody></table></div></section>"
    )


def _queue_html(queue: list | None, total: int, triage_total: int) -> str:
    head = (
        '<section id="queue" aria-label="Очередь деталей">'
        f'<h2>Очередь деталей <span class="count">{total}</span>'
        f'<span class="muted"> · триаж: {triage_total}</span></h2>'
    )
    if queue is None:
        return head + '<p class="empty">Таблица job отсутствует — старая схема.</p></section>'
    if not queue:
        return head + '<p class="empty">Очередь пуста: pending detail jobs нет.</p></section>'
    rows = []
    for job in queue:
        url = str(job["url"]) if _is_url(job["url"]) else ""
        parts = [str(x) for x in (job["source"], job["external_id"]) if x]
        id_text = "/".join(parts) if parts else _DASH
        id_html = (
            f'<a href="{_e(url)}" target="_blank" rel="noopener">{_e(id_text)}</a>'
            if url else _e(id_text)
        )
        link = (
            f'<a href="{_e(url)}" target="_blank" rel="noopener">открыть</a>'
            if url else _DASH
        )
        title = str(job["title"] or "")
        rows.append(
            f'<tr><td>{job["id"]}</td><td class="id">{id_html}</td>'
            f'<td class="title" title="{_e(title)}">'
            f"{_e(_clip(title)) if title else _DASH}</td>"
            f"<td>{_show(job['reason'])}</td><td>{link}</td></tr>"
        )
    header = (
        "<tr><th>Job</th><th>Источник / ID</th><th>Заголовок</th>"
        "<th>Причина</th><th>Ссылка</th></tr>"
    )
    more = (
        f'<p class="muted">Показаны первые {len(queue)} из {total}.</p>'
        if total > len(queue) else ""
    )
    return (
        head + '<div class="table-wrap"><table><thead>' + header + "</thead><tbody>"
        + "".join(rows) + "</tbody></table></div>" + more + "</section>"
    )


def _mini_queue_html(section_id: str, title: str, rows: list | None, total) -> str:
    """Shared table for the triage and draft queues: listing fields + decision."""
    head = (
        f'<section id="{_e(section_id)}" aria-label="{_e(title)}">'
        f'<h2>{_e(title)} <span class="count">{_kpi_value(total)}</span></h2>'
    )
    if rows is None:
        return head + '<p class="empty">Нет данных на этой схеме базы.</p></section>'
    if not rows:
        return head + '<p class="empty">Пусто.</p></section>'
    header = (
        "<tr><th>Источник / ID</th><th>Заголовок</th><th>Вертикаль</th><th>Fit</th>"
        "<th>Отправка</th><th>Приоритет</th><th>Решение</th></tr>"
    )
    more = (
        f'<p class="muted">Показаны первые {len(rows)} из {total}.</p>'
        if total is not None and total > len(rows) else ""
    )
    return (
        head + '<div class="table-wrap"><table><thead>' + header + "</thead><tbody>"
        + "".join(_mini_queue_row(row) for row in rows)
        + "</tbody></table></div>" + more + "</section>"
    )


def _mini_queue_row(row: dict) -> str:
    url = str(row["url"]) if _is_url(row["url"]) else ""
    parts = [str(x) for x in (row.get("source"), row.get("external_id")) if x]
    id_text = "/".join(parts) if parts else _DASH
    id_html = (
        f'<a href="{_e(url)}" target="_blank" rel="noopener">{_e(id_text)}</a>'
        if url else _e(id_text)
    )
    title = str(row.get("title") or "")
    return (
        f'<tr><td class="id">{id_html}</td>'
        f'<td class="title" title="{_e(title)}">'
        f"{_e(_clip(title)) if title else _DASH}</td>"
        f"<td>{_show(row.get('vertical'))}</td>"
        f"<td>{_show(row.get('fit'))}</td>"
        f"<td>{_sendability_cell(row.get('sendability'))}</td>"
        f"<td>{_show(row.get('priority'))}</td>"
        f"<td>{_show(row.get('decision'))}</td></tr>"
    )


def _followups_html(data: dict) -> str:
    """Open follow-ups sorted by due_at; kind/attempt_no need migration 004."""
    rows = data["followups"]
    open_count = data["followup_open"]
    due = data["followup_due"]
    head = (
        '<section id="followups" aria-label="Follow-up (due)">'
        f'<h2>Follow-up (due) <span class="count">{_kpi_value(open_count)}</span>'
        f'<span class="muted"> · due: {_kpi_value(due)}</span></h2>'
    )
    if rows is None:
        return head + '<p class="empty">Нет данных на этой схеме базы.</p></section>'
    if not rows:
        return head + '<p class="empty">Открытых follow-up нет.</p></section>'
    header = (
        "<tr><th>Источник / ID</th><th>Заголовок</th><th>Срок</th><th>Вид</th>"
        "<th>Попытка</th><th>Канал</th><th>Отклик</th><th>Просрочен?</th></tr>"
    )
    now = data["generated_at"]
    more = (
        f'<p class="muted">Показаны первые {len(rows)} из {open_count}.</p>'
        if open_count is not None and open_count > len(rows) else ""
    )
    return (
        head + '<div class="table-wrap"><table><thead>' + header + "</thead><tbody>"
        + "".join(_followup_row(row, now) for row in rows)
        + "</tbody></table></div>" + more + "</section>"
    )


def _followup_row(row: dict, now: str) -> str:
    url = str(row["url"]) if _is_url(row["url"]) else ""
    id_text = f"{row['source']}/{row['external_id']}"
    id_html = (
        f'<a href="{_e(url)}" target="_blank" rel="noopener">{_e(id_text)}</a>'
        if url else _e(id_text)
    )
    title = str(row.get("title") or "")
    due_at = str(row.get("due_at") or "")
    if due_at and due_at <= now:
        overdue = '<span class="err">да</span>'
    elif due_at:
        overdue = '<span class="warn">скоро</span>'
    else:
        overdue = _DASH
    return (
        f'<tr><td class="id">{id_html}</td>'
        f'<td class="title" title="{_e(title)}">'
        f"{_e(_clip(title)) if title else _DASH}</td>"
        f"<td>{_show(due_at)}</td>"
        f"<td>{_show(row.get('kind'))}</td>"
        f"<td>{_show(row.get('attempt_no'))}</td>"
        f"<td>{_show(row.get('channel'))}</td>"
        f"<td>{_show(row.get('response_status'))}</td>"
        f"<td>{overdue}</td></tr>"
    )


def _alerts_html(data: dict) -> str:
    """Pending alerts from alert_outbox; attempts needs migration 004."""
    rows = data["alerts"]
    pending = data["alerts_pending"]
    head = (
        '<section id="alerts" aria-label="Алерты">'
        f'<h2>Алерты (pending) <span class="count">{_kpi_value(pending)}</span></h2>'
    )
    if rows is None:
        return head + '<p class="empty">Нет данных на этой схеме базы.</p></section>'
    if not rows:
        return head + '<p class="empty">Нет алертов в очереди.</p></section>'
    header = (
        "<tr><th>Ключ</th><th>Чат</th><th>Текст</th><th>Создан</th><th>Попыток</th></tr>"
    )
    more = (
        f'<p class="muted">Показаны первые {len(rows)} из {pending}.</p>'
        if pending is not None and pending > len(rows) else ""
    )
    return (
        head + '<div class="table-wrap"><table><thead>' + header + "</thead><tbody>"
        + "".join(_alert_row(row) for row in rows)
        + "</tbody></table></div>" + more + "</section>"
    )


def _alert_row(row: dict) -> str:
    text = str(row.get("text") or "")
    return (
        f'<tr><td class="id">{_show(row.get("alert_key"))}</td>'
        f"<td>{_show(row.get('chat_id'))}</td>"
        f'<td class="title" title="{_e(text)}">'
        f"{_e(_clip(text)) if text else _DASH}</td>"
        f"<td>{_show(row.get('created_at'))}</td>"
        f"<td>{_show(row.get('attempts'))}</td></tr>"
    )


def _options(values: list, all_label: str, empty_label: str) -> str:
    parts = [f'<option value="all">{_e(all_label)}</option>']
    for value in values:
        label = empty_label if value == "" else value
        parts.append(f'<option value="{_e(value)}">{_e(label)}</option>')
    return "".join(parts)


def _listings_html(data: dict) -> str:
    listings = data["listings"]
    head = (
        '<section id="listings" aria-label="Листинги">'
        f'<h2>Листинги <span class="count">{len(listings)}</span></h2>'
    )
    if not listings:
        return head + '<p class="empty">Листингов нет — база пуста.</p></section>'
    report = data["report"]
    source_values = sorted({str(l["source"]) for l in listings})
    verticals = sorted({str(l["vertical"]) for l in listings if l["vertical"]})
    if any(not l["vertical"] for l in listings):
        verticals.append("")
    review_values = [k for k, _ in _ordered(report["listings_by_review"], _REVIEW_ORDER)]
    state_values = [k for k, _ in _ordered(report["listings_by_state"], _STATE_ORDER)]
    filters = (
        '<div class="filters">'
        '<input id="f-search" type="search" autocomplete="off"'
        ' placeholder="Поиск: заголовок или ID" aria-label="Поиск">'
        '<select id="f-source" aria-label="Источник">'
        f"{_options(source_values, 'все источники', '')}</select>"
        '<select id="f-vertical" aria-label="Вертикаль">'
        f"{_options(verticals, 'все вертикали', '(без вертикали)')}</select>"
        '<select id="f-send" aria-label="Отправка">'
        '<option value="all">отправка: любая</option>'
        '<option value="free">бесплатно</option>'
        '<option value="paid">платно</option>'
        '<option value="unknown">?</option>'
        '<option value="inaccessible">недоступно</option>'
        "</select>"
        '<select id="f-prio" aria-label="Приоритет">'
        '<option value="all">приоритет: любой</option>'
        '<option value="5">5</option><option value="4">4</option>'
        '<option value="3">3</option><option value="2">2</option>'
        '<option value="1">1</option>'
        "</select>"
        '<select id="f-review" aria-label="Review">'
        f"{_options(review_values, 'все review', '')}</select>"
        '<select id="f-state" aria-label="State">'
        f"{_options(state_values, 'все state', '')}</select>"
        '<label class="extra"><input type="checkbox" id="f-extra"> только extra-fit</label>'
        "</div>"
        f'<p class="row-count" id="row-count">Показано {len(listings)} из {len(listings)}</p>'
    )
    header = (
        "<tr><th>Источник / ID</th><th>Заголовок</th><th>Бюджет</th>"
        "<th>Вертикаль</th>"
        '<th title="extra-fit">★</th><th>Fit</th><th>Отправка</th><th>Приоритет</th>'
        "<th>state</th><th>review</th><th>Ответ</th><th>Связи</th><th>Увиден</th></tr>"
    )
    rows = "".join(_listing_row(l) for l in listings)
    return (
        head + filters
        + '<div class="table-wrap"><table class="listings"><thead>' + header
        + '</thead><tbody id="listing-rows">' + rows
        + "</tbody></table></div></section>"
    )


def _listing_row(l: dict) -> str:
    url = str(l["url"]) if _is_url(l["url"]) else ""
    id_text = f"{l['source']}/{l['external_id']}"
    id_html = (
        f'<a href="{_e(url)}" target="_blank" rel="noopener">{_e(id_text)}</a>'
        if url else _e(id_text)
    )
    title = str(l["title"] or "")
    search = html.escape(f"{title} {l['external_id']}".strip().lower(), quote=True)
    star = '<td class="star" title="extra-fit">★</td>' if l["extra_fit"] else "<td></td>"
    priority = l.get("priority")
    return (
        f'<tr data-row data-source="{_e(l["source"])}"'
        f' data-vertical="{_e(l["vertical"] or "")}"'
        f' data-review="{_e(l["review_state"])}" data-state="{_e(l["state"])}"'
        f' data-send="{_e(l.get("sendability") or "")}"'
        f' data-priority="{_e("" if priority is None else priority)}"'
        f' data-extra="{int(bool(l["extra_fit"]))}" data-search="{search}"'
        f' title="id {l["id"]} · опубликован: {_e(l["published_at"] or "—")}'
        f' · создан: {_e(l["created_at"] or "—")}">'
        f'<td class="id">{id_html}</td>'
        f'<td class="title" title="{_e(title)}">'
        f"{_e(_clip(title)) if title else _DASH}</td>"
        f"<td>{_show(l['budget_text'])}</td>"
        f"<td>{_show(l['vertical'])}</td>"
        f"{star}"
        f"<td>{_show(l.get('fit'))}</td>"
        f"<td>{_sendability_cell(l.get('sendability'))}</td>"
        f"<td>{_show(priority)}</td>"
        f"<td>{_e(l['state'])}</td>"
        f"<td>{_e(l['review_state'])}</td>"
        f"<td>{_show(l['response_status'])}</td>"
        f"<td>{_num(l['dup_count'])}</td>"
        f"<td>{_num(l['sightings'])}</td>"
        "</tr>"
    )


_CSS = """
:root {
  color-scheme: dark;
  --bg: #17181c;
  --panel: #1f2126;
  --ink: #e8eaf0;
  --muted: #9aa0b0;
  --line: #2d3037;
  --accent: #8ea0ff;
  --ok: #7fe0a0;
  --err: #ff8f8f;
  --warn: #f0b35a;
}
* { box-sizing: border-box; }
[hidden] { display: none !important; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--ink);
  font: 15px/1.5 "Segoe UI", -apple-system, Arial, sans-serif;
}
header.top, main, footer {
  max-width: 1240px;
  margin: 0 auto;
  padding-left: 16px;
  padding-right: 16px;
}
header.top { padding-top: 22px; }
h1 { margin: 0 0 4px; font-size: 22px; }
h2 { margin: 30px 0 10px; font-size: 17px; }
h3 {
  margin: 0 0 6px;
  font-size: 12px;
  font-weight: 600;
  color: var(--muted);
  text-transform: uppercase;
  letter-spacing: 0.04em;
}
.muted, .count { color: var(--muted); }
.count { font-weight: 400; font-size: 14px; }
.kpis { display: flex; flex-wrap: wrap; gap: 8px; margin: 14px 0 16px; }
.kpi {
  padding: 8px 12px;
  background: var(--panel);
  border: 1px solid var(--line);
  border-radius: 8px;
}
.kpi b { font-size: 18px; margin-right: 6px; }
.groups { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 12px; }
.chips { display: flex; flex-wrap: wrap; gap: 6px; margin: 0; }
.chip {
  padding: 2px 9px;
  border: 1px solid var(--line);
  border-radius: 999px;
  background: var(--panel);
  font-size: 13px;
}
.chip b { margin-right: 5px; }
.table-wrap { overflow-x: auto; border: 1px solid var(--line); border-radius: 8px; }
table { border-collapse: collapse; width: 100%; font-size: 14px; }
th, td {
  text-align: left;
  padding: 7px 10px;
  border-bottom: 1px solid var(--line);
  vertical-align: top;
}
th { color: var(--muted); font-size: 12px; font-weight: 600; white-space: nowrap; }
tbody tr:last-child td { border-bottom: 0; }
a { color: var(--accent); text-decoration: none; }
a:hover { text-decoration: underline; }
td.id { white-space: nowrap; font-family: Consolas, Menlo, monospace; font-size: 12.5px; }
td.title { min-width: 240px; overflow-wrap: anywhere; }
td.star { color: var(--warn); white-space: nowrap; }
.ok { color: var(--ok); }
.err { color: var(--err); }
.warn { color: var(--warn); }
.filters { display: flex; flex-wrap: wrap; gap: 8px; margin: 12px 0; align-items: center; }
.filters input[type="search"], .filters select {
  min-height: 34px;
  padding: 6px 10px;
  border: 1px solid var(--line);
  border-radius: 6px;
  background: var(--panel);
  color: var(--ink);
  font: inherit;
}
.filters input[type="search"] { flex: 2 1 220px; }
.filters select { flex: 1 1 150px; }
label.extra {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-height: 34px;
  color: var(--muted);
  cursor: pointer;
}
.row-count { color: var(--muted); font-size: 13px; margin: 10px 0; }
.empty { color: var(--muted); padding: 12px 0; }
footer { padding-top: 8px; padding-bottom: 28px; font-size: 13px; }
@media (max-width: 720px) {
  h1 { font-size: 19px; }
  h2 { font-size: 16px; }
  th, td { padding: 6px 8px; font-size: 13px; }
  td.title { min-width: 180px; }
}
"""

# Client-side filters read row state from data-* attributes only: no DB text
# is ever inlined into script code.
_SCRIPT = """
(function () {
  var rows = Array.prototype.slice.call(
    document.querySelectorAll("#listing-rows tr")
  );
  var counter = document.getElementById("row-count");
  var ids = [
    "f-search", "f-source", "f-vertical", "f-send", "f-prio",
    "f-review", "f-state", "f-extra"
  ];
  function value(id) { return document.getElementById(id).value; }
  function apply() {
    var query = value("f-search").trim().toLowerCase();
    var source = value("f-source");
    var vertical = value("f-vertical");
    var send = value("f-send");
    var prio = value("f-prio");
    var review = value("f-review");
    var state = value("f-state");
    var extra = document.getElementById("f-extra").checked;
    var shown = 0;
    rows.forEach(function (row) {
      var d = row.dataset;
      var visible = (!query || d.search.indexOf(query) !== -1)
        && (source === "all" || d.source === source)
        && (vertical === "all" || d.vertical === vertical)
        && (send === "all" || d.send === send)
        && (prio === "all" || d.priority === prio)
        && (review === "all" || d.review === review)
        && (state === "all" || d.state === state)
        && (!extra || d.extra === "1");
      row.hidden = !visible;
      if (visible) { shown += 1; }
    });
    counter.textContent = "Показано " + shown + " из " + rows.length;
  }
  ids.forEach(function (id) {
    var el = document.getElementById(id);
    el.addEventListener(el.type === "checkbox" ? "change" : "input", apply);
  });
  apply();
})();
"""

_PAGE_TOP = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#17181c">
<title>Sales OS — борд</title>
<style>__CSS__</style>
</head>
<body>
<header class="top">
<h1>Sales OS — борд</h1>
<p class="muted">Сгенерировано: __GENERATED__ · офлайн-страница из SQLite,
внешних ресурсов нет.</p>
</header>
<main>
"""

_PAGE_BOTTOM = """</main>
<footer class="muted">Sales OS · статический борд из SQLite; обновляется повторной генерацией.</footer>
</body>
</html>
"""
