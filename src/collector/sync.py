"""Загрузка в raw_payloads. Формат строк: DECISIONS.md, решение 3."""

import json
import logging
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from time import sleep as real_sleep
from typing import Any

from collector.api import ApiError, GarminApi
from common import endpoints
from common.db import transaction
from common.timeutil import local_today, utc_now_iso

SERVICE = "collector"
# Своё имя, чтобы загрузку истории не приняли за свежую синхронизацию
BACKFILL_SERVICE = "collector_backfill"

WINDOW_DAYS = 28  # у сна предел 31 день, у HRV он в Swagger не указан
SETTLED_AFTER_DAYS = 3  # столько дней Garmin может досылать данные
MARGIN_DAYS = 1  # вместе с WINDOW_DAYS не больше 31
# Поля, которые Garmin заполняет и без записанной ночи. Имена из Swagger, кроме retro:
# его и заготовку с deviceRemCapable, retro, sleepNeed прислал живой API 2026-12-26
SERVICE_FIELDS = frozenset({
    "calendarDate", "id", "userProfilePK", "ageGroup", "retro", "sleepVersion",
    "deviceRemCapable", "sleepFromDevice", "sleepWindowConfirmed",
    "sleepWindowConfirmationType", "spo2Threshold",
    "sleepNeed", "nextSleepNeed", "sleepAlignment",
    "createTimeStamp", "status", "feedbackPhrase", "baseline",  # HRV
})
MAX_ERRORS_IN_A_ROW = 3
BACKFILL_PAUSE = 1  # секунда между запросами: лимиты Garmin не опубликованы

log = logging.getLogger(__name__)


@dataclass
class Run:
    note: str | None = None


@contextmanager
def logged_run(conn: sqlite3.Connection, service: str = SERVICE) -> Iterator["Run"]:
    """Строка в sync_log: running, затем ok или error. Замечания пишутся и при ok."""
    run = Run()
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
        yield run
    except ApiError as error:
        finish("error", str(error))
        raise
    except BaseException as error:
        # Чужой текст не пишем: в нём может быть что угодно
        finish("error", type(error).__name__)
        raise
    finish("ok", run.note)


def fetch_sleep(
    api: GarminApi, start: date, end: date, outcome: "Outcome"
) -> dict[str, Any]:
    return fetch_dated("сон", api.sleep_summaries, start, end, outcome)


def fetch_hrv(
    api: GarminApi, start: date, end: date, outcome: "Outcome"
) -> dict[str, Any]:
    def load(first: date, last: date) -> Any:
        body = api.hrv_summaries(first, last)
        if body is None:  # ответ 204, данных нет
            return None
        if not isinstance(body, dict):
            raise ApiError(f"HRV: {type(body).__name__} вместо объекта")
        if "hrvSummaries" not in body:
            raise ApiError("HRV: в ответе нет hrvSummaries")
        return body["hrvSummaries"]

    return fetch_dated("HRV", load, start, end, outcome)


def fetch_dated(
    name: str, load: Callable[[date, date], Any], start: date, end: date, outcome: "Outcome"
) -> dict[str, Any]:
    """День: запись. None = за день данных нет, дня нет в результате = неизвестно.

    Период просим с запасом в день с каждой стороны: если Garmin сдвинет границы на день,
    ни одна ночь не потеряется и не будет принята за пустую.
    """
    first = start - timedelta(days=MARGIN_DAYS)
    last = max(end, min(end + timedelta(days=MARGIN_DAYS), local_today()))
    by_day, shift, reasons = split_by_day(name, load(first, last), first, last)
    asked = days_between(start, end)
    unsure = [day for day in uncertain_days(by_day, shift) if day in asked]
    if unsure:
        reasons.append("Garmin прислал другой период")
    result = {day: by_day[day] for day in asked if day in by_day and day not in unsure}
    skipped = [day for day in asked if day not in result]
    if skipped:
        reasons.append(f"не записаны дни: {', '.join(skipped)}")
    if reasons:
        text = f"{name}: {'; '.join(reasons)}"
        if not result:
            raise ApiError(text)
        outcome.note(text)
    return result


def uncertain_days(by_day: dict[str, Any], shift: int) -> list[str]:
    """Дни без записи у краёв периода, если в ответе были дни за его пределами."""
    days = sorted(by_day)
    edges = set(days[:shift] + days[-shift:]) if shift else set()
    return [day for day in days if day in edges and by_day[day] is None]


def fetch_activities(
    api: GarminApi, start: date, end: date, outcome: "Outcome"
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


class Outcome:
    """Итог запуска: сбои и замечания.

    Сбой одного запроса не мешает остальным, но запуск закончится ошибкой.
    Замечание: ответ сохранён не полностью. Запуск успешен, иначе один непонятный день
    остановил бы normalizer и всё, что после него.
    """

    def __init__(self) -> None:
        self.failures: list[str] = []
        self.notes: list[str] = []
        self.in_a_row = 0

    @contextmanager
    def collect(self) -> Iterator[None]:
        try:
            yield
        except ApiError as error:
            if error.stops_run:
                raise
            log.error("%s", error)
            self.failures.append(str(error))
            self.in_a_row += 1
            if self.in_a_row == MAX_ERRORS_IN_A_ROW:  # похоже, Garmin не работает совсем
                self.finish()
        else:
            self.in_a_row = 0

    def note(self, message: str) -> None:
        log.warning("%s", message)
        self.notes.append(message)

    def finish(self) -> str | None:
        """Ошибка, если были сбои, иначе текст замечаний."""
        messages = self.failures + self.notes
        rest = len(messages) - 3
        text = "; ".join(messages[:3]) + (f"; и ещё {rest}" if rest > 0 else "")
        if self.failures:
            raise ApiError(text)
        return text or None


def sync_days(
    conn: sqlite3.Connection, api: GarminApi, start: date, end: date
) -> str | None:
    """Запросить все дни заново: Garmin досылает данные позже. Возвращает замечания."""
    outcome = Outcome()
    for name, endpoint, fetch in RANGED:
        with outcome.collect():
            save_days(conn, endpoint, name, fetch(api, start, end, outcome))
    for day in days_between(start, end):
        with outcome.collect():
            summary = fetch_summary(api, date.fromisoformat(day))
            save_days(conn, endpoints.DAILY_SUMMARY, "сводка", summary)
    return outcome.finish()


def backfill(
    conn: sqlite3.Connection,
    api: GarminApi,
    start: date,
    end: date,
    sleep: Callable[[float], None] = real_sleep,
) -> str | None:
    """Загрузить историю от новых дней к старым. Возвращает замечания.

    Место остановки отдельно не хранится: каждый ответ сразу попадает в raw_payloads,
    а при следующем запуске запрашиваются только дни, которых там нет.
    """
    outcome = Outcome()
    while end >= start:
        first = max(start, end - timedelta(days=WINDOW_DAYS - 1))
        for name, endpoint, fetch in RANGED:
            missing = missing_days(conn, endpoint, first, end)
            if missing:
                with outcome.collect():
                    by_day = fetch(api, missing[0], missing[-1], outcome)
                    save_days(conn, endpoint, name, by_day)
                sleep(BACKFILL_PAUSE)
        for day in reversed(missing_days(conn, endpoints.DAILY_SUMMARY, first, end)):
            with outcome.collect():
                save_days(conn, endpoints.DAILY_SUMMARY, "сводка", fetch_summary(api, day))
            sleep(BACKFILL_PAUSE)
        log.info("история: %s..%s пройдены", first, end)
        end = first - timedelta(days=1)
    return outcome.finish()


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
    name: str, items: Any, start: date, end: date
) -> tuple[dict[str, Any], int, list[str]]:
    """Список элементов с calendarDate -> день: элемент. None = за день данных нет.

    Ещё возвращает, на сколько дней ответ вышел за границы запроса и что в нём непонятно.

    Заготовка без даты и данных ничего не значит. Запись с данными, но без даты не мешает
    сохранить остальные, но дни, к которым она могла относиться, не попадут
    в результат: иначе они сохранились бы как дни без данных.
    """
    if items is None:  # пустое тело ответа
        items = []
    if not isinstance(items, list):
        raise ApiError(f"{name}: {type(items).__name__} вместо списка")
    by_day: dict[str, Any] = dict.fromkeys(days_between(start, end))
    repeated = set()
    lost_data = False
    reasons = []
    shift = 0
    for item in items:
        if not isinstance(item, dict):
            raise ApiError(f"{name}: в списке {type(item).__name__} вместо объекта")
        day = item.get("calendarDate")
        if not is_day(day):
            if not has_data(item):
                continue  # так Garmin отвечает за день, ночь которого не записана
            # Только имена полей: значения это данные о здоровье
            filled = ", ".join(sorted(key for key, value in item.items() if value is not None))
            lost_data = True
            reasons.append(
                "запись с данными, но без даты "
                f"(calendarDate: {type(day).__name__}), заполнены поля: {filled}"
            )
        elif day not in by_day:
            log.warning("%s: пропущена запись за %s, этот день не запрашивали", name, day)
            outside = date.fromisoformat(day)
            shift = max(shift, (start - outside).days, (outside - end).days)
        elif by_day[day] is not None:
            repeated.add(day)
        else:
            by_day[day] = item
    for day in sorted(repeated):
        reasons.append(f"две записи за {day}")
        del by_day[day]
    if lost_data:
        by_day = {day: item for day, item in by_day.items() if item is not None}
    return by_day, shift, reasons


def has_data(item: dict[str, Any]) -> bool:
    """Заполнено хоть одно поле, кроме служебных: тогда это ночь, а не заготовка."""
    return any(
        value not in (None, False, 0, "", "NONE", [], {}) and key not in SERVICE_FIELDS
        for key, value in item.items()
    )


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
