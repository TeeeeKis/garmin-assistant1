"""Синтетические данные Garmin на 60 дней. Настоящих метрик здесь нет.

Один seed даёт одни и те же данные. Особые дни стоят на фиксированных датах
(SCENARIOS) при любом seed, поэтому тесты могут на них ссылаться.

В тестах:
    data = generate(seed=42)
    load_raw(conn, data)       # raw_payloads, вход для normalizer
    load_metrics(conn, data)   # daily_metrics и activities, вход для analytics и bot
    api_response(data, endpoints.SLEEP, start, end)  # тело ответа API для подмены в collector

Из консоли:
    python -m common.synthetic --seed 42 --out data/synthetic --db data/synthetic/garmin.db
"""

import argparse
import json
import random
import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from common import endpoints
from common.console import use_utf8_output
from common.db import connect, transaction
from common.migrate import migrate
from common.timeutil import LOCAL_TZ, to_utc_iso

START = date(2026, 2, 15)
DAYS = 60
END = START + timedelta(days=DAYS - 1)  # 2026-04-15

MISSING_NIGHTS = (date(2026, 2, 24), date(2026, 3, 10), date(2026, 3, 11))
NO_HRV_DAYS = (date(2026, 2, 20), date(2026, 3, 20))
HRV_NULL_VALUE = date(2026, 3, 4)
NO_SLEEP_SCORE = date(2026, 2, 27)
STRESS_PLACEHOLDER = date(2026, 3, 7)
MILLIS_TIMESTAMPS = date(2026, 3, 13)
BAD_NIGHT = date(2026, 3, 17)
RESTING_HR_SPIKE = (date(2026, 3, 23), date(2026, 3, 24))
DST_NIGHT = date(2026, 3, 29)
WATCH_OFF = date(2026, 4, 3)
ZERO_STEPS = date(2026, 4, 8)
ACTIVITY_WITHOUT_HR = date(2026, 4, 11)

SCENARIOS: dict[str, tuple[date, ...]] = {
    "missing_night": MISSING_NIGHTS,  # нет сна и HRV, день при этом есть
    "no_hrv": NO_HRV_DAYS,  # записи HRV нет в ответе
    "hrv_null_value": (HRV_NULL_VALUE,),  # запись есть, lastNightAvg = null
    "no_sleep_score": (NO_SLEEP_SCORE,),  # сон есть, оценки нет
    "stress_placeholder": (STRESS_PLACEHOLDER,),  # averageStressLevel = -1, ждём NULL
    "millis_timestamps": (MILLIS_TIMESTAMPS,),  # время сна числом в мс, а не строкой
    "bad_night": (BAD_NIGHT,),
    "resting_hr_spike": RESTING_HR_SPIKE,
    "dst_night": (DST_NIGHT,),  # в 02:00 часы переводят на 03:00
    "watch_off": (WATCH_OFF,),  # часы сняты на сутки, все метрики NULL
    "zero_steps": (ZERO_STEPS,),  # настоящий ноль, не NULL
    "activity_without_hr": (ACTIVITY_WITHOUT_HR,),
}

PROFILE_ID = 1  # заведомо ненастоящий профиль
SYNTHETIC_APP_ID = 0x53594E54  # "SYNT" в PRAGMA application_id: метка учебной базы


@dataclass(frozen=True)
class Dataset:
    seed: int
    # (endpoint, день) -> часть ответа API за этот день; None = данных нет
    raw: dict[tuple[str, date], Any]
    # Ожидаемые строки таблиц
    metrics: list[dict[str, Any]]
    activities: list[dict[str, Any]]


def generate(seed: int = 42) -> Dataset:
    rng = random.Random(seed)
    raw: dict[tuple[str, date], Any] = {}
    metrics: list[dict[str, Any]] = []
    activities: list[dict[str, Any]] = []

    for offset in range(DAYS):
        day = START + timedelta(days=offset)
        plan = _plan_day(rng, day)
        previous = metrics[-6:]

        raw[endpoints.SLEEP, day] = _sleep(rng, day, plan)
        raw[endpoints.HRV, day] = _hrv(day, plan, previous)
        day_activities = _activities(rng, day)
        raw[endpoints.ACTIVITIES, day] = day_activities
        raw[endpoints.DAILY_SUMMARY, day] = _summary(day, plan, previous, bool(day_activities))

        metrics.append(plan)
        activities += [
            {
                "id": item["activityId"],
                "start_local": item["startTimeLocal"],
                "type": item["activityType"]["typeKey"],
                "duration_s": item["duration"],
                "avg_hr": item["averageHR"],
                "max_hr": item["maxHR"],
            }
            for item in day_activities
        ]
    return Dataset(seed, raw, metrics, activities)


def _around(rng: random.Random, center: float, spread: float, low: int, high: int) -> int:
    return min(high, max(low, round(rng.gauss(center, spread))))


def _plan_day(rng: random.Random, day: date) -> dict[str, Any]:
    """Ожидаемая строка daily_metrics. Сырой JSON строится по ней."""
    plan: dict[str, Any] = {
        "date": day.isoformat(),
        "sleep_seconds": _around(rng, 440, 28, 375, 525) * 60,
        "sleep_score": _around(rng, 79, 5, 65, 92),
        "hrv_night_avg": _around(rng, 62, 4, 52, 72),
        "resting_hr": _around(rng, 52, 1.3, 49, 55),
        "stress_avg": _around(rng, 29, 5, 17, 42),
        "body_battery_max": _around(rng, 86, 6, 70, 100),
        "body_battery_min": _around(rng, 24, 6, 8, 38),
        "steps": _around(rng, 9200, 2400, 3000, 17000),
        "updated_at": f"{day.isoformat()}T20:00:00Z",
    }
    if day == BAD_NIGHT:
        plan.update(
            sleep_seconds=230 * 60, sleep_score=31, hrv_night_avg=38, resting_hr=57,
            stress_avg=48, body_battery_max=41, body_battery_min=5,
        )
    if day in RESTING_HR_SPIKE:
        plan.update(resting_hr=66 if day == RESTING_HR_SPIKE[0] else 64)
    if day in MISSING_NIGHTS:
        plan.update(sleep_seconds=None, sleep_score=None, hrv_night_avg=None)
    if day in NO_HRV_DAYS or day == HRV_NULL_VALUE:
        plan.update(hrv_night_avg=None)
    if day == NO_SLEEP_SCORE:
        plan.update(sleep_score=None)
    if day == STRESS_PLACEHOLDER:
        plan.update(stress_avg=None)
    if day == ZERO_STEPS:
        plan.update(steps=0)
    if day == WATCH_OFF:
        plan.update({key: None for key in plan if key not in ("date", "updated_at")})
    return plan


def _local_iso(moment: datetime) -> str:
    return moment.astimezone(LOCAL_TZ).isoformat(timespec="seconds")


def _local_as_epoch_ms(moment: datetime) -> int:
    """Местное время, записанное так, будто это UTC."""
    wall_clock = moment.astimezone(LOCAL_TZ).replace(tzinfo=UTC)
    return int(wall_clock.timestamp()) * 1000


def _sleep(rng: random.Random, day: date, plan: dict[str, Any]) -> dict[str, Any] | None:
    """DailySleepDTO. calendarDate = день пробуждения."""
    asleep = plan["sleep_seconds"]
    # Случайные числа берём до выхода, чтобы пропуск не сдвигал остальные дни.
    bedtime_shift = 0 if day == DST_NIGHT else rng.randrange(0, 130)
    awake = rng.randrange(5, 40) * 60
    if asleep is None:
        return None

    # Отбой с 22:40 до 00:50: часть ночей начинается до полуночи, часть после.
    bedtime = datetime.combine(day - timedelta(days=1), time(22, 40), LOCAL_TZ)
    start = bedtime.astimezone(UTC) + timedelta(minutes=bedtime_shift)
    end = start + timedelta(seconds=asleep + awake)  # в UTC, поэтому переход часов не мешает
    deep = asleep * 17 // 100 // 60 * 60
    rem = asleep * 21 // 100 // 60 * 60

    if day == MILLIS_TIMESTAMPS:
        stamps: list[Any] = [
            int(start.timestamp()) * 1000, int(end.timestamp()) * 1000,
            _local_as_epoch_ms(start), _local_as_epoch_ms(end),
        ]
    else:
        stamps = [to_utc_iso(start), to_utc_iso(end), _local_iso(start), _local_iso(end)]

    score = plan["sleep_score"]
    return {
        "id": int(start.timestamp()) * 1000,
        "userProfilePK": PROFILE_ID,
        "calendarDate": day.isoformat(),
        "sleepTimeSeconds": asleep,
        "napTimeSeconds": 0,
        "sleepWindowConfirmed": True,
        "sleepWindowConfirmationType": "enhanced_confirmed_final",
        "sleepStartTimestampGMT": stamps[0],
        "sleepEndTimestampGMT": stamps[1],
        "sleepStartTimestampLocal": stamps[2],
        "sleepEndTimestampLocal": stamps[3],
        "unmeasurableSleepSeconds": 0,
        "deepSleepSeconds": deep,
        "lightSleepSeconds": asleep - deep - rem,
        "remSleepSeconds": rem,
        "awakeSleepSeconds": awake,
        "awakeCount": awake // 600,
        # Ключ "overall" в Swagger не назван, см. handoff/0.md.
        "sleepScores": {} if score is None else {
            "overall": {"value": score, "qualifierKey": _score_label(score)}
        },
    }


def _score_label(score: int) -> str:
    if score >= 90:
        return "EXCELLENT"
    if score >= 80:
        return "GOOD"
    return "FAIR" if score >= 60 else "POOR"


def _mean(values: list[int | None]) -> int | None:
    known = [value for value in values if value is not None]
    return round(sum(known) / len(known)) if known else None


def _hrv(day: date, plan: dict[str, Any], previous: list[dict[str, Any]]) -> dict[str, Any] | None:
    """HrvSummaryDTO, элемент hrvSummaries."""
    value = plan["hrv_night_avg"]
    if value is None and day != HRV_NULL_VALUE:
        return None
    created = datetime.combine(day, time(8, 0), LOCAL_TZ)
    return {
        "calendarDate": day.isoformat(),
        "weeklyAvg": _mean([row["hrv_night_avg"] for row in previous] + [value]),
        "lastNightAvg": value,
        "lastNight5MinHigh": None if value is None else value + 21,
        "baseline": {"lowUpper": 50, "balancedLow": 54, "balancedUpper": 70, "markerValue": 0.5},
        "status": "NONE" if value is None else "LOW" if value < 50 else "BALANCED",
        # Swagger: ISO 8601 без смещения и без 'Z'
        "createTimeStamp": created.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S"),
    }


def _summary(
    day: date, plan: dict[str, Any], previous: list[dict[str, Any]], has_activity: bool
) -> dict[str, Any]:
    """UserDailySummaryDto. Сутки перехода на летнее время длятся 23 часа."""
    start = datetime.combine(day, time(), LOCAL_TZ).astimezone(UTC)
    end = datetime.combine(day + timedelta(days=1), time(), LOCAL_TZ).astimezone(UTC)
    worn = day != WATCH_OFF
    resting, steps, stress = plan["resting_hr"], plan["steps"], plan["stress_avg"]
    return {
        "userProfileId": PROFILE_ID,
        "calendarDate": day.isoformat(),
        "source": "GARMIN",
        "includesWellnessData": worn,
        "includesActivityData": has_activity,
        "wellnessStartTimeGmt": to_utc_iso(start) if worn else None,
        "wellnessEndTimeGmt": to_utc_iso(end) if worn else None,
        "wellnessStartTimeLocal": _local_iso(start) if worn else None,
        "wellnessEndTimeLocal": _local_iso(end) if worn else None,
        "durationInMilliseconds": int((end - start).total_seconds()) * 1000 if worn else None,
        "totalSteps": steps,
        "dailyStepGoal": 9000,
        "totalDistanceMeters": None if steps is None else steps * 3 // 4,
        "minHeartRate": None if resting is None else resting - 4,
        "maxHeartRate": None if resting is None else resting + 88,
        "restingHeartRate": resting,
        "lastSevenDaysAvgRestingHeartRate": _mean(
            [row["resting_hr"] for row in previous] + [resting]
        ),
        "averageStressLevel": -1 if day == STRESS_PLACEHOLDER else stress,
        "maxStressLevel": None if stress is None else stress + 50,
        "bodyBatteryHighestValue": plan["body_battery_max"],
        "bodyBatteryLowestValue": plan["body_battery_min"],
        "bodyBatteryAtWakeTime": plan["body_battery_max"],
    }


def _activities(rng: random.Random, day: date) -> list[dict[str, Any]]:
    """Список SummarizedActivityDTO за день; без тренировок список пустой."""
    minute = rng.randrange(0, 60)
    minutes = rng.randrange(55, 120)
    average = rng.randrange(112, 138)
    if day == WATCH_OFF:
        return []
    if day.weekday() in (1, 3):  # вторник и четверг
        kind, name, hour = "bouldering", "Bouldering", 18
    elif day.weekday() == 5:  # суббота
        kind, name, hour = "running", "Running", 10
        minutes //= 2
        average += 20
    elif day == DST_NIGHT:  # воскресенье перехода: тренировка уже по летнему времени
        kind, name, hour = "running", "Running", 9
    else:
        return []

    start = datetime.combine(day, time(hour, minute), LOCAL_TZ).astimezone(UTC)
    duration = minutes * 60 + 0.5
    end = start + timedelta(minutes=minutes)
    no_hr = day == ACTIVITY_WITHOUT_HR
    return [
        {
            "activityId": 9_000_000_000 + (day - START).days,
            "activityName": name,
            "startTimeLocal": start.astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "startTimeGMT": start.strftime("%Y-%m-%d %H:%M:%S"),
            "endTimeGMT": end.strftime("%Y-%m-%d %H:%M:%S"),
            "beginTimestamp": int(start.timestamp()) * 1000,
            "activityType": {"typeKey": kind},
            "duration": duration,
            "elapsedDuration": duration,
            "averageHR": None if no_hr else float(average),
            "maxHR": None if no_hr else float(average + 35),
            "calories": float(minutes * 8),
            "isManualActivity": no_hr,
        }
    ]


def api_response(data: Dataset, endpoint: str, start: date, end: date) -> Any:
    """Тело ответа 200 за период, как в Swagger. None = ответ 204 (только HRV).

    DAILY_SUMMARY отвечает за один день, поэтому там start == end.
    """
    days = [START + timedelta(days=n) for n in range(DAYS)]
    items = [data.raw[endpoint, day] for day in days if start <= day <= end]
    if endpoint == endpoints.DAILY_SUMMARY:
        if start != end or not items:
            raise ValueError("сводка запрашивается за один день внутри START..END")
        return items[0]
    if endpoint == endpoints.ACTIVITIES:
        flat = [activity for day_items in items for activity in day_items]
        return flat[::-1]  # по умолчанию API отдаёт новые первыми
    present = [item for item in items if item is not None]
    if endpoint == endpoints.HRV:
        return {"userProfilePk": PROFILE_ID, "hrvSummaries": present} if present else None
    return present


def raw_rows(data: Dataset) -> list[dict[str, str]]:
    """Строки raw_payloads. 'null' = запрос был, данных за день нет."""
    return [
        {
            "endpoint": endpoint,
            "date_key": day.isoformat(),
            "payload_json": json.dumps(payload, ensure_ascii=False),
            "fetched_at": f"{day.isoformat()}T20:00:00Z",
        }
        for (endpoint, day), payload in data.raw.items()
    ]


def _replace(conn: sqlite3.Connection, table: str, rows: list[dict[str, Any]]) -> None:
    columns = list(rows[0])
    conn.executemany(
        f"INSERT OR REPLACE INTO {table} ({', '.join(columns)}) "
        f"VALUES ({', '.join(':' + column for column in columns)})",
        rows,
    )


def load_raw(conn: sqlite3.Connection, data: Dataset) -> None:
    with transaction(conn):
        _replace(conn, "raw_payloads", raw_rows(data))


def load_metrics(conn: sqlite3.Connection, data: Dataset) -> None:
    with transaction(conn):
        _replace(conn, "daily_metrics", data.metrics)
        _replace(conn, "activities", data.activities)


def _mark_synthetic(conn: sqlite3.Connection) -> None:
    """Не пускать синтетику в базу, которую создал не генератор."""
    app_id = conn.execute("PRAGMA application_id").fetchone()[0]
    is_empty = conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] == 0
    if app_id != SYNTHETIC_APP_ID and not is_empty:
        raise SystemExit("Отказ: это не синтетическая база. Укажите новый файл в --db.")
    conn.execute(f"PRAGMA application_id = {SYNTHETIC_APP_ID}")


def write_files(data: Dataset, out: Path) -> None:
    all_days = [START + timedelta(days=n) for n in range(DAYS)]
    files = {
        "api/sleep.json": api_response(data, endpoints.SLEEP, START, END),
        "api/hrv.json": api_response(data, endpoints.HRV, START, END),
        "api/activities.json": api_response(data, endpoints.ACTIVITIES, START, END),
        # Здесь API отвечает по одному дню, поэтому файл: день -> ответ
        "api/daily_summary_by_date.json": {
            day.isoformat(): data.raw[endpoints.DAILY_SUMMARY, day] for day in all_days
        },
        "raw_payloads.json": raw_rows(data),
        "daily_metrics.json": data.metrics,
        "activities.json": data.activities,
        "scenarios.json": {
            name: [day.isoformat() for day in days] for name, days in SCENARIOS.items()
        },
    }
    for name, content in files.items():
        path = out / name
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(content, ensure_ascii=False, indent=2) + "\n"
        path.write_text(text, encoding="utf-8", newline="\n")


def main() -> None:
    use_utf8_output()
    parser = argparse.ArgumentParser(description="Синтетические данные Garmin на 60 дней")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out", type=Path, help="папка для JSON")
    parser.add_argument("--db", type=Path, help="файл синтетической базы")
    args = parser.parse_args()
    if not args.out and not args.db:
        parser.error("нужен --out или --db")

    data = generate(args.seed)
    if args.db:
        conn = connect(args.db)
        try:
            _mark_synthetic(conn)
            migrate(conn)
            load_raw(conn, data)
            load_metrics(conn, data)
        finally:
            conn.close()
        print(f"База: {args.db}")
    if args.out:
        write_files(data, args.out)
        print(f"JSON: {args.out}")
    print(f"seed {args.seed}: {START}..{END}, дней {DAYS}, тренировок {len(data.activities)}")


if __name__ == "__main__":
    main()
