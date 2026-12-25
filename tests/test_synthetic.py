import hashlib
import json
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from common import endpoints
from common import synthetic as syn
from common.db import connect
from common.migrate import migrate
from common.timeutil import LOCAL_TZ

SWAGGER = json.loads(
    (Path(__file__).parent / "fixtures" / "swagger_fields.json").read_text(encoding="utf-8")
)["schemas"]
ALL_DAYS = [syn.START + timedelta(days=n) for n in range(syn.DAYS)]
# Меняется только вместе с записью в DECISIONS.md: на этих данных стоят тесты других чатов.
SEED_42_SHA256 = "5c034710b2e561ffc78bcf5ca71a44690631323750abd6b4eb9647b0bbed82c9"


def fingerprint(data):
    content = [syn.raw_rows(data), data.metrics, data.activities]
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()


def metric(data, day):
    return next(row for row in data.metrics if row["date"] == day.isoformat())


def run_cli(*args):
    return subprocess.run(
        [sys.executable, "-m", "common.synthetic", *map(str, args)],
        capture_output=True,
        encoding="utf-8",
    )


def test_same_seed_same_data(dataset):
    assert fingerprint(syn.generate(42)) == fingerprint(dataset) == SEED_42_SHA256


def test_other_seed_other_data(dataset):
    assert fingerprint(syn.generate(43)) != fingerprint(dataset)


def test_sixty_days_without_gaps(dataset):
    assert [row["date"] for row in dataset.metrics] == [day.isoformat() for day in ALL_DAYS]
    assert set(dataset.raw) == {(e, d) for e in endpoints.ALL for d in ALL_DAYS}


@pytest.mark.parametrize("seed", [42, 1, 2, 3])
def test_scenarios_exist_for_any_seed(seed):
    data = syn.generate(seed)
    for day in syn.MISSING_NIGHTS:
        assert data.raw[endpoints.SLEEP, day] is None and data.raw[endpoints.HRV, day] is None
        row = metric(data, day)
        assert row["sleep_seconds"] is row["sleep_score"] is row["hrv_night_avg"] is None
        assert row["resting_hr"] is not None
    for day in syn.NO_HRV_DAYS:
        assert data.raw[endpoints.HRV, day] is None
        assert metric(data, day)["hrv_night_avg"] is None
        assert metric(data, day)["sleep_seconds"] is not None
    assert data.raw[endpoints.HRV, syn.HRV_NULL_VALUE]["lastNightAvg"] is None
    assert metric(data, syn.HRV_NULL_VALUE)["hrv_night_avg"] is None
    assert data.raw[endpoints.SLEEP, syn.NO_SLEEP_SCORE]["sleepScores"] == {}

    normal = [r for r in data.metrics if r["date"] < syn.BAD_NIGHT.isoformat()]
    bad = metric(data, syn.BAD_NIGHT)
    assert bad["sleep_seconds"] < 0.7 * min(r["sleep_seconds"] or 10**6 for r in normal)
    assert bad["hrv_night_avg"] < min(r["hrv_night_avg"] or 10**6 for r in normal)
    for day in syn.RESTING_HR_SPIKE:
        assert metric(data, day)["resting_hr"] >= 8 + max(r["resting_hr"] for r in normal)

    placeholder = data.raw[endpoints.DAILY_SUMMARY, syn.STRESS_PLACEHOLDER]
    assert placeholder["averageStressLevel"] == -1
    assert metric(data, syn.STRESS_PLACEHOLDER)["stress_avg"] is None
    assert metric(data, syn.ZERO_STEPS)["steps"] == 0
    off = metric(data, syn.WATCH_OFF)
    assert {v for k, v in off.items() if k not in ("date", "updated_at")} == {None}


def test_dst_night(dataset):
    sleep = dataset.raw[endpoints.SLEEP, syn.DST_NIGHT]
    start = datetime.fromisoformat(sleep["sleepStartTimestampLocal"])
    end = datetime.fromisoformat(sleep["sleepEndTimestampLocal"])
    assert start.date() == date(2026, 3, 28) and end.date() == syn.DST_NIGHT
    assert start.utcoffset() == timedelta(hours=1) and end.utcoffset() == timedelta(hours=2)
    in_bed = sleep["sleepTimeSeconds"] + sleep["awakeSleepSeconds"]
    assert (end - start).total_seconds() == in_bed
    # По стрелкам часов ночь выглядит на час длиннее, чем была.
    wall = end.replace(tzinfo=None) - start.replace(tzinfo=None)
    assert wall.total_seconds() == in_bed + 3600
    summary = dataset.raw[endpoints.DAILY_SUMMARY, syn.DST_NIGHT]
    assert summary["durationInMilliseconds"] == 23 * 3600 * 1000


def test_night_belongs_to_wake_up_day(dataset):
    before_midnight = 0
    for day in ALL_DAYS:
        sleep = dataset.raw[endpoints.SLEEP, day]
        if sleep is None or day == syn.MILLIS_TIMESTAMPS:
            continue
        start = datetime.fromisoformat(sleep["sleepStartTimestampGMT"]).astimezone(LOCAL_TZ)
        end = datetime.fromisoformat(sleep["sleepEndTimestampGMT"]).astimezone(LOCAL_TZ)
        assert end.date() == day == date.fromisoformat(sleep["calendarDate"])
        assert start == datetime.fromisoformat(sleep["sleepStartTimestampLocal"])
        before_midnight += start.date() < day
    assert 0 < before_midnight < syn.DAYS - 5  # есть ночи, начатые и до, и после полуночи


def test_millis_night(dataset):
    sleep = dataset.raw[endpoints.SLEEP, syn.MILLIS_TIMESTAMPS]
    end = datetime.fromtimestamp(sleep["sleepEndTimestampGMT"] / 1000, LOCAL_TZ)
    assert end.date() == syn.MILLIS_TIMESTAMPS


def test_expected_rows_match_raw(dataset):
    """Ожидаемые метрики действительно выводятся из сырого JSON."""
    for row in dataset.metrics:
        day = date.fromisoformat(row["date"])
        sleep = dataset.raw[endpoints.SLEEP, day] or {}
        hrv = dataset.raw[endpoints.HRV, day] or {}
        summary = dataset.raw[endpoints.DAILY_SUMMARY, day]
        stress = summary["averageStressLevel"]
        assert row["sleep_seconds"] == sleep.get("sleepTimeSeconds")
        assert row["sleep_score"] == sleep.get("sleepScores", {}).get("overall", {}).get("value")
        assert row["hrv_night_avg"] == hrv.get("lastNightAvg")
        assert row["resting_hr"] == summary["restingHeartRate"]
        assert row["stress_avg"] == (None if stress is None or stress < 0 else stress)
        assert row["body_battery_max"] == summary["bodyBatteryHighestValue"]
        assert row["body_battery_min"] == summary["bodyBatteryLowestValue"]
        assert row["steps"] == summary["totalSteps"]


def check_swagger(schema, item, allow_millis=False):
    types = {"integer": int, "number": (int, float), "string": str, "boolean": bool,
             "object": dict, "array": list}
    unknown = set(item) - set(SWAGGER[schema])
    assert not unknown, f"{schema}: полей нет в Swagger: {unknown}"
    for name, value in item.items():
        kind, _, detail = SWAGGER[schema][name].partition(":")
        if value is None or (allow_millis and detail == "date-time"):
            continue
        assert isinstance(value, types[kind]), f"{schema}.{name}"
        assert kind == "boolean" or not isinstance(value, bool), f"{schema}.{name}"
        if "|" in detail:
            assert value in detail.split("|")
        if detail == "date-time":
            assert datetime.fromisoformat(value).tzinfo is not None


def test_raw_uses_only_swagger_fields(dataset):
    for (endpoint, day), payload in dataset.raw.items():
        if endpoint == endpoints.SLEEP and payload:
            check_swagger("DailySleepDTO", payload, day == syn.MILLIS_TIMESTAMPS)
            for score in payload["sleepScores"].values():
                check_swagger("SleepScoreItem", score)
        elif endpoint == endpoints.HRV and payload:
            check_swagger("HrvSummaryDTO", payload)
            check_swagger("BaselineScoreDTO", payload["baseline"])
        elif endpoint == endpoints.DAILY_SUMMARY:
            check_swagger("UserDailySummaryDto", payload)
        elif endpoint == endpoints.ACTIVITIES:
            for activity in payload:
                check_swagger("SummarizedActivityDTO", activity)
                check_swagger("ActivityTypeDTO", activity["activityType"])


def test_api_response_shapes(dataset):
    night = syn.MISSING_NIGHTS[1]
    week = (night - timedelta(days=3), night + timedelta(days=3))
    sleep = syn.api_response(dataset, endpoints.SLEEP, *week)
    assert len(sleep) == 5  # из 7 дней две ночи пропущены
    hrv = syn.api_response(dataset, endpoints.HRV, *week)
    check_swagger("HrvDailySummaryDTO", hrv)
    assert syn.api_response(dataset, endpoints.HRV, night, night) is None  # 204
    starts = [
        item["startTimeLocal"]
        for item in syn.api_response(dataset, endpoints.ACTIVITIES, syn.START, syn.END)
    ]
    assert starts == sorted(starts, reverse=True) and len(starts) == len(dataset.activities)
    summary = syn.api_response(dataset, endpoints.DAILY_SUMMARY, night, night)
    assert summary["calendarDate"] == night.isoformat()
    with pytest.raises(ValueError):
        syn.api_response(dataset, endpoints.DAILY_SUMMARY, *week)


def test_load_twice_makes_no_duplicates(db, dataset):
    for _ in range(2):
        syn.load_raw(db, dataset)
        syn.load_metrics(db, dataset)
    counts = [
        db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for table in ("raw_payloads", "daily_metrics", "activities")
    ]
    assert counts == [4 * syn.DAYS, syn.DAYS, len(dataset.activities)]


def test_loaded_metrics_keep_null_and_zero(metrics_db):
    def steps(day):
        return metrics_db.execute(
            "SELECT steps FROM daily_metrics WHERE date = ?", (day.isoformat(),)
        ).fetchone()[0]

    assert steps(syn.WATCH_OFF) is None
    assert steps(syn.ZERO_STEPS) == 0


def test_missing_night_is_json_null_in_raw(raw_db):
    row = raw_db.execute(
        "SELECT payload_json FROM raw_payloads WHERE endpoint = ? AND date_key = ?",
        (endpoints.SLEEP, syn.MISSING_NIGHTS[0].isoformat()),
    ).fetchone()
    assert row["payload_json"] == "null"


def test_cli_is_repeatable(tmp_path):
    outputs = []
    for name in ("a", "b"):
        result = run_cli("--seed", 7, "--out", tmp_path / name, "--db", tmp_path / "synthetic.db")
        assert result.returncode == 0, result.stderr
        files = sorted((tmp_path / name).rglob("*.json"))
        outputs.append({str(f.relative_to(tmp_path / name)): f.read_bytes() for f in files})
    assert outputs[0] == outputs[1] and len(outputs[0]) == 8


def test_cli_refuses_real_database(tmp_path):
    path = tmp_path / "real.db"
    conn = connect(path)
    migrate(conn)
    result = run_cli("--db", path)
    assert result.returncode != 0 and "Отказ" in result.stderr
    assert conn.execute("SELECT count(*) FROM raw_payloads").fetchone()[0] == 0
    conn.close()
