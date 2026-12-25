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
from datetime import UTC, date, datetime, timedelta
from pathlib import Path, PureWindowsPath

from dotenv import dotenv_values, load_dotenv

from collector.api import ApiError, GarminApi
from collector.sync import logged_run, sync_sleep
from common import endpoints
from common.db import connect
from common.migrate import migrate
from common.timeutil import LOCAL_TZ, local_today

KEY_NAME = "GARMIN_PERSONAL_API_KEY"
ENV_FILE = ".env"
MAX_DAYS = 31  # больше Garmin за один запрос сна не отдаёт


def days_count(text: str) -> int:
    if not text.isdecimal() or not 1 <= int(text) <= MAX_DAYS:
        raise argparse.ArgumentTypeError(f"нужно число от 1 до {MAX_DAYS}")
    return int(text)


def make_api() -> GarminApi:
    return GarminApi(os.environ.get(KEY_NAME, ""))


def missing_key_hint() -> str:
    """Почему ключ не найден. Само значение не показываем."""
    path = Path(ENV_FILE).resolve()
    if not path.is_file():
        hint = f"Файла {path} нет."
        if path.with_name(".env.txt").is_file():
            hint += " Рядом лежит .env.txt: переименуйте его в .env."
        return hint
    values = dotenv_values(path, interpolate=False)
    if KEY_NAME not in values:
        return f"Файл {path} прочитан, но строки {KEY_NAME}=ключ в нём нет."
    if not (values[KEY_NAME] or "").strip():
        return (
            f"Файл {path} прочитан, но после {KEY_NAME}= пусто. Впишите ключ и сохраните файл. "
            "Если таких строк несколько, действует последняя."
        )
    return f"В {path} ключ есть, но его перекрывает пустая переменная окружения {KEY_NAME}."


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
        score = ((item.get("sleepScores") or {}).get("overall") or {}).get("value")
        print(
            f"{day}  сон: {length}  начало: {local_clock(item.get('sleepStartTimestampGMT'))}"
            f"  оценка: {'нет' if score is None else score}"
        )


def local_clock(value: int | str | None) -> str:
    """Время по Берлину. Garmin присылает миллисекунды, а в Swagger указана строка."""
    if value is None:
        return "нет"
    if isinstance(value, str):
        moment = datetime.fromisoformat(value)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
    else:
        moment = datetime.fromtimestamp(value / 1000, UTC)
    return f"{moment.astimezone(LOCAL_TZ):%Y-%m-%d %H:%M}"


def drop_own_path(argv: list[str]) -> list[str]:
    """Убрать путь к collector.exe, если он попал в аргументы.

    Так было один раз на Windows. Причина не найдена, на чистой Windows не повторяется.
    """
    if argv and PureWindowsPath(argv[0]).name.lower() == "collector.exe":
        return argv[1:]
    return argv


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
        if not os.environ.get(KEY_NAME, "").strip():
            print(missing_key_hint(), file=sys.stderr)
        return 1
    return 0


def entry() -> None:
    # Windows при выводе в файл берёт старую кодировку. Без кириллицы в ней print упал бы
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")
    try:
        # Переменные окружения важнее файла: в Docker их задаёт Compose
        load_dotenv(ENV_FILE, interpolate=False)
    except UnicodeDecodeError:
        sys.exit("Ошибка: файл .env не в UTF-8, сохраните его в этой кодировке")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    sys.exit(main(drop_own_path(sys.argv[1:])))


if __name__ == "__main__":
    entry()
