import json
import re
import sqlite3
from datetime import date, datetime

import pytest

from bot import replies, texts
from bot.__main__ import main
from bot.climb import Climb, ClimbError, parse_climb
from bot.data import HRV, RESTING_HR, SLEEP, ReasonsError, parse_reasons
from common import synthetic as syn
from common.db import connect
from common.migrate import migrate
from common.timeutil import LOCAL_TZ

DAY = date(2026, 3, 1)
NOW = datetime(2026, 3, 1, 11, 0, tzinfo=LOCAL_TZ)


def metric(value, norm=None, deviation=None, flag=False):
    """Метрика в формате analytics v1. Лишние для бота поля (std, limit, n) опущены."""
    status = "no_value" if value is None else "no_baseline" if norm is None else "ok"
    return {
        "status": "flag" if flag else status,
        "value": value, "baseline": norm, "delta": deviation,
    }


NORMAL = {
    SLEEP: metric(26400, 26100, 300),
    HRV: metric(62, 61.5, 0.5),
    RESTING_HR: metric(52, 52, 0),
}


def add_readiness(conn, verdict, day=DAY, **changes):
    reasons = {"metrics": {**NORMAL, **changes}}
    conn.execute(
        "INSERT INTO readiness VALUES (?, ?, ?, 'v1', '2026-03-01T06:00:00Z')",
        (day.isoformat(), verdict, json.dumps(reasons)),
    )


def add_sync(conn, status, finished, service="collector"):
    conn.execute(
        "INSERT INTO sync_log (service, started_at, finished_at, status, error)"
        " VALUES (?, ?, ?, ?, 'секретный текст')",
        (service, finished or "2026-03-01T05:00:00Z", finished, status),
    )


def today(conn):
    return replies.reply(conn, "/today", NOW)


# Вердикты


def test_go(db):
    add_readiness(db, "go")
    assert today(db) == replies.morning(db, NOW) == (
        "На полную\n"
        "Сон: 7 ч 20 мин, норма 7 ч 15 мин (+5 мин)\n"
        "HRV: 62 мс, норма 61,5 мс (+0,5 мс)\n"
        "Пульс покоя: 52, норма 52 (как обычно)"
    )


def test_easy_names_the_reason(db):
    add_readiness(db, "easy", **{RESTING_HR: metric(66, 52, 14, True)})
    lines = today(db).splitlines()
    assert lines[0] == "Легко"
    assert lines[3] == "Пульс покоя: 66, норма 52 (+14)"
    assert lines[4] == "Причина: пульс покоя выше нормы"


def test_rest_with_all_flags_fits_six_lines(db):
    add_readiness(db, "rest", **{
        SLEEP: metric(13800, 26100, -12300, True),
        HRV: metric(38, 62, -24, True),
        RESTING_HR: metric(57, 52, 5, True),
    })
    text = today(db)
    assert text == (
        "Отдых\n"
        "Сон: 3 ч 50 мин, норма 7 ч 15 мин (−3 ч 25 мин)\n"
        "HRV: 38 мс, норма 62 мс (−24 мс)\n"
        "Пульс покоя: 57, норма 52 (+5)\n"
        "Причина: сон короче нормы, HRV ниже нормы, пульс покоя выше нормы"
    )
    assert len(text.splitlines()) <= 6


def test_no_data_without_norms(db):
    add_readiness(db, "no_data", **{
        SLEEP: metric(26400), HRV: metric(62), RESTING_HR: metric(52),
    })
    assert today(db) == (
        "Мало данных\n"
        "Сон: 7 ч 20 мин, нормы пока нет\n"
        "HRV: 62 мс, нормы пока нет\n"
        "Пульс покоя: 52, нормы пока нет"
    )


def test_flag_is_not_a_reason_when_verdict_is_no_data(db):
    add_readiness(db, "no_data", **{
        SLEEP: metric(None), HRV: metric(38, 62, -24, True), RESTING_HR: metric(None),
    })
    assert "Причина" not in today(db)


def test_example_from_analytics(db):
    """Дословный пример формата v1 от чата 3."""
    example = (
        '{"window": {"from": "2026-02-18", "to": "2026-03-19", "min_values": 14},'
        ' "available": 2, "flags": 0, "metrics": {'
        '"hrv_night_avg": {"status": "no_value", "value": null, "baseline": 62.0, "delta": null,'
        ' "std": 6.3, "limit": 55.7, "n": 25, "rule": "below_std", "factor": 1.0},'
        '"resting_hr": {"status": "ok", "value": 53, "baseline": 52.0, "delta": 1.0,'
        ' "std": 1.36, "limit": 53.36, "n": 30, "rule": "above_std", "factor": 1.0},'
        '"sleep_seconds": {"status": "ok", "value": 26940, "baseline": 25560.0, "delta": 1380.0,'
        ' "std": 3196.85, "limit": 21726.0, "n": 27, "rule": "below_ratio", "factor": 0.85}}}'
    )
    db.execute(
        "INSERT INTO readiness VALUES (?, 'go', ?, 'v1', '2026-03-01T06:00:00Z')",
        (DAY.isoformat(), example),
    )
    assert today(db) == (
        "На полную\n"
        "Сон: 7 ч 29 мин, норма 7 ч 6 мин (+23 мин)\n"
        "HRV: нет данных\n"
        "Пульс покоя: 53, норма 52 (+1)"
    )


# Пропуски


@pytest.mark.parametrize(
    ("name", "line"),
    [(SLEEP, "Сон: нет данных"), (HRV, "HRV: нет данных"), (RESTING_HR, "Пульс покоя: нет данных")],
)
def test_missing_metric_is_not_zero(db, name, line):
    add_readiness(db, "go", **{name: metric(None, 50)})
    assert line in today(db).splitlines()


def test_morning_without_night_data_is_a_notice(db):
    assert replies.morning(db, NOW) == texts.NO_NIGHT_DATA
    assert today(db) == texts.NO_VERDICT
    # Вердикт посчитан раньше, чем пришла ночь: это ещё не отчёт.
    add_readiness(db, "no_data", **{SLEEP: metric(None), HRV: metric(None)})
    assert replies.morning(db, NOW) == texts.NO_NIGHT_DATA


@pytest.mark.parametrize("missing", [SLEEP, HRV])
def test_one_night_metric_is_enough_for_report(db, missing):
    add_readiness(db, "go", **{missing: metric(None)})
    assert replies.morning(db, NOW).startswith("На полную\n")


@pytest.mark.parametrize(
    "reasons",
    [
        "{}", "[]", "null", json.dumps(NORMAL),
        json.dumps({"metrics": {**NORMAL, HRV: metric("62")}}),
        json.dumps({"metrics": {**NORMAL, HRV: {**NORMAL[HRV], "status": "new"}}}),
        json.dumps({"metrics": {SLEEP: NORMAL[SLEEP], HRV: NORMAL[HRV]}}),
    ],
)
def test_unexpected_reasons_are_reported_not_hidden(db, reasons):
    with pytest.raises(ReasonsError):
        parse_reasons(reasons)
    db.execute(
        "INSERT INTO readiness VALUES (?, 'go', ?, 'v1', '2026-03-01T06:00:00Z')",
        (DAY.isoformat(), reasons),
    )
    assert today(db) == texts.BROKEN_REASONS


# /week


def test_week(metrics_db):
    last = syn.WATCH_OFF  # 3 апреля, часы сняты
    add_readiness(metrics_db, "go", date(2026, 4, 2))
    add_readiness(metrics_db, "no_data", last)
    now = datetime.combine(last, NOW.timetz())
    lines = replies.reply(metrics_db, "/week", now).splitlines()
    assert len(lines) == 7
    assert lines[0] == "Пт 03.04: мало данных. Нет данных"
    assert re.fullmatch(r"Чт 02\.04: на полную\. Сон \d ч \d+ мин, HRV \d+, пульс \d+", lines[1])
    assert lines[2].startswith("Ср 01.04: нет вердикта. Сон ")
    assert lines[6].startswith("Сб 28.03: ")


def test_week_on_empty_database(db):
    lines = replies.reply(db, "/week", NOW).splitlines()
    assert len(lines) == 7
    assert all(line.endswith(": нет вердикта. Нет данных") for line in lines)


# /status


def test_status_without_sync(db):
    add_sync(db, "ok", "2026-03-01T06:05:00Z", service="normalizer")
    add_sync(db, "running", None)
    assert replies.reply(db, "/status", NOW) == "Успешной синхронизации ещё не было."


@pytest.mark.parametrize(
    ("finished", "expected"),
    [
        ("2026-03-01T06:05:00Z", "сегодня в 07:05"),
        ("2026-02-28T23:30:00Z", "сегодня в 00:30"),  # в Берлине уже 1 марта
        ("2026-02-28T22:30:00Z", "вчера в 23:30"),
        ("2026-02-20T06:05:00Z", "20.02.2026 в 07:05"),
    ],
)
def test_status_uses_berlin_time(db, finished, expected):
    add_sync(db, "ok", finished)
    text = replies.reply(db, "/status", NOW)
    assert text == f"Последняя успешная синхронизация: {expected}."


def test_status_shows_failure_only_after_last_success(db):
    add_sync(db, "error", "2026-03-01T05:05:00Z")
    add_sync(db, "ok", "2026-03-01T06:05:00Z")
    assert "не удалась" not in replies.reply(db, "/status", NOW)
    add_sync(db, "error", "2026-03-01T07:05:00Z")
    text = replies.reply(db, "/status", NOW)
    assert "сегодня в 07:05" in text and "не удалась: сегодня в 08:05" in text
    assert "секретный" not in text


# /climb


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ("V5 7 текст", Climb("V5", 7, "текст")),
        ("v0 1", Climb("V0", 1, None)),
        ("V17 10   ", Climb("V17", 10, None)),
        ("В5 7 кириллица", Climb("V5", 7, "кириллица")),
        ("  V5   7  два  пробела\nи строка ", Climb("V5", 7, "два  пробела\nи строка")),
    ],
)
def test_climb_accepts(arguments, expected):
    assert parse_climb(arguments) == expected


@pytest.mark.parametrize(
    "arguments",
    ["", "   ", "V5", "7", "7 V5", "V5 0", "V5 11", "V5 -1", "V5 7.5", "V5 7,5", "V5 семь",
     "V5 07", "V5 ٧", "V18 5", "V 5", "V-1 5", "V5+ 7", "6A 7", "текст 7", "V²  5"],
)
def test_climb_rejects(db, arguments):
    with pytest.raises(ClimbError):
        parse_climb(arguments)
    text = replies.reply(db, f"/climb {arguments}", NOW)
    assert text.startswith("Не записал: ") and text.endswith(texts.CLIMB_EXAMPLE)


def test_climb_reply(db):
    assert replies.reply(db, "/climb V5 7 нависание", NOW) == (
        "Записал за 01.03: V5, нагрузка 7 из 10.\nЗаметка: нависание"
    )
    assert replies.reply(db, "/climb\nV5 7", NOW) == "Записал за 01.03: V5, нагрузка 7 из 10."


def test_command_with_bot_name_and_unknown_command(db):
    assert replies.reply(db, "/Today@garmin_bot", NOW) == texts.NO_VERDICT
    for message in ("/start", "привет", ""):
        assert replies.reply(db, message, NOW) == texts.HELP


# bot preview


@pytest.fixture
def file_db(tmp_path):
    path = tmp_path / "preview.db"
    conn = connect(path)
    migrate(conn)
    add_readiness(conn, "go")
    yield path, conn
    conn.close()


def test_preview_prints_report_and_command(file_db, capsys):
    path, conn = file_db
    main(["preview", "--date", "2026-03-01", "--db", str(path)])
    assert capsys.readouterr().out.startswith("На полную\nСон: ")
    main(["preview", "--date", "2026-03-02", "--db", str(path)])
    assert capsys.readouterr().out.strip() == texts.NO_NIGHT_DATA
    main(["preview", "--date", "2026-03-01", "--db", str(path), "--command", "/climb V5 7"])
    assert capsys.readouterr().out.startswith("Записал")
    assert conn.execute("SELECT count(*) FROM journal").fetchone()[0] == 0


def test_preview_does_not_create_database(tmp_path):
    path = tmp_path / "missing.db"
    with pytest.raises(SystemExit, match="Базы нет"):
        main(["preview", "--db", str(path)])
    assert not path.exists()


def test_preview_explains_database_without_schema(tmp_path):
    path = tmp_path / "empty.db"
    sqlite3.connect(path).close()
    with pytest.raises(SystemExit, match="no such table"):
        main(["preview", "--db", str(path)])
