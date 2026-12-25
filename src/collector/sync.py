"""Загрузка в raw_payloads. Формат строк: DECISIONS.md, решение 3."""

import json
import logging
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, timedelta
from time import sleep as real_sleep
from typing import Any

from collector.api import ApiError, GarminApi
from common import endpoints
from common.db import transaction
from common.timeutil import utc_now_iso

SERVICE = "collector"
# Своё имя, чтобы загрузку истории не приняли за свежую синхронизацию
BACKFILL_SERVICE = "collector_backfill"

WINDOW_DAYS = 28  # у сна предел 31 день, у HRV он в Swagger не указан
SETTLED_AFTER_DAYS = 3  # столько дней Garmin может досылать данные
# Есть хотя бы одно из этих полей: в записи сна или HRV есть данные
DATA_FIELDS = ("sleepTimeSeconds", "lastNightAvg")
MAX_ERRORS_IN_A_ROW = 3
BACKFILL_PAUSE = 1  # секунда между запросами: лимиты Garmin не опубликованы

log = logging.getLogger(__name__)


@contextmanager
def logged_run(conn: sqlite3.Connection, service: str = SERVICE) -> Iterator[None]:
    """Строка в sync_log: running, затем ok или error."""
    run_id = conn.execute(
        "INSERT INTO sync_log (service, started_at, status) VALUES (?, ?, 'running')",
        (service, utc_now_iso()),
    ).lastrowid

    def finish(status: str, error: str | None) -> None:
        conn.execute(
            "UPDATE sync_log SET finished_at = ?, status = ?, error = ? WHERE id = ?",
            (utc_now_iso(), status, error, run_id),
        )

    try:
        yield
    except ApiError as error:
        finish("error", str(error))
        raise
    except BaseException as error:
        # Чужой текст не пишем: в нём может быть что угодно
        finish("error", type(error).__name__)
        raise
    finish("ok", None)


def fetch_sleep(
    api: GarminApi, start: date, end: date, errors: "Errors"
) -> dict[str, Any]:
    return split_by_day("сон", api.sleep_summaries(start, end), start, end, errors)


def fetch_hrv(
    api: GarminApi, start: date, end: date, errors: "Errors"
) -> dict[str, Any]:
    body = api.hrv_summaries(start, end)
    if body is not None:  # None = ответ 204, данных нет
        if not isinstance(body, dict):
            raise ApiError(f"HRV: {type(body).__name__} вместо объекта")
        if "hrvSummaries" not in body:
            raise ApiError("HRV: в ответе нет hrvSummaries")
        body = body["hrvSummaries"]
    return split_by_day("HRV", body, start, end, errors)


def fetch_activities(
    api: GarminApi, start: date, end: date, errors: "Errors"
) -> dict[str, Any]:
    by_day: dict[str, Any] = {day: [] for day in days_between(start, end)}
    seen = set()
    for item in api.activities(start, end):
        started = item.get("startTimeLocal") if isinstance(item, dict) else None
        day = started[:10] if isinstance(started, str) else None
        if day not in by_day:
            raise ApiError("тренировки: startTimeLocal нет или он вне запрошенных дней")
        # Пока листали страницы, могла добавиться тренировка и сдвинуть список
        if item.get("activityId") not in seen:
            by_day[day].append(item)
            seen.add(item.get("activityId"))
    return by_day


def fetch_summary(api: GarminApi, day: date) -> dict[str, Any]:
    body = api.daily_summary(day)
    if body is not None:
        if not isinstance(body, dict):
            raise ApiError(f"сводка дня: {type(body).__name__} вместо объекта")
        # Без даты это не сводка, а, например, сообщение об ошибке со статусом 200
        if body.get("calendarDate") != day.isoformat():
            raise ApiError(f"сводка дня: в ответе за {day} нет этой даты в calendarDate")
    return {day.isoformat(): body}


# Эти три отдают период одним запросом, сводка только один день
RANGED = (
    ("сон", endpoints.SLEEP, fetch_sleep),
    ("HRV", endpoints.HRV, fetch_hrv),
    ("тренировки", endpoints.ACTIVITIES, fetch_activities),
)


class Errors:
    """Сбой одного запроса не мешает остальным, но запуск закончится ошибкой."""

    def __init__(self) -> None:
        self.messages: list[str] = []
        self.in_a_row = 0

    @contextmanager
    def collect(self) -> Iterator[None]:
        try:
            yield
        except ApiError as error:
            if error.stops_run:
                raise
            self.add(str(error))
            self.in_a_row += 1
            if self.in_a_row == MAX_ERRORS_IN_A_ROW:  # похоже, Garmin не работает совсем
                self.raise_if_any()
        else:
            self.in_a_row = 0

    def add(self, message: str) -> None:
        log.error("%s", message)
        self.messages.append(message)

    def raise_if_any(self) -> None:
        if self.messages:
            rest = len(self.messages) - 3
            text = "; ".join(self.messages[:3]) + (f"; и ещё {rest}" if rest > 0 else "")
            raise ApiError(text)


def sync_days(conn: sqlite3.Connection, api: GarminApi, start: date, end: date) -> None:
    """Запросить все дни заново: Garmin досылает данные позже."""
    errors = Errors()
    for name, endpoint, fetch in RANGED:
        with errors.collect():
            save_days(conn, endpoint, name, fetch(api, start, end, errors))
    for day in days_between(start, end):
        with errors.collect():
            summary = fetch_summary(api, date.fromisoformat(day))
            save_days(conn, endpoints.DAILY_SUMMARY, "сводка", summary)
    errors.raise_if_any()


def backfill(
    conn: sqlite3.Connection,
    api: GarminApi,
    start: date,
    end: date,
    sleep: Callable[[float], None] = real_sleep,
) -> None:
    """Загрузить историю от новых дней к старым.

    Место остановки отдельно не хранится: каждый ответ сразу попадает в raw_payloads,
    а при следующем запуске запрашиваются только дни, которых там нет.
    """
    errors = Errors()
    while end >= start:
        first = max(start, end - timedelta(days=WINDOW_DAYS - 1))
        for name, endpoint, fetch in RANGED:
            missing = missing_days(conn, endpoint, first, end)
            if missing:
                with errors.collect():
                    by_day = fetch(api, missing[0], missing[-1], errors)
                    save_days(conn, endpoint, name, by_day)
                sleep(BACKFILL_PAUSE)
        for day in reversed(missing_days(conn, endpoints.DAILY_SUMMARY, first, end)):
            with errors.collect():
                save_days(conn, endpoints.DAILY_SUMMARY, "сводка", fetch_summary(api, day))
            sleep(BACKFILL_PAUSE)
        log.info("история: %s..%s пройдены", first, end)
        end = first - timedelta(days=1)
    errors.raise_if_any()


def missing_days(conn: sqlite3.Connection, endpoint: str, start: date, end: date) -> list[date]:
    """Дни, которых нет в базе или которые получены слишком рано и могли измениться."""
    done = {
        row["date_key"]
        for row in conn.execute(
            "SELECT date_key FROM raw_payloads WHERE endpoint = ? "
            "AND date_key BETWEEN ? AND ? AND date(fetched_at) >= date(date_key, ?)",
            (endpoint, start.isoformat(), end.isoformat(), f"+{SETTLED_AFTER_DAYS} days"),
        )
    }
    return [date.fromisoformat(day) for day in days_between(start, end) if day not in done]


def days_between(start: date, end: date) -> list[str]:
    return [(start + timedelta(days=n)).isoformat() for n in range((end - start).days + 1)]


def split_by_day(
    name: str, items: Any, start: date, end: date, errors: "Errors"
) -> dict[str, Any]:
    """Список элементов с calendarDate -> день: элемент. None = за день данных нет.

    Запись, которую нельзя отнести к дню, не мешает остальным. Если в ней есть данные,
    запуск закончится ошибкой, а дни, к которым она могла относиться, не попадут
    в результат: иначе они сохранились бы как дни без данных.
    """
    if items is None:  # пустое тело ответа
        items = []
    if not isinstance(items, list):
        raise ApiError(f"{name}: {type(items).__name__} вместо списка")
    by_day: dict[str, Any] = dict.fromkeys(days_between(start, end))
    repeated = set()
    lost_data = False
    for item in items:
        if not isinstance(item, dict):
            raise ApiError(f"{name}: в списке {type(item).__name__} вместо объекта")
        day = item.get("calendarDate")
        if not is_day(day):
            has_data = any(item.get(field) is not None for field in DATA_FIELDS)
            # Только имена полей: значения это данные о здоровье
            filled = ", ".join(sorted(key for key, value in item.items() if value is not None))
            text = (
                f"{name}: запись без даты (calendarDate: {type(day).__name__}), "
                f"{'данные есть' if has_data else 'данных нет'}, заполнены поля: {filled or 'нет'}"
            )
            if has_data:
                lost_data = True
                errors.add(text)
            else:
                log.warning("%s", text)
        elif day not in by_day:
            log.warning("%s: пропущена запись за %s, этот день не запрашивали", name, day)
        elif by_day[day] is not None:
            repeated.add(day)
        else:
            by_day[day] = item
    for day in sorted(repeated):
        errors.add(f"{name}: две записи за {day}")
        del by_day[day]
    if lost_data:
        return {day: item for day, item in by_day.items() if item is not None}
    return by_day


def is_day(value: Any) -> bool:
    try:
        return date.fromisoformat(value).isoformat() == value
    except (TypeError, ValueError):
        return False


def save_days(
    conn: sqlite3.Connection, endpoint: str, name: str, by_day: dict[str, Any]
) -> None:
    """Записать дни одной транзакцией. Пустой ответ не затирает уже полученные данные."""
    if not by_day:
        return
    fetched_at = utc_now_iso()
    with transaction(conn):
        conn.executemany(
            """
            INSERT INTO raw_payloads (endpoint, date_key, payload_json, fetched_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (endpoint, date_key) DO UPDATE
            SET payload_json = excluded.payload_json, fetched_at = excluded.fetched_at
            WHERE excluded.payload_json <> 'null' OR raw_payloads.payload_json = 'null'
            """,
            [
                (endpoint, day, json.dumps(item, ensure_ascii=False), fetched_at)
                for day, item in by_day.items()
            ],
        )
    days = list(by_day)
    filled = sum(bool(item) for item in by_day.values())
    log.info("%s %s..%s: дней с данными %d из %d", name, days[0], days[-1], filled, len(days))
