"""raw_payloads -> daily_metrics и activities.

Строка дня зависит только от сырых данных, поэтому повторный запуск ничего не меняет.
Обычный запуск перечитывает все сырые данные: это тысячи строк, а не миллионы.
"""

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from common import endpoints
from common.db import transaction
from common.timeutil import utc_now_iso
from normalizer import parsers
from normalizer.parsers import Json, PayloadError, Warn

SERVICE = "normalizer"

DailyParser = Callable[[Any, str, Warn], tuple[str, Json]]
DAILY: dict[str, tuple[DailyParser, tuple[str, ...]]] = {
    endpoints.SLEEP: (parsers.parse_sleep, parsers.SLEEP_COLUMNS),
    endpoints.HRV: (parsers.parse_hrv, parsers.HRV_COLUMNS),
    endpoints.DAILY_SUMMARY: (parsers.parse_daily_summary, parsers.SUMMARY_COLUMNS),
}
LABELS = {
    endpoints.SLEEP: "сон",
    endpoints.HRV: "HRV",
    endpoints.DAILY_SUMMARY: "сводка дня",
    endpoints.ACTIVITIES: "тренировки",
}
METRICS = tuple(column for _, columns in DAILY.values() for column in columns)
ACTIVITY_COLUMNS = ("start_local", "type", "duration_s", "avg_hr", "max_hr")


@dataclass
class Result:
    days: int = 0
    activities: int = 0
    # замечание -> дни, в которых оно встретилось
    warnings: dict[str, list[str]] = field(default_factory=dict)

    def warn(self, message: str, day: str) -> None:
        days = self.warnings.setdefault(message, [])
        if day not in days:
            days.append(day)

    def text(self) -> str | None:
        """Замечания для sync_log: по строке на каждое, дни сокращены."""
        lines = []
        for message, days in sorted(self.warnings.items()):
            days = sorted(days)
            shown = ", ".join(days[:5])
            more = f" и ещё {len(days) - 5}, последний {days[-1]}" if len(days) > 5 else ""
            lines.append(f"{message} [{shown}{more}]")
        return "\n".join(lines) or None


@dataclass
class _Parsed:
    days: dict[str, Json] = field(default_factory=dict)
    activities: dict[int, Json] = field(default_factory=dict)
    broken: list[tuple[str, str]] = field(default_factory=list)


def _reject_constant(name: str) -> None:
    raise ValueError(f"{name} не входит в JSON")


def _parse_all(conn: sqlite3.Connection, result: Result) -> _Parsed:
    parsed = _Parsed()
    # (день, эндпоинт), для которых значение уже взято из строки с тем же date_key
    exact: set[tuple[str, str]] = set()
    # Свежие ответы идут последними и поэтому побеждают.
    rows = conn.execute(
        "SELECT endpoint, date_key, payload_json FROM raw_payloads ORDER BY fetched_at, date_key"
    )
    for endpoint, day, text in rows:
        label = LABELS.get(endpoint)
        if label is None:
            result.warn(f"неизвестный эндпоинт {endpoint}", day)
            continue

        def warn(message: str, label: str = label, day: str = day) -> None:
            result.warn(f"{label}: {message}", day)

        if endpoint in DAILY:
            parsed.days.setdefault(day, dict.fromkeys(METRICS))
        try:
            payload = json.loads(text, parse_constant=_reject_constant)
            if endpoint == endpoints.ACTIVITIES:
                found = parsers.parse_activities(payload, warn) if payload is not None else []
                parsed.activities.update({row["id"]: row for row in found})
                continue
            if payload is None:  # запрос был, данных за день нет
                continue
            target, values = DAILY[endpoint][0](payload, day, warn)
        except PayloadError as error:
            warn(str(error))
            parsed.broken.append((endpoint, day))
            continue
        except (ValueError, RecursionError):
            warn("битый JSON")
            parsed.broken.append((endpoint, day))
            continue

        # Чужая строка не должна затереть день, у которого есть своя.
        if target != day and (target, endpoint) in exact:
            warn(f"запись за {target} уже есть, эта пропущена")
            continue
        if target == day:
            exact.add((target, endpoint))
        parsed.days.setdefault(target, dict.fromkeys(METRICS)).update(values)
    return parsed


def _keep_known(conn: sqlite3.Connection, parsed: _Parsed) -> None:
    """Битый новый ответ не стирает то, что уже было разобрано.

    День пробуждения бывает соседним с date_key, поэтому смотрим и соседние дни:
    откуда взято старое значение, в базе не записано.
    """
    for endpoint, key in parsed.broken:
        if endpoint not in DAILY:
            continue
        rows = conn.execute(
            "SELECT * FROM daily_metrics"
            " WHERE date BETWEEN date(:key, '-1 day') AND date(:key, '+1 day')",
            {"key": key},
        ).fetchall()
        for old in rows:
            for column in DAILY[endpoint][1]:
                if old[column] is None:
                    continue
                values = parsed.days.setdefault(old["date"], dict.fromkeys(METRICS))
                if values[column] is None:
                    values[column] = old[column]


def _upsert(table: str, key: str, columns: tuple[str, ...], stamp: str = "") -> str:
    """Вставка или обновление. Неизменившаяся строка не переписывается."""
    names = (key, *columns, *([stamp] if stamp else []))
    updates = ", ".join(f"{name} = excluded.{name}" for name in names[1:])
    changed = " OR ".join(f"{table}.{name} IS NOT excluded.{name}" for name in columns)
    return (
        f"INSERT INTO {table} ({', '.join(names)}) "
        f"VALUES ({', '.join(':' + name for name in names)}) "
        f"ON CONFLICT ({key}) DO UPDATE SET {updates} WHERE {changed}"
    )


def _write(conn: sqlite3.Connection, parsed: _Parsed) -> None:
    now = utc_now_iso()
    conn.executemany(
        _upsert("daily_metrics", "date", METRICS, "updated_at"),
        [{"date": day, **values, "updated_at": now} for day, values in parsed.days.items()],
    )
    # Строка, которой в сырых данных больше нет: ночь перешла на другой день,
    # тренировку удалили. Без этого run расходился бы с rebuild.
    old_days = conn.execute("SELECT date FROM daily_metrics").fetchall()
    conn.executemany(
        "DELETE FROM daily_metrics WHERE date = ?",
        [(row["date"],) for row in old_days if row["date"] not in parsed.days],
    )
    # Тренировки дня с битым ответом оставляем: проверить их нечем.
    unknown = {day for endpoint, day in parsed.broken if endpoint == endpoints.ACTIVITIES}
    old_activities = conn.execute("SELECT id, start_local FROM activities").fetchall()
    conn.executemany(
        "DELETE FROM activities WHERE id = ?",
        [
            (row["id"],)
            for row in old_activities
            if row["id"] not in parsed.activities and row["start_local"][:10] not in unknown
        ],
    )
    conn.executemany(
        _upsert("activities", "id", ACTIVITY_COLUMNS), list(parsed.activities.values())
    )


def normalize(conn: sqlite3.Connection, rebuild: bool = False) -> Result:
    """Обработать все сырые данные. rebuild: сначала очистить обе таблицы.

    Всё идёт одной транзакцией: при сбое таблицы остаются прежними.
    """
    log_id = conn.execute(
        "INSERT INTO sync_log (service, started_at, status) VALUES (?, ?, 'running')",
        (SERVICE, utc_now_iso()),
    ).lastrowid
    result = Result()
    try:
        with transaction(conn):
            parsed = _parse_all(conn, result)
            if rebuild:
                conn.execute("DELETE FROM daily_metrics")
                conn.execute("DELETE FROM activities")
            else:
                _keep_known(conn, parsed)
            _write(conn, parsed)
    except BaseException as error:
        # Только тип: в тексте ошибки могут оказаться личные данные.
        _finish(conn, log_id, "error", f"сбой: {type(error).__name__}")
        raise
    result.days, result.activities = len(parsed.days), len(parsed.activities)
    _finish(conn, log_id, "ok", result.text())
    return result


def _finish(conn: sqlite3.Connection, log_id: int, status: str, error: str | None) -> None:
    conn.execute(
        "UPDATE sync_log SET finished_at = ?, status = ?, error = ? WHERE id = ?",
        (utc_now_iso(), status, error, log_id),
    )
