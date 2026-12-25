"""Загрузка в raw_payloads. Формат строк: DECISIONS.md, решение 3."""

import json
import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, timedelta
from typing import Any

from collector.api import ApiError, GarminApi
from common import endpoints
from common.db import transaction
from common.timeutil import utc_now_iso

SERVICE = "collector"

log = logging.getLogger(__name__)


@contextmanager
def logged_run(conn: sqlite3.Connection) -> Iterator[None]:
    """Строка в sync_log: running, затем ok или error."""
    run_id = conn.execute(
        "INSERT INTO sync_log (service, started_at, status) VALUES (?, ?, 'running')",
        (SERVICE, utc_now_iso()),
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


def sync_sleep(conn: sqlite3.Connection, api: GarminApi, start: date, end: date) -> None:
    by_day = split_by_day(api.sleep_summaries(start, end), start, end)
    save_days(conn, endpoints.SLEEP, by_day)
    empty = [day for day, item in by_day.items() if item is None]
    log.info("сон %s..%s: дней с данными %d из %d", start, end, len(by_day) - len(empty), len(by_day))
    if empty:
        log.info("сон, ответ без данных за: %s", ", ".join(empty))


def split_by_day(items: Any, start: date, end: date) -> dict[str, Any]:
    """Список элементов с calendarDate -> день: элемент. None = за день данных нет."""
    if items is None:  # пустое тело ответа
        items = []
    if not isinstance(items, list):
        raise ApiError(f"неожиданный ответ: {type(items).__name__} вместо списка")
    by_day: dict[str, Any] = {
        (start + timedelta(days=n)).isoformat(): None for n in range((end - start).days + 1)
    }
    for item in items:
        day = item.get("calendarDate") if isinstance(item, dict) else None
        if day not in by_day:
            raise ApiError("неожиданный ответ: calendarDate нет или он вне запрошенных дней")
        if by_day[day] is not None:
            raise ApiError(f"неожиданный ответ: две записи за {day}")
        by_day[day] = item
    return by_day


def save_days(conn: sqlite3.Connection, endpoint: str, by_day: dict[str, Any]) -> None:
    """Записать дни одной транзакцией. Пустой ответ не затирает уже полученные данные."""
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
