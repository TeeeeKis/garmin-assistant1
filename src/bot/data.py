"""Чтение из базы. Бот здесь ничего не пишет и не считает: только берёт готовое."""

import json
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from common.timeutil import LOCAL_TZ

SLEEP, HRV, RESTING_HR = "sleep_seconds", "hrv_night_avg", "resting_hr"
NIGHT_METRICS = (SLEEP, HRV)
# Имя, под которым collector пишет в sync_log.
SYNC_SERVICE = "collector"


class ReasonsError(ValueError):
    """reasons_json не в том виде, о котором договорились с analytics."""


@dataclass(frozen=True)
class Metric:
    value: float | None
    norm: float | None
    deviation: float | None  # в единицах метрики, со знаком
    flag: bool  # вышла за порог analytics


@dataclass(frozen=True)
class Readiness:
    verdict: str
    metrics: dict[str, Metric]

    @property
    def has_night(self) -> bool:
        """Вердикт посчитан уже с данными за ночь, а не до их прихода."""
        return any(self.metrics[name].value is not None for name in NIGHT_METRICS)


@dataclass(frozen=True)
class WeekDay:
    day: date
    verdict: str | None
    sleep_seconds: int | None
    hrv: int | None
    resting_hr: int | None


@dataclass(frozen=True)
class SyncStatus:
    last_ok: datetime | None
    last_failed: datetime | None  # только если после неё не было успешной


def parse_reasons(text: str) -> dict[str, Metric]:
    """Единственное место, которое знает формат reasons_json (его определяет analytics)."""
    try:
        metrics = json.loads(text)["metrics"]
        return {name: _metric(metrics[name]) for name in (SLEEP, HRV, RESTING_HR)}
    except (KeyError, TypeError, ValueError) as error:
        raise ReasonsError(f"неожиданный формат reasons_json: {error!r}") from error


def _metric(item: dict) -> Metric:
    if item["status"] not in ("ok", "flag", "no_value", "no_baseline"):
        raise ValueError(f"неизвестный status {item['status']!r}")
    return Metric(
        value=_number(item["value"]),
        norm=_number(item["baseline"]),
        deviation=_number(item["delta"]),
        flag=item["status"] == "flag",
    )


def _number(value):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"ожидалось число, а не {type(value).__name__}")
    return value


def load_readiness(conn: sqlite3.Connection, day: date) -> Readiness | None:
    row = conn.execute(
        "SELECT verdict, reasons_json FROM readiness WHERE date = ?", (day.isoformat(),)
    ).fetchone()
    return Readiness(row["verdict"], parse_reasons(row["reasons_json"])) if row else None


def load_week(conn: sqlite3.Connection, last: date) -> list[WeekDay]:
    """Семь дней по last включительно, новые сверху. Дни без строк в базе тоже есть."""
    days = [last - timedelta(days=n) for n in range(7)]
    span = (days[-1].isoformat(), last.isoformat())
    metrics = {
        row["date"]: row
        for row in conn.execute(
            "SELECT date, sleep_seconds, hrv_night_avg, resting_hr FROM daily_metrics"
            " WHERE date BETWEEN ? AND ?",
            span,
        )
    }
    verdicts = {
        row["date"]: row["verdict"]
        for row in conn.execute(
            "SELECT date, verdict FROM readiness WHERE date BETWEEN ? AND ?", span
        )
    }
    week = []
    for day in days:
        row = metrics.get(day.isoformat())
        values = (row[SLEEP], row[HRV], row[RESTING_HR]) if row else (None, None, None)
        week.append(WeekDay(day, verdicts.get(day.isoformat()), *values))
    return week


def load_sync_status(conn: sqlite3.Connection) -> SyncStatus:
    def last(status: str) -> str | None:
        return conn.execute(
            "SELECT max(finished_at) FROM sync_log WHERE service = ? AND status = ?",
            (SYNC_SERVICE, status),
        ).fetchone()[0]

    ok, failed = last("ok"), last("error")
    if ok and failed and failed <= ok:
        failed = None
    return SyncStatus(_local(ok), _local(failed))


def _local(utc: str | None) -> datetime | None:
    return datetime.fromisoformat(utc).astimezone(LOCAL_TZ) if utc else None
