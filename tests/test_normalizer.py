import json
import os
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest

from common import endpoints
from common.db import transaction
from common.synthetic import (
    ACTIVITY_WITHOUT_HR, DST_NIGHT, MILLIS_TIMESTAMPS, SCENARIOS, generate, load_metrics, load_raw,
)
from normalizer import parsers, service
from normalizer.__main__ import main
from normalizer.report import report
from normalizer.service import METRICS, normalize

DAY = "2026-03-15"


def metrics(conn):
    columns = ", ".join(("date", *METRICS))
    return [dict(row) for row in conn.execute(f"SELECT {columns} FROM daily_metrics ORDER BY date")]


def activities(conn):
    return [dict(row) for row in conn.execute("SELECT * FROM activities ORDER BY id")]


def expected(dataset):
    return [{key: row[key] for key in ("date", *METRICS)} for row in dataset.metrics]


def put(conn, endpoint, day, payload, fetched="2026-05-01T00:00:00Z"):
    text = payload if isinstance(payload, str) else json.dumps(payload)
    conn.execute(
        "INSERT OR REPLACE INTO raw_payloads VALUES (?, ?, ?, ?)", (endpoint, day, text, fetched)
    )


def last_log(conn):
    return conn.execute("SELECT * FROM sync_log ORDER BY id DESC LIMIT 1").fetchone()


def day_row(conn, day=DAY):
    return conn.execute("SELECT * FROM daily_metrics WHERE date = ?", (day,)).fetchone()


def sleep(**changes):
    return {
        "calendarDate": DAY,
        "sleepTimeSeconds": 27000,
        "sleepEndTimestampGMT": "2026-03-15T06:00:00Z",
        "sleepEndTimestampLocal": "2026-03-15T07:00:00",
        "sleepScores": {"overall": {"value": 80}},
        **changes,
    }


def summary(**changes):
    return {
        "calendarDate": DAY,
        "includesWellnessData": True,
        "restingHeartRate": 50,
        "averageStressLevel": 30,
        "bodyBatteryHighestValue": 90,
        "bodyBatteryLowestValue": 20,
        "totalSteps": 5000,
        **changes,
    }


def activity(**changes):
    return {
        "activityId": 1,
        "startTimeLocal": "2026-03-15 18:00:00",
        "startTimeGMT": "2026-03-15 17:00:00",
        "activityType": {"typeKey": "bouldering"},
        "duration": 3600.5,
        "averageHR": 120.0,
        "maxHR": 150.0,
        **changes,
    }


def without(source, key):
    return {name: value for name, value in source.items() if name != key}


# --- Синтетика чата 0 ----------------------------------------------------


@pytest.mark.parametrize("seed", [1, 42, 777])
def test_synthetic_matches_expected(db, seed):
    data = generate(seed)
    load_raw(db, data)
    normalize(db)
    assert metrics(db) == expected(data)
    assert activities(db) == data.activities
    log = last_log(db)
    assert (log["service"], log["status"], log["error"]) == ("normalizer", "ok", None)
    assert log["finished_at"]


def test_scenarios_are_not_lost(raw_db):
    normalize(raw_db)
    rows = {row["date"]: row for row in metrics(raw_db)}
    day = lambda name: rows[SCENARIOS[name][0].isoformat()]  # noqa: E731
    assert day("zero_steps")["steps"] == 0
    assert day("stress_placeholder")["stress_avg"] is None
    assert day("missing_night")["sleep_seconds"] is None
    assert day("missing_night")["resting_hr"] is not None
    assert all(day("watch_off")[name] is None for name in METRICS)
    assert day("dst_night")["sleep_seconds"] is not None
    without_hr = [a for a in activities(raw_db) if a["start_local"][:10] == str(ACTIVITY_WITHOUT_HR)]
    assert [(a["avg_hr"], a["max_hr"]) for a in without_hr] == [(None, None)]


# --- Повторный запуск ----------------------------------------------------


def test_rebuild_twice_is_identical(raw_db, dataset):
    normalize(raw_db, rebuild=True)
    first = metrics(raw_db), activities(raw_db)
    normalize(raw_db, rebuild=True)
    assert (metrics(raw_db), activities(raw_db)) == first
    assert first[0] == expected(dataset)


def test_rebuild_removes_rows_without_raw_data(raw_db, dataset):
    raw_db.execute(
        "INSERT INTO daily_metrics (date, steps, updated_at) "
        "VALUES ('2020-01-01', 5, '2020-01-01T00:00:00Z')"
    )
    raw_db.execute("INSERT INTO activities (id, start_local) VALUES (5, '2020-01-01 10:00:00')")
    normalize(raw_db, rebuild=True)
    assert metrics(raw_db) == expected(dataset)
    assert activities(raw_db) == dataset.activities


def test_rebuild_starts_from_scratch(raw_db, dataset, monkeypatch):
    """В отличие от run: строки новые, а битый день не держится за старые значения."""
    normalize(raw_db)
    for endpoint in endpoints.ALL:
        put(raw_db, endpoint, "2026-03-17", "{")
    monkeypatch.setattr(service, "utc_now_iso", lambda: "2030-01-01T00:00:00Z")
    normalize(raw_db, rebuild=True)
    stamps = {row["updated_at"] for row in raw_db.execute("SELECT updated_at FROM daily_metrics")}
    assert stamps == {"2030-01-01T00:00:00Z"}
    assert all(day_row(raw_db, "2026-03-17")[name] is None for name in METRICS)
    kept = [row for row in dataset.activities if row["start_local"][:10] != "2026-03-17"]
    assert activities(raw_db) == kept


def test_second_run_does_not_touch_rows(raw_db, dataset, monkeypatch):
    load_metrics(raw_db, dataset)
    before = [tuple(row) for row in raw_db.execute("SELECT * FROM daily_metrics ORDER BY date")]
    monkeypatch.setattr(service, "utc_now_iso", lambda: "2030-01-01T00:00:00Z")
    normalize(raw_db)
    after = [tuple(row) for row in raw_db.execute("SELECT * FROM daily_metrics ORDER BY date")]
    assert after == before


def test_changed_payload_updates_row(db):
    put(db, endpoints.DAILY_SUMMARY, DAY, summary())
    normalize(db)
    put(db, endpoints.DAILY_SUMMARY, DAY, summary(totalSteps=7000, averageStressLevel=None))
    normalize(db)
    assert (day_row(db)["steps"], day_row(db)["stress_avg"]) == (7000, None)


def test_activity_deleted_in_garmin_disappears(db):
    put(db, endpoints.ACTIVITIES, DAY, [activity(), activity(activityId=2)])
    normalize(db)
    put(db, endpoints.ACTIVITIES, DAY, [activity(activityId=2)])
    normalize(db)
    assert [row["id"] for row in activities(db)] == [2]


@pytest.mark.parametrize("neighbour", [False, True], ids=["alone", "with-summary"])
def test_run_equals_rebuild_after_corrected_answers(db, neighbour):
    """Ночь и тренировка сменили день: старое место должно опустеть."""
    if neighbour:
        put(db, endpoints.DAILY_SUMMARY, "2026-03-16", summary(calendarDate="2026-03-16"))
    put(db, endpoints.SLEEP, DAY, sleep(sleepEndTimestampLocal="2026-03-16T07:00:00"))
    put(db, endpoints.ACTIVITIES, DAY, [activity(startTimeLocal="2026-03-16 09:00:00")])
    normalize(db)
    assert day_row(db, "2026-03-16")["sleep_seconds"] == 27000

    put(db, endpoints.SLEEP, DAY, sleep())
    put(db, endpoints.ACTIVITIES, DAY, [activity(activityId=2)])
    normalize(db)
    after_run = metrics(db), activities(db)
    normalize(db, rebuild=True)
    assert after_run == (metrics(db), activities(db))
    assert [row["date"] for row in after_run[0] if row["sleep_seconds"]] == [DAY]
    assert [row["id"] for row in after_run[1]] == [2]


def test_failure_rolls_back_and_is_logged(raw_db, dataset, monkeypatch):
    normalize(raw_db)

    def fail(*args):
        raise RuntimeError("секрет")

    monkeypatch.setattr(service, "_write", fail)
    with pytest.raises(RuntimeError):
        normalize(raw_db, rebuild=True)
    assert metrics(raw_db) == expected(dataset)
    assert (last_log(raw_db)["status"], last_log(raw_db)["error"]) == ("error", "сбой: RuntimeError")


def test_only_own_tables_are_written(raw_db):
    before = [tuple(row) for row in raw_db.execute("SELECT * FROM raw_payloads")]
    normalize(raw_db, rebuild=True)
    assert [tuple(row) for row in raw_db.execute("SELECT * FROM raw_payloads")] == before
    for table in ("journal", "readiness"):
        assert raw_db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


# --- День пробуждения и формат времени -----------------------------------

# Летнее время в Берлине: 2026-03-29 в 02:00 -> 03:00. Зимнее: 2026-10-25 в 03:00 -> 02:00.
WAKE = [
    pytest.param("2026-03-15T07:00:00", None, "2026-03-15", id="local-iso"),
    pytest.param("2026-03-15T07:00:00.0", None, "2026-03-15", id="local-iso-fraction"),
    pytest.param("2026-03-15T00:20:00+01:00", None, "2026-03-15", id="local-offset-near-midnight"),
    pytest.param(1773534000000, None, "2026-03-15", id="local-ms"),  # 00:20 на часах
    pytest.param("1773534000000", None, "2026-03-15", id="local-ms-string"),
    pytest.param(None, "2026-03-14T23:20:00Z", "2026-03-15", id="gmt-iso-winter"),
    pytest.param(None, "2026-03-14T23:20:00", "2026-03-15", id="gmt-iso-no-offset"),
    pytest.param(None, 1773530400000, "2026-03-15", id="gmt-ms"),
    pytest.param(None, "2026-03-28T22:30:00Z", "2026-03-28", id="before-dst"),
    pytest.param(None, "2026-03-29T22:30:00Z", "2026-03-30", id="after-dst"),
    pytest.param(None, "2026-10-24T22:30:00Z", "2026-10-25", id="before-winter"),
    pytest.param(None, "2026-10-25T22:30:00Z", "2026-10-25", id="after-winter"),
]


@pytest.mark.parametrize(("local", "gmt", "wake_day"), WAKE)
def test_night_belongs_to_wake_day(local, gmt, wake_day):
    # calendarDate и ключ намеренно указывают на другой день
    payload = sleep(
        calendarDate="2026-01-01", sleepEndTimestampLocal=local, sleepEndTimestampGMT=gmt
    )
    day, values = parsers.parse_sleep(payload, "2026-01-01", lambda message: None)
    assert (day, values["sleep_seconds"]) == (wake_day, 27000)


STUB_TIMES = [0, -1, 0.0, "0", "-1", "1970-01-01T00:00:00Z", "0001-01-01T00:00:00"]


@pytest.mark.parametrize("stub", STUB_TIMES)
def test_stub_time_is_not_a_day(db, stub):
    """Заглушка в Local: день из GMT. Заглушка в обоих: из calendarDate."""
    ignore = lambda message: None  # noqa: E731
    from_gmt = sleep(calendarDate="2026-01-01", sleepEndTimestampLocal=stub)
    assert parsers.parse_sleep(from_gmt, "2026-01-01", ignore)[0] == DAY
    from_calendar = sleep(sleepEndTimestampLocal=stub, sleepEndTimestampGMT=stub)
    assert parsers.parse_sleep(from_calendar, "2026-01-01", ignore)[0] == DAY
    rows = parsers.parse_activities([activity(startTimeLocal=stub)], ignore)
    assert rows[0]["start_local"] == "2026-03-15 18:00:00"

    put(db, endpoints.SLEEP, DAY, sleep(sleepEndTimestampLocal=stub))
    normalize(db)
    assert [row["date"] for row in metrics(db)] == [DAY]
    assert day_row(db)["sleep_seconds"] == 27000


def test_night_without_timestamps_uses_calendar_date():
    payload = {"calendarDate": DAY, "sleepTimeSeconds": 100, "sleepScores": {}}
    assert parsers.parse_sleep(payload, "2026-01-01", lambda message: None)[0] == DAY


@pytest.mark.parametrize("day", [DST_NIGHT, MILLIS_TIMESTAMPS])
def test_special_nights_stay_on_their_day_by_timestamps_alone(dataset, day):
    payload = dataset.raw[endpoints.SLEEP, day]
    for drop in ("sleepEndTimestampLocal", "sleepEndTimestampGMT"):
        found, _ = parsers.parse_sleep(
            without(payload, drop), "2026-01-01", lambda message: None
        )
        assert found == day.isoformat()


def test_misplaced_night_does_not_replace_the_right_one(db):
    wrong = sleep(calendarDate="2026-03-14", sleepTimeSeconds=60)
    put(db, endpoints.SLEEP, DAY, sleep(), "2026-05-01T00:00:00Z")
    put(db, endpoints.SLEEP, "2026-03-14", wrong, "2026-05-02T00:00:00Z")
    normalize(db)
    assert day_row(db)["sleep_seconds"] == 27000
    assert day_row(db, "2026-03-14")["sleep_seconds"] is None
    assert "уже есть" in last_log(db)["error"]


@pytest.mark.parametrize("start", ["2026-03-15T18:00:00", 1773597600000])
def test_activity_start_formats(start):
    rows = parsers.parse_activities([activity(startTimeLocal=start)], lambda message: None)
    assert rows[0]["start_local"] == "2026-03-15 18:00:00"


# --- Заглушки ------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "column", "stub"),
    [
        ("averageStressLevel", "stress_avg", -1),
        ("averageStressLevel", "stress_avg", -2),
        ("restingHeartRate", "resting_hr", 0),
        ("bodyBatteryHighestValue", "body_battery_max", -1),
        ("bodyBatteryLowestValue", "body_battery_min", -1),
        ("totalSteps", "steps", -1),
    ],
)
def test_summary_stubs_become_null(db, field, column, stub):
    put(db, endpoints.DAILY_SUMMARY, DAY, summary(**{field: stub}))
    normalize(db)
    row = day_row(db)
    assert row[column] is None
    assert sum(row[name] is None for name in parsers.SUMMARY_COLUMNS) == 1


def test_night_and_activity_stubs_become_null(db):
    put(db, endpoints.SLEEP, DAY, sleep(sleepTimeSeconds=0, sleepScores={"overall": {"value": 0}}))
    put(db, endpoints.HRV, DAY, {"calendarDate": DAY, "lastNightAvg": 0})
    put(db, endpoints.ACTIVITIES, DAY, [activity(averageHR=0.0, maxHR=-1)])
    normalize(db)
    row = day_row(db)
    assert (row["sleep_seconds"], row["sleep_score"], row["hrv_night_avg"]) == (None, None, None)
    assert (activities(db)[0]["avg_hr"], activities(db)[0]["max_hr"]) == (None, None)


@pytest.mark.parametrize(
    ("field", "column"),
    [
        ("totalSteps", "steps"),
        ("averageStressLevel", "stress_avg"),
        ("bodyBatteryHighestValue", "body_battery_max"),
        ("bodyBatteryLowestValue", "body_battery_min"),
    ],
)
def test_zero_is_real_only_when_watch_uploaded_data(db, field, column):
    put(db, endpoints.DAILY_SUMMARY, DAY, summary(**{field: 0}))
    put(
        db, endpoints.DAILY_SUMMARY, "2026-03-16",
        summary(**{"calendarDate": "2026-03-16", field: 0, "includesWellnessData": False}),
    )
    normalize(db)
    assert day_row(db)[column] == 0
    assert day_row(db, "2026-03-16")[column] is None


# --- Неожиданные ответы --------------------------------------------------


def test_unknown_fields_and_endpoint_are_harmless(db):
    put(db, endpoints.DAILY_SUMMARY, DAY, summary(newField={"a": [1]}))
    put(db, "/new-service/new", DAY, {})
    normalize(db)
    assert day_row(db)["steps"] == 5000
    assert last_log(db)["status"] == "ok"
    assert "неизвестный эндпоинт /new-service/new" in last_log(db)["error"]


REQUIRED = [
    *[(endpoints.SLEEP, sleep(), name) for name in
      ("calendarDate", "sleepTimeSeconds", "sleepScores", "sleepEndTimestampLocal")],
    *[(endpoints.HRV, {"calendarDate": DAY, "lastNightAvg": 60}, name) for name in
      ("calendarDate", "lastNightAvg")],
    *[(endpoints.DAILY_SUMMARY, summary(), name) for name in
      ("calendarDate", "restingHeartRate", "averageStressLevel", "bodyBatteryHighestValue",
       "bodyBatteryLowestValue", "totalSteps")],
    *[(endpoints.ACTIVITIES, activity(), name) for name in
      ("activityId", "startTimeLocal", "activityType", "duration", "averageHR", "maxHR")],
]


@pytest.mark.parametrize(("endpoint", "payload", "name"), REQUIRED)
def test_missing_required_field_is_logged(db, endpoint, payload, name):
    broken = without(payload, name)
    put(db, endpoint, DAY, [broken] if endpoint == endpoints.ACTIVITIES else broken)
    normalize(db)
    assert last_log(db)["status"] == "ok"
    assert f"нет поля {name} [{DAY}]" in last_log(db)["error"]


def test_unexpected_score_key_is_named_in_log(db):
    put(db, endpoints.SLEEP, DAY, sleep(sleepScores={"total": {"value": 80}}))
    normalize(db)
    assert day_row(db)["sleep_score"] is None
    assert "нет поля sleepScores.overall, есть ключи ['total']" in last_log(db)["error"]


@pytest.mark.parametrize("endpoint", endpoints.ALL)
@pytest.mark.parametrize(
    "text",
    ["{", "", '{"calendarDate": NaN}', "[" * 200_000, '"строка"', "7"],
    ids=["cut", "empty", "nan", "deep", "string", "number"],
)
def test_broken_day_does_not_stop_others(raw_db, dataset, endpoint, text):
    # 2026-03-17: вторник, есть тренировка и все метрики
    day = "2026-03-17"
    put(raw_db, endpoint, day, text)
    normalize(raw_db)
    others = [row for row in expected(dataset) if row["date"] != day]
    assert [row for row in metrics(raw_db) if row["date"] != day] == others
    lost = service.DAILY[endpoint][1] if endpoint in service.DAILY else ()
    original = next(row for row in expected(dataset) if row["date"] == day)
    assert {name: day_row(raw_db, day)[name] for name in METRICS} == {
        name: None if name in lost else original[name] for name in METRICS
    }
    kept = [a for a in dataset.activities if a["start_local"][:10] != day]
    assert activities(raw_db) == (kept if endpoint == endpoints.ACTIVITIES else dataset.activities)
    assert last_log(raw_db)["status"] == "ok"
    assert day in last_log(raw_db)["error"]


@pytest.mark.parametrize("endpoint", endpoints.ALL)
def test_broken_refetch_keeps_known_values(raw_db, dataset, endpoint):
    normalize(raw_db)
    put(raw_db, endpoint, "2026-03-17", "{")
    normalize(raw_db)
    assert metrics(raw_db) == expected(dataset)
    assert activities(raw_db) == dataset.activities


@pytest.mark.parametrize("wake_day", ["2026-03-14", "2026-03-16"])
@pytest.mark.parametrize("neighbour", [False, True], ids=["alone", "with-summary"])
def test_broken_refetch_keeps_night_of_neighbour_day(db, wake_day, neighbour):
    """Ответ лежит под 15-м, пробуждение на соседний день, затем ответ стал битым."""
    if neighbour:
        put(db, endpoints.DAILY_SUMMARY, wake_day, summary(calendarDate=wake_day))
        put(db, endpoints.SLEEP, wake_day, None)
    put(db, endpoints.SLEEP, DAY, sleep(sleepEndTimestampLocal=f"{wake_day}T07:00:00"))
    normalize(db)
    before = metrics(db)
    assert day_row(db, wake_day)["sleep_seconds"] == 27000
    put(db, endpoints.SLEEP, DAY, "{")
    normalize(db)
    normalize(db)
    assert metrics(db) == before

    put(db, endpoints.SLEEP, DAY, sleep())
    normalize(db)
    assert [row["date"] for row in metrics(db) if row["sleep_seconds"]] == [DAY]


def test_new_value_beats_old_one_next_to_broken_day(db):
    """Сосед битого дня прислал новый ответ: старое значение его не заменяет."""
    day = "2026-03-16"
    first = sleep(calendarDate=day, sleepEndTimestampLocal=f"{day}T07:00:00")
    put(db, endpoints.SLEEP, day, first)
    normalize(db)
    put(db, endpoints.SLEEP, day, {**first, "sleepTimeSeconds": 20000})
    put(db, endpoints.SLEEP, DAY, "{")
    normalize(db)
    assert (day_row(db, day)["sleep_seconds"], day_row(db, day)["sleep_score"]) == (20000, 80)


@pytest.mark.parametrize("day", ["2026-03-14", DAY, "2026-03-16"])
def test_broken_sleep_does_not_hold_other_metrics(db, day):
    """Битый сон удерживает только сон: HRV и сводка пришли заново и пусты."""
    put(db, endpoints.SLEEP, day, sleep(sleepEndTimestampLocal=f"{day}T07:00:00"))
    put(db, endpoints.HRV, day, {"calendarDate": day, "lastNightAvg": 60})
    put(db, endpoints.DAILY_SUMMARY, day, summary(calendarDate=day))
    normalize(db)
    put(db, endpoints.SLEEP, DAY, "{")
    put(db, endpoints.HRV, day, None)
    put(db, endpoints.DAILY_SUMMARY, day, None)
    normalize(db)
    row = day_row(db, day)
    assert row["sleep_seconds"] == 27000
    others = (*parsers.HRV_COLUMNS, *parsers.SUMMARY_COLUMNS)
    assert [row[name] for name in others] == [None] * len(others)


@pytest.mark.parametrize(("day", "kept"), [
    ("2026-03-13", None), ("2026-03-14", 27000), ("2026-03-16", 27000), ("2026-03-17", None),
])
def test_broken_day_holds_only_adjacent_days(db, day, kept):
    """Сон за день удалён в Garmin. Старое значение держится только рядом с битым днём."""
    put(db, endpoints.SLEEP, day, sleep(calendarDate=day, sleepEndTimestampLocal=f"{day}T07:00:00"))
    normalize(db)
    put(db, endpoints.SLEEP, day, None)
    put(db, endpoints.SLEEP, DAY, "{")
    normalize(db)
    assert day_row(db, day)["sleep_seconds"] == kept


@pytest.mark.parametrize("bad", ["52", True, [], {}, 10**30, 1e300])
def test_wrong_value_becomes_null_and_is_logged(db, bad):
    fields = without(without(summary(), "calendarDate"), "includesWellnessData")
    put(db, endpoints.DAILY_SUMMARY, DAY, summary(**dict.fromkeys(fields, bad)))
    put(db, endpoints.SLEEP, DAY, sleep(sleepTimeSeconds=bad, sleepScores={"overall": {"value": bad}}))
    put(db, endpoints.HRV, DAY, {"calendarDate": DAY, "lastNightAvg": bad})
    put(db, endpoints.ACTIVITIES, DAY, [
        activity(activityId=bad),
        activity(duration=bad, averageHR=bad, maxHR=bad, activityType={"typeKey": "\ud800"}),
    ])
    normalize(db)
    assert all(day_row(db)[name] is None for name in METRICS)
    row, = activities(db)
    assert (row["type"], row["duration_s"], row["avg_hr"], row["max_hr"]) == (None,) * 4
    assert "restingHeartRate" in last_log(db)["error"]


@pytest.mark.parametrize("bad", ["вчера", "", True, [], {}, 10**30, 1e300, "9" * 40])
def test_unreadable_time_falls_back(db, bad):
    payload = sleep(calendarDate=bad, sleepEndTimestampLocal=bad, sleepEndTimestampGMT=bad)
    put(db, endpoints.SLEEP, DAY, payload)
    put(db, endpoints.ACTIVITIES, DAY, [activity(startTimeLocal=bad, startTimeGMT=bad)])
    normalize(db)
    assert day_row(db)["sleep_seconds"] == 27000
    assert activities(db) == []
    assert "нет времени начала" in last_log(db)["error"]


def test_metric_values_do_not_reach_log(db):
    put(db, endpoints.DAILY_SUMMARY, DAY, summary(averageStressLevel=98765, restingHeartRate="43210"))
    normalize(db)
    assert "98765" not in last_log(db)["error"]
    assert "43210" not in last_log(db)["error"]


# --- report и команды ----------------------------------------------------


def test_report_counts_gaps(db):
    put(db, endpoints.DAILY_SUMMARY, DAY, summary(totalSteps=0))
    put(db, endpoints.SLEEP, DAY, sleep())
    put(db, endpoints.DAILY_SUMMARY, "2026-03-13", summary(calendarDate="2026-03-13"))
    normalize(db)
    with transaction(db):
        lines = report(db, days=4).splitlines()
    assert lines[0].startswith("Период 2026-03-12..2026-03-15")
    row = next(line for line in lines if line.strip().startswith(DAY)).split()
    assert row == [DAY, "27000", "(7:30)", "80", "—", "50", "30", "90", "20", "0"]
    gaps = next(line for line in lines if "пропуски" in line).split()
    assert gaps[1::2] == ["3/4", "3/4", "4/4", "2/4", "2/4", "2/4", "2/4", "2/4"]
    assert gaps[2::2] == ["(75%)", "(75%)", "(100%)"] + ["(50%)"] * 5
    assert lines[-1] == "Нет строки в базе: 2026-03-12, 2026-03-14"


def test_report_on_empty_database(db):
    assert "нет ни одного дня" in report(db, days=7)


def test_commands(raw_db, dataset, tmp_path, capsys):
    path = str(tmp_path / "test.db")
    main(["run", "--db", path])
    main(["rebuild", "--db", path])
    main(["report", "--days", "7", "--db", path])
    output = capsys.readouterr().out
    assert f"rebuild: дней 60, тренировок {len(dataset.activities)}\n" in output
    assert "Период 2026-04-09..2026-04-15" in output
    assert metrics(raw_db) == expected(dataset)


def test_normalizer_command_is_installed(raw_db, dataset, tmp_path):
    script = Path(sysconfig.get_path("scripts")) / "normalizer"
    done = subprocess.run(
        [script, "rebuild", "--db", tmp_path / "test.db"],
        capture_output=True, text=True, encoding="utf-8", env={**os.environ, "PYTHONUTF8": "1"},
    )
    assert done.returncode == 0, done.stderr
    assert metrics(raw_db) == expected(dataset)


@pytest.mark.parametrize(
    "arguments", [["run"], ["rebuild"], ["report", "--days", "7"], ["report", "--help"]]
)
def test_cyrillic_output_with_windows_encoding(raw_db, tmp_path, arguments):
    """Вывод в файл или канал на Windows идёт в cp1252, где кириллицы нет."""
    put(raw_db, endpoints.SLEEP, "2026-04-15", "{")
    normalize(raw_db)
    done = subprocess.run(
        [sys.executable, "-m", "normalizer", *arguments, "--db", tmp_path / "test.db"],
        capture_output=True, encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"},
    )
    assert done.returncode == 0, done.stderr
    assert "дней" in done.stdout or "пропуски" in done.stdout or "день" in done.stdout


def test_command_does_not_create_database(tmp_path):
    with pytest.raises(SystemExit) as error:
        main(["report", "--db", str(tmp_path / "none.db")])
    assert error.value.code == 1
    assert not (tmp_path / "none.db").exists()
