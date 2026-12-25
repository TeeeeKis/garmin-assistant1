import json
import os
import sqlite3
import subprocess
import sys
from dataclasses import asdict
from datetime import date, timedelta
from decimal import Decimal

import pytest

from analytics import service
from analytics.__main__ import main
from analytics.algorithm import evaluate, reasons
from analytics.config import ALGO_VERSION, CONFIG
from common import synthetic

DAY = date(2026, 5, 31)
HRV, HR, SLEEP = "hrv_night_avg", "resting_hr", "sleep_seconds"
NORMAL = {HRV: 60, HR: 50, SLEEP: 28_000}


def history(days=30, **today):
    """days дней истории перед DAY и сам день.

    HRV 52/60/68 и пульс 46/50/54 подобраны так, что при 17 днях с 8 парами
    крайних значений стандартное отклонение целое: 8 и 4.
    """
    metrics = {}
    for n in range(1, days + 1):
        shift = 0 if n == 1 else (-1 if n % 2 else 1)
        metrics[DAY - timedelta(days=n)] = {
            HRV: 60 + 8 * shift, HR: 50 + 4 * shift, SLEEP: 28_000,
        }
    metrics[DAY] = NORMAL | today
    return metrics


def exact(**today):
    """17 дней: медианы 60, 50, 28000; отклонения ровно 8 и 4; 85% сна = 23800."""
    return history(17, **today)


def without(metrics, *names):
    return {day: {k: None if k in names else v for k, v in row.items()} for day, row in metrics.items()}


def verdict(metrics):
    return evaluate(metrics, DAY).verdict


# --- вердикты и границы


def test_exact_history_has_round_numbers():
    result = evaluate(exact(), DAY).metrics
    assert [(m.baseline, m.std, m.limit) for m in result.values()] == [
        (60, 8, 52), (50, 4, 54), (28_000, 0, 23_800),
    ]


@pytest.mark.parametrize(
    ("today", "expected"),
    [
        ({}, "go"),
        ({HRV: 40}, "easy"),
        ({HR: 60}, "easy"),
        ({SLEEP: 20_000}, "easy"),
        ({HRV: 40, HR: 60}, "rest"),
        ({HRV: 40, SLEEP: 20_000}, "rest"),
        ({HR: 60, SLEEP: 20_000}, "rest"),
        ({HRV: 40, HR: 60, SLEEP: 20_000}, "rest"),
        ({HRV: None, SLEEP: None}, "no_data"),
        ({HRV: None, HR: None, SLEEP: None}, "no_data"),
    ],
)
def test_verdicts(today, expected):
    assert verdict(exact(**today)) == expected


@pytest.mark.parametrize(
    ("name", "on_limit", "beyond"), [(HRV, 52, 51), (HR, 54, 55), (SLEEP, 23_800, 23_799)]
)
def test_flag_only_beyond_limit(name, on_limit, beyond):
    assert evaluate(exact(**{name: on_limit}), DAY).metrics[name].flag is False
    assert evaluate(exact(**{name: beyond}), DAY).metrics[name].flag is True


@pytest.mark.parametrize(("name", "value"), [(HRV, 200), (HR, 30), (SLEEP, 50_000)])
def test_deviation_in_other_direction_is_not_a_flag(name, value):
    assert verdict(exact(**{name: value})) == "go"


def test_zero_spread_flags_any_worse_value():
    metrics = {DAY - timedelta(days=n): NORMAL for n in range(1, 31)}
    assert verdict(metrics | {DAY: NORMAL}) == "go"
    assert verdict(metrics | {DAY: NORMAL | {HR: 51}}) == "easy"


# --- окно


def test_13_days_give_no_data_and_14_give_verdict():
    assert verdict(history(13)) == "no_data"
    assert verdict(history(14)) == "go"


def test_minimum_counts_values_of_each_metric_not_days():
    metrics = history(30)
    for n in range(1, 18):  # у HRV остаётся 13 значений
        metrics[DAY - timedelta(days=n)][HRV] = None
    result = evaluate(metrics, DAY)
    assert result.metrics[HRV].status == "no_baseline"
    assert (result.verdict, result.available) == ("go", 2)


def test_window_is_30_days_before_date():
    result = evaluate(history(40), DAY)
    days = [day for day, _ in result.metrics[HR].history]
    assert (days[0], days[-1], len(days)) == (date(2026, 5, 1), date(2026, 5, 30), 30)


def test_gaps_do_not_extend_window():
    metrics = {day: row for day, row in history(60).items() if (DAY - day).days not in range(1, 18)}
    assert verdict(metrics) == "no_data"  # в окне 13 дней, старше есть ещё 30


def test_day_itself_is_not_in_baseline():
    assert evaluate(exact(**{HR: 500}), DAY).metrics[HR].baseline == 50


def test_baseline_is_median_not_mean():
    metrics = exact()
    metrics[DAY - timedelta(days=1)][HR] = 220  # выброс вместо 50
    assert evaluate(metrics, DAY).metrics[HR].baseline == 54


def test_future_does_not_change_past():
    metrics = exact()
    before = evaluate(metrics, DAY)
    future = {DAY + timedelta(days=n): {HRV: 1, HR: 200, SLEEP: 1} for n in range(1, 40)}
    assert evaluate(metrics | future, DAY) == before


# --- неполные данные


def test_works_without_hrv():
    for today, expected in (
        ({}, "go"), ({HR: 60}, "easy"), ({SLEEP: 20_000}, "easy"), ({HR: 60, SLEEP: 20_000}, "rest"),
    ):
        result = evaluate(without(exact(**today), HRV), DAY)
        assert (result.verdict, result.available) == (expected, 2)


def test_one_flagged_metric_alone_is_no_data():
    result = evaluate(without(exact(**{HR: 90}), HRV, SLEEP), DAY)
    assert (result.verdict, result.available, result.flags) == ("no_data", 1, 1)


def test_reasons_for_every_status():
    metrics = without(exact(**{HR: 60, SLEEP: None}), HRV)
    metrics[DAY][HRV] = 61
    assert reasons(evaluate(metrics, DAY)) == {
        "window": {"from": "2026-05-01", "to": "2026-05-30", "min_values": 14},
        "available": 1,
        "flags": 1,
        "metrics": {
            HRV: {
                "status": "no_baseline", "value": 61, "baseline": None, "delta": None,
                "std": None, "limit": None, "n": 0, "rule": "below_std", "factor": 1.0,
            },
            HR: {
                "status": "flag", "value": 60, "baseline": 50.0, "delta": 10.0,
                "std": 4.0, "limit": 54.0, "n": 17, "rule": "above_std", "factor": 1.0,
            },
            SLEEP: {
                "status": "no_value", "value": None, "baseline": 28000.0, "delta": None,
                "std": 0.0, "limit": 23800.0, "n": 17, "rule": "below_ratio", "factor": 0.85,
            },
        },
    }


def test_thresholds_are_pinned_to_version():
    """Упал этот тест: пороги изменились. Поднимите ALGO_VERSION и обновите числа здесь."""
    assert (ALGO_VERSION, asdict(CONFIG)) == ("v1", {
        "window_days": 30, "min_values": 14, "min_metrics": 2, "rest_flags": 2,
        "hrv": {"kind": "below_std", "factor": Decimal("1")},
        "resting_hr": {"kind": "above_std", "factor": Decimal("1")},
        "sleep": {"kind": "below_ratio", "factor": Decimal("0.85")},
    })


# --- запись в базу


@pytest.fixture
def clock(monkeypatch):
    """Управляемые «сейчас» и «сегодня»."""
    now = {"utc": "2026-04-15T06:00:00Z"}
    monkeypatch.setattr(service, "utc_now_iso", lambda: now["utc"])
    monkeypatch.setattr(service, "local_today", lambda: synthetic.END)
    return now


def readiness(conn):
    return {row["date"]: dict(row) for row in conn.execute("SELECT * FROM readiness ORDER BY date")}


def test_run_on_synthetic_days(metrics_db, clock):
    assert service.run(metrics_db) == (60, 60)
    rows = readiness(metrics_db)
    verdicts = {day: row["verdict"] for day, row in rows.items()}
    assert verdicts[synthetic.BAD_NIGHT.isoformat()] == "rest"
    assert verdicts[synthetic.WATCH_OFF.isoformat()] == "no_data"
    assert verdicts[synthetic.MISSING_NIGHTS[1].isoformat()] == "no_data"  # остался один пульс
    assert all(verdicts[day.isoformat()] in ("easy", "rest") for day in synthetic.RESTING_HR_SPIKE)
    no_hrv = json.loads(rows[synthetic.NO_HRV_DAYS[1].isoformat()]["reasons_json"])
    assert (no_hrv["available"], no_hrv["metrics"][HRV]["status"]) == (2, "no_value")
    assert {row["algo_version"] for row in rows.values()} == {"v1"}


def test_second_run_changes_nothing(metrics_db, clock):
    service.run(metrics_db)
    before = readiness(metrics_db)
    clock["utc"] = "2026-04-15T07:00:00Z"
    assert service.run(metrics_db) == (60, 0)
    assert readiness(metrics_db) == before


def test_late_data_updates_verdict(metrics_db, clock):
    service.run(metrics_db)
    day = synthetic.WATCH_OFF.isoformat()
    metrics_db.execute(
        "UPDATE daily_metrics SET resting_hr = 52, sleep_seconds = 27000 WHERE date = ?", (day,)
    )
    clock["utc"] = "2026-04-15T07:00:00Z"
    service.run(metrics_db)
    row = readiness(metrics_db)[day]
    assert (row["verdict"], row["computed_at"]) == ("go", "2026-04-15T07:00:00Z")


def test_new_algo_version_rewrites_rows(metrics_db, clock, monkeypatch):
    service.run(metrics_db)
    monkeypatch.setattr(service, "ALGO_VERSION", "v2")
    assert service.run(metrics_db) == (60, 60)
    assert {row["algo_version"] for row in readiness(metrics_db).values()} == {"v2"}


def test_today_without_metrics_gets_no_data(db, clock):
    assert service.run(db) == (1, 1)
    assert readiness(db)[synthetic.END.isoformat()]["verdict"] == "no_data"


def test_run_writes_only_own_tables(metrics_db, clock):
    tables = ("raw_payloads", "daily_metrics", "activities", "journal")
    dump = lambda: [[tuple(r) for r in metrics_db.execute(f"SELECT * FROM {t}")] for t in tables]
    before = dump()
    service.run(metrics_db)
    assert dump() == before
    log = [tuple(r) for r in metrics_db.execute("SELECT service, status, error FROM sync_log")]
    assert log == [("analytics", "ok", None)]


def test_failure_is_logged_and_rolled_back(metrics_db, clock, monkeypatch):
    real, calls = service.evaluate, []

    def fail_on_third(metrics, day):
        calls.append(day)
        if len(calls) == 3:
            raise RuntimeError("сбой")
        return real(metrics, day)

    monkeypatch.setattr(service, "evaluate", fail_on_third)
    with pytest.raises(RuntimeError):
        service.run(metrics_db)
    assert readiness(metrics_db) == {}
    row = metrics_db.execute("SELECT status, finished_at, error FROM sync_log").fetchone()
    assert tuple(row) == ("error", "2026-04-15T06:00:00Z", "RuntimeError: сбой")


# --- команды


@pytest.fixture
def db_file(metrics_db):
    return metrics_db.execute("PRAGMA database_list").fetchone()["file"]


def test_explain_shows_steps_and_writes_nothing(metrics_db, db_file, capsys):
    assert main(["explain", "--date", "2026-03-17", "--db", db_file]) == 0
    out = capsys.readouterr().out
    assert "Вердикт: rest" in out and "Флагов: 3" in out
    assert "Окно нормы: 2026-02-15..2026-03-16" in out
    for table in ("readiness", "sync_log"):
        assert metrics_db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_explain_reports_missing_and_outdated_row(metrics_db, db_file, clock, capsys):
    command = ["explain", "--date", "2026-04-03", "--db", db_file]
    main(command)
    assert "записи за этот день нет" in capsys.readouterr().out
    main(["run", "--date", "2026-04-03", "--db", db_file])
    capsys.readouterr()
    main(command)
    assert "Отличается" not in capsys.readouterr().out
    metrics_db.execute(
        "UPDATE daily_metrics SET resting_hr = 52, sleep_seconds = 27000 WHERE date = '2026-04-03'"
    )
    main(command)
    assert "Отличается" in capsys.readouterr().out


@pytest.mark.parametrize("text", ["20260317", "2026-02-30", "вчера"])
def test_bad_date_is_rejected(text, capsys):
    with pytest.raises(SystemExit):
        main(["explain", "--date", text])
    assert "--date" in capsys.readouterr().err


def test_missing_database_is_not_created(tmp_path, capsys):
    target = tmp_path / "нет.db"
    assert main(["run", "--db", str(target)]) == 1
    assert not target.exists()


def test_database_without_schema(tmp_path, capsys):
    target = tmp_path / "empty.db"
    sqlite3.connect(target).close()
    assert main(["run", "--db", str(target)]) == 1
    assert "common.migrate" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("args", "database", "code", "stream", "text"),
    [
        (["explain", "--date", "2026-03-17"], "db_file", 0, "stdout", "Вердикт: rest"),
        (["run"], "db_file", 0, "stdout", "посчитано дней"),
        (["run"], "missing", 1, "stderr", "базы нет"),
        (["--help"], None, 0, "stdout", "Норма и вердикт дня"),
        (["explain", "--date", "вчера"], None, 2, "stderr", "нужна дата YYYY-MM-DD"),
    ],
)
def test_output_with_windows_encoding(db_file, tmp_path, args, database, code, stream, text):
    """Вывод в файл или канал на Windows идёт в cp1252, где кириллицы нет."""
    if database:
        args = [*args, "--db", db_file if database == "db_file" else str(tmp_path / "missing.db")]
    result = subprocess.run(
        [sys.executable, "-m", "analytics", *args],
        capture_output=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"},
    )
    assert result.returncode == code, result.stderr
    assert text in getattr(result, stream)
