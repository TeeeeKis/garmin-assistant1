"""Команды бота.

    bot preview --date YYYY-MM-DD                      утренний отчёт
    bot preview --date YYYY-MM-DD --command "/week"    ответ на команду

preview печатает текст в терминал: ничего не отправляет и не пишет в базу.
"""

import argparse
import sqlite3
import sys
from datetime import date, datetime, time
from pathlib import Path

from bot import replies
from bot.data import ReasonsError
from common.db import connect, db_path
from common.timeutil import LOCAL_TZ, local_today


def preview(path: Path, day: date, command: str | None) -> str:
    if not path.is_file():
        raise SystemExit(f"Базы нет: {path}")
    # Как будто сейчас 11:00 этого дня: от этого зависят «сегодня» и «вчера» в /status.
    now = datetime.combine(day, time(11), LOCAL_TZ)
    conn = connect(path)
    try:
        conn.execute("PRAGMA query_only = ON")
        return replies.reply(conn, command, now) if command else replies.morning(conn, now)
    except (ReasonsError, sqlite3.OperationalError) as error:
        raise SystemExit(f"Не удалось прочитать базу {path}: {error}") from error
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="bot", description="Telegram-бот garmin-assistant")
    commands = parser.add_subparsers(dest="action", required=True)
    show = commands.add_parser("preview", help="напечатать текст без отправки")
    show.add_argument("--date", type=date.fromisoformat, default=None, help="по умолчанию сегодня")
    show.add_argument("--command", default=None, help='например "/week"')
    show.add_argument("--db", type=Path, default=None, help="по умолчанию DB_PATH")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # консоль Windows
    print(preview(args.db or db_path(), args.date or local_today(), args.command))


if __name__ == "__main__":
    main()
