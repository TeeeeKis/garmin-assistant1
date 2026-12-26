"""Бэкап и восстановление через SQLite backup API.

Копия снимается из одного снимка базы вместе с числом строк, проверяется и только
потом получает своё имя. Недописанный файл за бэкап не примут.
"""

import logging
import os
import re
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path

from common.migrate import find_migrations, migrations_dir

KEEP = 14
DEFAULT_DIR = "data/backups"
NAME = re.compile(r"garmin-\d{4}-\d{2}-\d{2}\.db")

log = logging.getLogger(__name__)

Counts = dict[str, int]


class BackupError(Exception):
    pass


def backup_dir() -> Path:
    return Path(os.environ.get("BACKUP_DIR") or DEFAULT_DIR)


def list_backups(directory: Path) -> list[Path]:
    """От старых к новым. Чужие файлы в папке не трогаем."""
    if not directory.is_dir():
        return []
    return sorted(path for path in directory.iterdir() if NAME.fullmatch(path.name))


def count_rows(conn: sqlite3.Connection) -> Counts:
    tables = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        " ORDER BY name"
    ).fetchall()
    return {
        name: conn.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0] for (name,) in tables
    }


def _open(path: Path) -> sqlite3.Connection:
    """Только чтение: сам файл и его -wal не меняются, пустая база не создаётся."""
    if not path.is_file():
        raise BackupError(f"файла нет: {path}")
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, isolation_level=None)


def copy(source: Path, target: Path) -> Counts:
    """Копия с проверкой целостности и числа строк. target появляется только целиком."""
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".partial")
    partial.unlink(missing_ok=True)
    partial.touch(mode=0o600)  # внутри данные о здоровье
    try:
        with closing(_open(source)) as conn, closing(sqlite3.connect(partial)) as made:
            conn.execute("BEGIN")  # один снимок и для подсчёта, и для копии
            expected = count_rows(conn)
            conn.backup(made)
            # Один файл без -wal, его можно просто скопировать
            made.execute("PRAGMA journal_mode = DELETE")
            problems = [row[0] for row in made.execute("PRAGMA integrity_check")]
            found = count_rows(made)
        if problems != ["ok"]:
            raise BackupError(f"копия повреждена: {problems[0]}")
        if found != expected:
            raise BackupError("число строк в копии не совпало")
        os.replace(partial, target)
    except sqlite3.Error as error:
        raise BackupError(f"{source}: {error}") from error
    finally:
        partial.unlink(missing_ok=True)
    return found


def make_backup(source: Path, directory: Path, day: date) -> tuple[Path, Counts]:
    """Бэкап дня. Повтор в тот же день заменяет файл, лишние старые удаляются."""
    target = directory / f"garmin-{day.isoformat()}.db"
    counts = copy(source, target)
    for old in list_backups(directory)[:-KEEP]:
        old.unlink()
        log.info("удалён старый бэкап %s", old.name)
    return target, counts


def restore(source: Path, target: Path, replace: bool = False) -> Counts:
    """Восстановить в target. Прежняя база не удаляется, а переименовывается."""
    if target.exists() and not replace:
        raise BackupError(f"{target} уже есть. Чтобы заменить его, добавьте --replace")
    if target.exists() and target.samefile(source):
        raise BackupError("источник и цель это один файл")
    with closing(_open(source)) as conn:
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        except sqlite3.Error as error:
            raise BackupError(f"{source}: {error}") from error
    known = len(find_migrations(migrations_dir()))
    if not 1 <= version <= known:
        raise BackupError(f"{source}: версия схемы {version}, а код знает 1..{known}")

    ready = target.with_name(target.name + ".restored")
    counts = copy(source, ready)
    if target.exists():
        kept = f"{target.name}.before-{datetime.now(UTC):%Y%m%dT%H%M%SZ}"
        # -wal хранит последние записи прежней базы и не должен достаться новой
        for suffix in ("-wal", "-shm", ""):
            old = target.with_name(target.name + suffix)
            if old.exists():
                old.rename(target.with_name(kept + suffix))
        log.info("прежняя база сохранена: %s", target.with_name(kept))
    os.replace(ready, target)
    return counts
