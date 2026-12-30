"""SQLite connection and migrations for the Sales OS shadow store."""

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

_MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def utc_now() -> str:
    """UTC timestamp in the canonical store format: YYYY-MM-DDTHH:MM:SSZ."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(path: str) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def apply_migrations(conn: sqlite3.Connection) -> list[str]:
    """Apply pending migrations in filename order; returns the versions applied.

    Idempotent: already-recorded versions are skipped, so the call order does not matter.
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    done = {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
    applied: list[str] = []
    for script in sorted(_MIGRATIONS_DIR.glob("*.sql")):
        version = script.stem
        if version in done:
            continue
        conn.executescript(script.read_text(encoding="utf-8"))
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)", (version, utc_now())
        )
        applied.append(version)
    conn.commit()
    return applied


def migrate(path: str) -> list[str]:
    """Open, migrate and close in one call; convenience for one-shot setup."""
    conn = connect(path)
    try:
        return apply_migrations(conn)
    finally:
        conn.close()
