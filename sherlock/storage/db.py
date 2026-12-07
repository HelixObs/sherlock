"""Sherlock's own SQLite store: sessions and the audit log.

The file lives at $SHERLOCK_DATA_DIR/sherlock.db. With SHERLOCK_DATA_DIR
unset, nothing is persisted: sessions live only in memory and audit rows
are dropped.

Only the API process writes here, so one SQLite file is enough. Calls run
in a worker thread so the event loop never waits on disk.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from pathlib import Path

log = logging.getLogger(__name__)

DATA_DIR = os.environ.get("SHERLOCK_DATA_DIR", "")
_MIGRATIONS = Path(__file__).parent / "migrations"


def enabled() -> bool:
    return bool(DATA_DIR)


def path() -> Path:
    return Path(DATA_DIR) / "sherlock.db"


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(path(), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def _run(fn, *args):
    conn = _connect()
    try:
        with conn:
            return fn(conn, *args)
    finally:
        conn.close()


async def run(fn, *args):
    """Run fn(conn, *args) in one transaction on a worker thread."""
    return await asyncio.to_thread(_run, fn, *args)


def migrate() -> None:
    """Apply migrations in sherlock/migrations/ not yet recorded in
    schema_migrations, in filename order."""
    if not enabled():
        log.warning("SHERLOCK_DATA_DIR is not set: sessions and audit are not persisted")
        return
    Path(DATA_DIR).mkdir(parents=True, exist_ok=True)
    conn = _connect()
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name TEXT PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        done = {r["name"] for r in conn.execute("SELECT name FROM schema_migrations")}
        for f in sorted(_MIGRATIONS.glob("*.sql")):
            if f.name in done:
                continue
            conn.executescript(f"BEGIN;\n{f.read_text()}\nINSERT INTO schema_migrations (name) VALUES ('{f.name}');\nCOMMIT;")
            log.info("db: applied migration %s", f.name)
    finally:
        conn.close()
