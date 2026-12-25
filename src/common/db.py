"""Подключение к SQLite. Все сервисы открывают базу только через connect()."""

import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

DEFAULT_DB_PATH = "data/garmin.db"
BUSY_TIMEOUT_MS = 10_000


def db_path() -> Path:
    return Path(os.environ.get("DB_PATH") or DEFAULT_DB_PATH)


def _enable_wal(conn: sqlite3.Connection) -> None:
    """Включить WAL, если несколько сервисов впервые открыли базу одновременно.

    При смене режима SQLite может сразу вернуть "database is locked", не дожидаясь
    busy_timeout, поэтому ждём сами.
    """
    deadline = time.monotonic() + BUSY_TIMEOUT_MS / 1000
    while True:
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode != sqlite3.SQLITE_BUSY or time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    """Открыть базу: WAL, ожидание блокировки, строки с доступом по имени.

    Соединение в режиме автокоммита. Связанные записи делайте в transaction().
    Схему connect() не создаёт: для этого есть `python -m common.migrate`.
    """
    target = Path(path) if path is not None else db_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        _enable_wal(conn)
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA foreign_keys = ON")
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Всё или ничего: при исключении изменения откатываются."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
