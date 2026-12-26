"""Команды сборщика.

collector check                      проверить ключ
collector sync [--days N] [--show]   забрать последние N дней (по умолчанию 3)
collector backfill --from YYYY-MM-DD загрузить историю; повторный запуск продолжает
"""

import argparse
import json
import logging
import os
import sqlite3
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path, PureWindowsPath
from typing import Any

from dotenv import dotenv_values, load_dotenv

from collector.api import ApiError, GarminApi
from collector.sync import (
    BACKFILL_SERVICE,
    WINDOW_DAYS,
    backfill,
    days_between,
    logged_run,
    sync_days,
)
from common import endpoints
from common.db import connect
from common.migrate import migrate
from common.timeutil import LOCAL_TZ, local_today

KEY_NAME = "GARMIN_PERSONAL_API_KEY"
ENV_FILE = ".env"
MAX_DAYS = WINDOW_DAYS
RESUME_HINT = "Загруженное сохранено. Повторите ту же команду, чтобы продолжить."


def days_count(text: str) -> int:
    if not text.isdecimal() or not 1 <= int(text) <= MAX_DAYS:
        raise argparse.ArgumentTypeError(f"нужно число от 1 до {MAX_DAYS}")
    return int(text)


def past_date(text: str) -> date:
    try:
        day = date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError("нужна дата в виде YYYY-MM-DD") from None
    if day > local_today():
        raise argparse.ArgumentTypeError("дата ещё не наступила")
    return day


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


def print_note(note: str | None) -> None:
    if note:
        print(f"Замечание: {note}", file=sys.stderr)


def sync(days: int, show: bool) -> None:
    end = local_today()
    start = end - timedelta(days=days - 1)
    conn = connect()
    try:
        migrate(conn)
        with logged_run(conn) as run, make_api() as api:
            run.note = sync_days(conn, api, start, end)
        if show:
            show_days(conn, start, end)
    finally:
        conn.close()
    print_note(run.note)


def run_backfill(start: date) -> None:
    conn = connect()
    try:
        migrate(conn)
        with logged_run(conn, BACKFILL_SERVICE) as run, make_api() as api:
            run.note = backfill(conn, api, start, local_today())
    finally:
        conn.close()
    print(f"История с {start} загружена.")
    print_note(run.note)


def show_days(conn: sqlite3.Connection, start: date, end: date) -> None:
    """Показать сохранённые дни, чтобы сверить их с Garmin Connect."""

    def payload(endpoint: str, day: str) -> Any:
        row = conn.execute(
            "SELECT payload_json FROM raw_payloads WHERE endpoint = ? AND date_key = ?",
            (endpoint, day),
        ).fetchone()
        return json.loads(row["payload_json"]) if row else None

    def text(value: Any) -> str:
        return "нет" if value is None else str(value)

    for day in days_between(start, end):
        sleep = payload(endpoints.SLEEP, day) or {}
        hrv = payload(endpoints.HRV, day) or {}
        summary = payload(endpoints.DAILY_SUMMARY, day) or {}
        activities = payload(endpoints.ACTIVITIES, day) or []
        seconds = sleep.get("sleepTimeSeconds")
        length = "нет" if seconds is None else f"{seconds // 3600} ч {seconds % 3600 // 60:02} мин"
        score = ((sleep.get("sleepScores") or {}).get("overall") or {}).get("value")
        print(
            f"{day}  сон: {length}  начало: {local_clock(sleep.get('sleepStartTimestampGMT'))}"
            f"  оценка: {text(score)}  HRV: {text(hrv.get('lastNightAvg'))}"
        )
        print(
            f"            пульс покоя: {text(summary.get('restingHeartRate'))}"
            f"  стресс: {text(summary.get('averageStressLevel'))}"
            f"  Body Battery: {text(summary.get('bodyBatteryLowestValue'))}"
            f"..{text(summary.get('bodyBatteryHighestValue'))}"
            f"  шаги: {text(summary.get('totalSteps'))}"
        )
        for item in activities:
            kind = (item.get("activityType") or {}).get("typeKey")
            minutes = None if item.get("duration") is None else round(item["duration"] / 60)
            print(
                f"            тренировка: {text(kind)}  {item['startTimeLocal']}"
                f"  минут: {text(minutes)}  средний пульс: {text(item.get('averageHR'))}"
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
    sync_parser.add_argument("--show", action="store_true", help="показать сохранённые дни")
    backfill_parser = commands.add_parser("backfill", help="загрузить историю")
    backfill_parser.add_argument(
        "--from", dest="start", type=past_date, required=True, metavar="YYYY-MM-DD"
    )
    args = parser.parse_args(argv)

    try:
        if args.command == "check":
            check()
        elif args.command == "sync":
            sync(args.days, args.show)
        else:
            run_backfill(args.start)
    except KeyboardInterrupt:
        print("Прервано.", file=sys.stderr)
        if args.command == "backfill":
            print(RESUME_HINT, file=sys.stderr)
        return 130
    except ApiError as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        if not os.environ.get(KEY_NAME, "").strip():
            print(missing_key_hint(), file=sys.stderr)
        elif args.command == "backfill":
            print(RESUME_HINT, file=sys.stderr)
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
