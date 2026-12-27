import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path


def _now() -> datetime:
    return datetime.now(timezone.utc)


def connect(path: str) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS seen ("
        "source TEXT NOT NULL, ext_id TEXT NOT NULL, first_seen TEXT NOT NULL, "
        "sent INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (source, ext_id))"
    )
    return conn


def is_seen(conn: sqlite3.Connection, source: str, ext_id: str) -> bool:
    row = conn.execute("SELECT 1 FROM seen WHERE source = ? AND ext_id = ?", (source, ext_id)).fetchone()
    return row is not None


def has_rows(conn: sqlite3.Connection, source: str, prefix: str = "") -> bool:
    if not prefix:
        return conn.execute("SELECT 1 FROM seen WHERE source = ? LIMIT 1", (source,)).fetchone() is not None
    # substr instead of LIKE: "_" in channel names is a LIKE wildcard; lower() folds ASCII only, which fits channel names
    row = conn.execute(
        "SELECT 1 FROM seen WHERE source = ? AND lower(substr(ext_id, 1, ?)) = lower(?) LIMIT 1",
        (source, len(prefix), prefix),
    ).fetchone()
    return row is not None


def mark_seen(conn: sqlite3.Connection, source: str, ext_id: str, sent: bool = False) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO seen (source, ext_id, first_seen, sent) VALUES (?, ?, ?, ?)",
        (source, ext_id, _now().isoformat(), int(sent)),
    )
    conn.commit()


def cleanup(conn: sqlite3.Connection, days: int = 60) -> None:
    conn.execute("DELETE FROM seen WHERE first_seen < ?", ((_now() - timedelta(days=days)).isoformat(),))
    conn.commit()
