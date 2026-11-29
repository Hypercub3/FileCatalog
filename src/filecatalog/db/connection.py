"""SQLite WAL connection factory and transaction helpers."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

_SCHEMA_PATH = Path(__file__).with_name("schema.sql")


def db_path(catalog_dir: str | Path) -> Path:
    return Path(catalog_dir) / "catalog.db"


def load_schema_sql() -> str:
    return _SCHEMA_PATH.read_text(encoding="utf-8")


def connect(catalog_dir_or_db: str | Path, *, init_schema: bool = True) -> sqlite3.Connection:
    """Open a WAL SQLite connection with foreign_keys=ON and busy_timeout=5000."""
    p = Path(catalog_dir_or_db)
    if p.suffix.lower() != ".db":
        p.mkdir(parents=True, exist_ok=True)
        p = db_path(p)
    else:
        p.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(str(p), timeout=10.0, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    if init_schema:
        ensure_schema(conn)
    return conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    sql = load_schema_sql()
    conn.executescript(sql)
    # executescript resets implicit transactions; re-assert pragmas explicitly
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")


@contextmanager
def immediate_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run a short BEGIN IMMEDIATE transaction, committing on success or rolling back on error."""
    conn.execute("BEGIN IMMEDIATE;")
    try:
        yield conn
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise
    else:
        if conn.in_transaction:
            conn.execute("COMMIT;")
