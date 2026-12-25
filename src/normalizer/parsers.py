"""Парсеры ответов Garmin: по одному на эндпоинт. Базу не трогают, в сеть не ходят.

Каждый парсер получает разобранный JSON за один день и ключ этого дня, а возвращает
значения колонок. Замечания (пропавшее поле, неожиданный тип) складываются в `warn`.
Значения метрик в замечания не попадают: они уходят в sync_log.

Соответствие полей и колонок: DECISIONS.md, решение 4.
"""

import math
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

from common.timeutil import LOCAL_TZ

Warn = Callable[[str], None]
Json = dict[str, Any]

EPOCH = datetime(1970, 1, 1)
MAX_INT = 2**63 - 1  # предел INTEGER в SQLite

SLEEP_COLUMNS = ("sleep_seconds", "sleep_score")
HRV_COLUMNS = ("hrv_night_avg",)
SUMMARY_COLUMNS = ("resting_hr", "stress_avg", "body_battery_max", "body_battery_min", "steps")


class PayloadError(ValueError):
    """Ответ за день нельзя разобрать целиком."""


# --- Время ---------------------------------------------------------------


def _parse_time(value: Any) -> datetime | None:
    """ISO-строка или миллисекунды (числом либо строкой из цифр). None = не время.

    1970 год и раньше: заглушка (0, -1, 0001-01-01), а не время.
    """
    if isinstance(value, str) and value.isascii() and value.isdigit():
        value = int(value)
    try:
        if isinstance(value, str):
            parsed = datetime.fromisoformat(value)
        elif isinstance(value, int | float) and not isinstance(value, bool):
            parsed = EPOCH + timedelta(milliseconds=value)
        else:
            return None
    except (ValueError, OverflowError):
        return None
    return parsed if parsed.year > EPOCH.year else None


def wall_clock(local: Any, gmt: Any) -> datetime | None:
    """Время на часах пользователя, без пояса.

    Поле ...Local уже содержит местное время, поэтому его смещение отбрасываем.
    Если его нет, переводим ...GMT в Europe/Berlin.
    """
    parsed = _parse_time(local)
    if parsed is not None:
        return parsed.replace(tzinfo=None)
    parsed = _parse_time(gmt)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    try:
        return parsed.astimezone(LOCAL_TZ).replace(tzinfo=None)
    except OverflowError:
        return None


# --- Значения ------------------------------------------------------------


def _object(payload: Any) -> Json:
    if not isinstance(payload, dict):
        raise PayloadError(f"ожидался объект, пришло {type(payload).__name__}")
    return payload


def _require(source: Json, field: str, warn: Warn, prefix: str = "") -> Any:
    """Поле есть всегда, даже если в нём null. Нет ключа: пишем замечание."""
    if field not in source:
        warn(f"нет поля {prefix}{field}")
    return source.get(field)


def _number(value: Any, field: str, warn: Warn, low: float, high: float) -> int | float | None:
    """Число из [low, high]. Меньше low: заглушка Garmin, молча NULL."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        warn(f"поле {field}: ожидалось число, пришло {type(value).__name__}")
        return None
    if value < low:
        return None
    if value > high:
        warn(f"поле {field}: значение больше допустимого")
        return None
    return value


def _integer(value: Any, field: str, warn: Warn, low: int, high: int = MAX_INT) -> int | None:
    if isinstance(value, float) and math.isfinite(value):
        value = round(value)
    return _number(value, field, warn, low, high)


def _positive(value: Any, field: str, warn: Warn) -> float | None:
    """Дробное больше нуля. Ноль здесь тоже заглушка."""
    number = _number(value, field, warn, 0, MAX_INT)
    return float(number) if number else None


def _calendar_date(source: Json, day: str, warn: Warn) -> str:
    """День записи. Если calendarDate нет или он не читается, верим ключу строки."""
    value = _require(source, "calendarDate", warn)
    if value is None:
        return day
    parsed = _parse_time(value)
    if parsed is None:
        warn("поле calendarDate: не дата")
        return day
    found = parsed.date().isoformat()
    if found != day:
        warn("calendarDate не совпал с date_key")
    return found


# --- Парсеры дневных метрик: (день, значения) ----------------------------


def parse_sleep(payload: Any, day: str, warn: Warn) -> tuple[str, Json]:
    """DailySleepDTO. Ночь относится к дню пробуждения."""
    source = _object(payload)
    target = _calendar_date(source, day, warn)

    _require(source, "sleepEndTimestampLocal", warn)
    woke = wall_clock(source.get("sleepEndTimestampLocal"), source.get("sleepEndTimestampGMT"))
    if woke is not None:
        if woke.date() != date.fromisoformat(target):
            warn("день пробуждения не совпал с calendarDate")
        target = woke.date().isoformat()
    elif source.get("sleepEndTimestampLocal") is not None:
        warn("поле sleepEndTimestampLocal: не время")

    seconds = _integer(
        _require(source, "sleepTimeSeconds", warn), "sleepTimeSeconds", warn, low=1
    )
    score = _sleep_score(_require(source, "sleepScores", warn), warn)
    if seconds is None and score == 0:
        score = None  # ноль без сна: заглушка, а не оценка
    return target, {"sleep_seconds": seconds, "sleep_score": score}


def _sleep_score(scores: Any, warn: Warn) -> int | None:
    if not scores:  # null или {}: сон без оценки
        return None
    if not isinstance(scores, dict):
        warn(f"поле sleepScores: ожидался объект, пришло {type(scores).__name__}")
        return None
    # Ключ overall в Swagger не назван. Если он другой, список ключей покажет какой.
    if "overall" not in scores:
        warn(f"нет поля sleepScores.overall, есть ключи {ascii(sorted(scores)[:10])}")
        return None
    overall = scores["overall"]
    if overall is None:
        return None
    if not isinstance(overall, dict):
        warn(f"поле sleepScores.overall: ожидался объект, пришло {type(overall).__name__}")
        return None
    value = _require(overall, "value", warn, "sleepScores.overall.")
    return _integer(value, "sleepScores.overall.value", warn, 0, 100)


def parse_hrv(payload: Any, day: str, warn: Warn) -> tuple[str, Json]:
    """HrvSummaryDTO."""
    source = _object(payload)
    target = _calendar_date(source, day, warn)
    value = _integer(_require(source, "lastNightAvg", warn), "lastNightAvg", warn, low=1)
    return target, {"hrv_night_avg": value}


def parse_daily_summary(payload: Any, day: str, warn: Warn) -> tuple[str, Json]:
    """UserDailySummaryDto."""
    source = _object(payload)
    target = _calendar_date(source, day, warn)
    # includesWellnessData = false: часы за этот день ничего не загрузили,
    # поэтому ноль означает «нет данных». Иначе ноль настоящий.
    zero = 1 if source.get("includesWellnessData") is False else 0

    def field(name: str, low: int, high: int = MAX_INT) -> int | None:
        return _integer(_require(source, name, warn), name, warn, low, high)

    return target, {
        "resting_hr": field("restingHeartRate", 1),
        "stress_avg": field("averageStressLevel", zero, 100),
        "body_battery_max": field("bodyBatteryHighestValue", zero, 100),
        "body_battery_min": field("bodyBatteryLowestValue", zero, 100),
        "steps": field("totalSteps", zero),
    }


# --- Парсер тренировок ---------------------------------------------------


def parse_activities(payload: Any, warn: Warn) -> list[Json]:
    """Массив SummarizedActivityDTO за день. Негодная тренировка не мешает остальным."""
    if not isinstance(payload, list):
        raise PayloadError(f"ожидался массив, пришло {type(payload).__name__}")
    rows = []
    for item in payload:
        if not isinstance(item, dict):
            warn(f"тренировка пропущена: ожидался объект, пришло {type(item).__name__}")
            continue
        row = _activity(item, warn)
        if row is not None:
            rows.append(row)
    return rows


def _activity(source: Json, warn: Warn) -> Json | None:
    key = _require(source, "activityId", warn)
    if isinstance(key, bool) or not isinstance(key, int) or not 0 < key <= MAX_INT:
        warn("тренировка пропущена: нет годного activityId")
        return None
    _require(source, "startTimeLocal", warn)
    start = wall_clock(source.get("startTimeLocal"), source.get("startTimeGMT"))
    if start is None:
        warn("тренировка пропущена: нет времени начала")
        return None

    kind = _require(source, "activityType", warn)
    if isinstance(kind, dict):
        kind = _require(kind, "typeKey", warn, "activityType.")
    # isprintable отсекает и одиночные суррогаты, которые SQLite не примет.
    if kind is not None and not (isinstance(kind, str) and kind and kind.isprintable()):
        warn("поле activityType.typeKey: не строка")
        kind = None

    duration = _number(_require(source, "duration", warn), "duration", warn, 0, MAX_INT)
    return {
        "id": key,
        "start_local": start.isoformat(sep=" ", timespec="seconds"),
        "type": kind,
        "duration_s": None if duration is None else float(duration),
        "avg_hr": _positive(_require(source, "averageHR", warn), "averageHR", warn),
        "max_hr": _positive(_require(source, "maxHR", warn), "maxHR", warn),
    }
