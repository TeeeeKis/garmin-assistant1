"""Команды бота.

    bot run                                            работа в Telegram
    bot preview --date YYYY-MM-DD                      утренний отчёт
    bot preview --date YYYY-MM-DD --command "/week"    ответ на команду

preview печатает текст в терминал: ничего не отправляет и не пишет в базу.

TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID и DB_PATH берутся из окружения или из файла .env
в текущей папке. Окружение важнее файла.
"""

import argparse
import logging
import os
import re
import signal
import sqlite3
import sys
from datetime import date, datetime, time
from pathlib import Path

from dotenv import load_dotenv

from bot import replies
from bot.data import ReasonsError
from bot.service import Service
from bot.telegram import Telegram
from common.db import connect, db_path
from common.migrate import migrate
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


class RedactingFormatter(logging.Formatter):
    """Последний рубеж: вырезает токен из готовой строки лога вместе с traceback."""

    def __init__(self, token: str):
        super().__init__("%(asctime)s %(levelname)s %(name)s: %(message)s")
        self._token = token

    def format(self, record: logging.LogRecord) -> str:
        return super().format(record).replace(self._token, "***")


def read_config() -> tuple[str, int]:
    """Токен и chat_id из окружения. Неверные значения в ошибке не показываем."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise SystemExit("TELEGRAM_BOT_TOKEN не задан или записан с ошибкой.")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not re.fullmatch(r"-?[0-9]+", chat_id):
        raise SystemExit("TELEGRAM_CHAT_ID не задан или это не число.")
    return token, int(chat_id)


def run(path: Path) -> None:
    token, chat_id = read_config()
    handler = logging.StreamHandler()
    handler.setFormatter(RedactingFormatter(token))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    conn = connect(path)
    try:
        migrate(conn)
        service = Service(conn, Telegram(token), chat_id)
        signal.signal(signal.SIGTERM, service.stop)
        signal.signal(signal.SIGINT, service.stop)
        service.run()
    except KeyboardInterrupt:
        logging.getLogger("bot").info("бот остановлен")
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="bot", description="Telegram-бот garmin-assistant")
    commands = parser.add_subparsers(dest="action", required=True)
    show = commands.add_parser("preview", help="напечатать текст без отправки")
    show.add_argument("--date", type=date.fromisoformat, default=None, help="по умолчанию сегодня")
    show.add_argument("--command", default=None, help='например "/week"')
    show.add_argument("--db", type=Path, default=None, help="по умолчанию DB_PATH")
    work = commands.add_parser("run", help="принимать команды и слать утренний отчёт")
    work.add_argument("--db", type=Path, default=None, help="по умолчанию DB_PATH")
    args = parser.parse_args(argv)
    if args.action == "run":
        run(args.db or db_path())
        return
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # консоль Windows
    print(preview(args.db or db_path(), args.date or local_today(), args.command))


def entry() -> None:
    # Windows при выводе в файл берёт старую кодировку. Без кириллицы в ней print упал бы
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")
    try:
        # Переменные окружения важнее файла: в Docker их задаёт Compose
        load_dotenv(".env", interpolate=False)
    except UnicodeDecodeError:
        sys.exit("Ошибка: файл .env не в UTF-8, сохраните его в этой кодировке")
    main()


if __name__ == "__main__":
    entry()
