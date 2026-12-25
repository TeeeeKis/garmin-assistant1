"""Миграции: файлы migrations/NNNN_имя.sql по порядку.

Номер последней применённой миграции хранится в PRAGMA user_version,
поэтому дополнительная таблица не нужна.

Запуск: python -m common.migrate [--db ПУТЬ]
"""

import argparse
import os
import re
import sqlite3
from pathlib import Path

from common.console import use_utf8_output
from common.db import connect, db_path, transaction


def migrations_dir() -> Path:
    default = Path(__file__).resolve().parents[2] / "migrations"
    return Path(os.environ.get("MIGRATIONS_DIR") or default)


def find_migrations(directory: Path) -> list[tuple[int, Path]]:
    found = []
    for path in sorted(directory.glob("*.sql")):
        match = re.fullmatch(r"(\d{4})_\w+\.sql", path.name)
        if not match:
            raise ValueError(f"неверное имя миграции: {path.name}")
        found.append((int(match[1]), path))
    if not found:
        raise FileNotFoundError(f"нет миграций в {directory}")
    if [number for number, _ in found] != list(range(1, len(found) + 1)):
        raise ValueError(f"номера миграций должны идти подряд с 0001: {directory}")
    return found


def _statements(sql: str) -> list[str]:
    statements, buffer = [], ""
    for line in sql.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            statements.append(buffer)
            buffer = ""
    # Хвост из одних комментариев не ошибка, SQL без ';' ошибка.
    if re.sub(r"--[^\n]*", "", buffer).strip():
        raise ValueError("миграция обрывается на незаконченной команде")
    return statements


def migrate(conn: sqlite3.Connection, directory: Path | None = None) -> list[int]:
    """Применить недостающие миграции. Возвращает номера применённых сейчас."""
    migrations = find_migrations(directory or migrations_dir())
    applied = []
    for number, path in migrations:
        statements = _statements(path.read_text(encoding="utf-8"))
        with transaction(conn):
            # Версию читаем под блокировкой: два сервиса могут стартовать разом.
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > len(migrations):
                raise RuntimeError(f"база новее кода: версия {version}")
            if number <= version:
                continue
            for statement in statements:
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {number}")
        applied.append(number)
    return applied


def main() -> None:
    use_utf8_output()
    parser = argparse.ArgumentParser(description="Применить миграции к базе")
    parser.add_argument("--db", type=Path, default=None, help="по умолчанию DB_PATH")
    args = parser.parse_args()
    target = args.db or db_path()
    conn = connect(target)
    try:
        applied = migrate(conn)
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()
    print(f"{target}: применено {applied or 'ничего'}, версия схемы {version}")


if __name__ == "__main__":
    main()
