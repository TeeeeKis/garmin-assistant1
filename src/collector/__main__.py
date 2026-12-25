"""Команды сборщика.

collector check                    проверить ключ
collector sync [--days N] [--show] забрать последние N дней (по умолчанию 3)

Пока загружается только сон. Остальные метрики и backfill появятся после проверки.
"""

import argparse
import json
import logging
import os
import sqlite3
import sys
from datetime import date, timedelta

from dotenv import load_dotenv

from collector.api import ApiError, GarminApi
from collector.sync import logged_run, sync_sleep
from common import endpoints
from common.db import connect
from common.migrate import migrate
from common.timeutil import LOCAL_TZ, local_today

MAX_DAYS = 31  # больше Garmin за один запрос сна не отдаёт


def days_count(text: str) -> int:
    if not text.isdecimal() or not 1 <= int(text) <= MAX_DAYS:
        raise argparse.ArgumentTypeError(f"нужно число от 1 до {MAX_DAYS}")
    return int(text)


def make_api() -> GarminApi:
    return GarminApi(os.environ.get("GARMIN_PERSONAL_API_KEY", ""))


def check() -> None:
    with make_api() as api:
        expires = api.new_token().astimezone(LOCAL_TZ)
    print(f"Ключ принят. Токен действует до {expires:%Y-%m-%d %H:%M}.")


def sync(days: int, show: bool) -> None:
    end = local_today()
    start = end - timedelta(days=days - 1)
    conn = connect()
    try:
        migrate(conn)
        with logged_run(conn), make_api() as api:
            sync_sleep(conn, api, start, end)
        if show:
            show_sleep(conn, start, end)
    finally:
        conn.close()


def show_sleep(conn: sqlite3.Connection, start: date, end: date) -> None:
    """Показать сохранённый сон, чтобы сверить его с Garmin Connect."""
    rows = conn.execute(
        "SELECT date_key, payload_json FROM raw_payloads "
        "WHERE endpoint = ? AND date_key BETWEEN ? AND ? ORDER BY date_key",
        (endpoints.SLEEP, start.isoformat(), end.isoformat()),
    )
    for day, payload in rows:
        item = json.loads(payload)
        if item is None:
            print(f"{day}  нет данных")
            continue
        seconds = item.get("sleepTimeSeconds")
        length = "нет" if seconds is None else f"{seconds // 3600} ч {seconds % 3600 // 60:02} мин"
        print(
            f"{day}  сон: {length}  начало: {item.get('sleepStartTimestampLocal')}"
            f"  sleepScores: {json.dumps(item.get('sleepScores'), ensure_ascii=False)}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="collector", description="Сборщик данных Garmin")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="проверить ключ Garmin")
    sync_parser = commands.add_parser("sync", help="забрать последние дни")
    sync_parser.add_argument("--days", type=days_count, default=3, help="по умолчанию 3")
    sync_parser.add_argument("--show", action="store_true", help="показать сохранённый сон")
    args = parser.parse_args(argv)

    try:
        if args.command == "check":
            check()
        else:
            sync(args.days, args.show)
    except ApiError as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 1
    return 0


def entry() -> None:
    # Windows при выводе в файл берёт старую кодировку. Без кириллицы в ней print упал бы
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")
    try:
        # Переменные окружения важнее файла: в Docker их задаёт Compose.
        # utf-8-sig: редакторы Windows могут поставить в начало файла метку BOM
        load_dotenv(".env", interpolate=False, encoding="utf-8-sig")
    except UnicodeDecodeError:
        sys.exit("Ошибка: файл .env не в UTF-8, сохраните его в этой кодировке")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    sys.exit(main())


if __name__ == "__main__":
    entry()
