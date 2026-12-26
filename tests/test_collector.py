"""Сборщик против поддельного Garmin: настоящий HTTP-сервер на 127.0.0.1."""

import base64
import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from collector import __main__ as cli
from collector import sync
from collector.api import GarminApi
from collector.sync import backfill
from common import endpoints
from common.db import connect
from common.synthetic import END, MISSING_NIGHTS, START, api_response

KEY = "synthetic-key-DO-NOT-LEAK"
TODAY = date(2026, 3, 12)  # в последних 7 днях две пропущенные ночи: 03-10 и 03-11
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
HRV_PATH = "/hrv-service/hrv/daily/"
DROP = "обрыв"


def make_token(number):
    claims = json.dumps({"exp": int(time.time()) + 86400, "n": number}).encode()
    return f"head.{base64.urlsafe_b64encode(claims).decode().rstrip('=')}.SIGNATURE{number}"


class FakeGarmin:
    """Без заданных ответов отдаёт синтетику. planned (сон), planned_token и planned_for
    (по началу пути): очереди ответов (статус, заголовки, тело) или DROP, которые уйдут
    раньше обычных."""

    def __init__(self, dataset):
        self.dataset = dataset
        self.planned = []
        self.planned_token = []
        self.planned_for = {}
        self.tokens = []
        self.requests = []

    def answer(self, method, path, query, auth):
        self.requests.append((method, path, query))
        if path == TOKEN_PATH:
            if self.planned_token:
                return self.planned_token.pop(0)
            if method != "POST" or auth != f"ApiKey {KEY}":
                return 401, {}, f"bad key: {auth}"
            self.tokens.append(make_token(len(self.tokens)))
            return 200, {}, self.tokens[-1]
        if path == endpoints.SLEEP and self.planned:
            return self.planned.pop(0)
        for prefix, answers in self.planned_for.items():
            if path.startswith(prefix) and answers:
                return answers.pop(0)
        if not self.tokens or auth != f"Bearer {self.tokens[-1]}":
            return 401, {}, f"bad token: {auth}"
        return self.data(path, {name: values[0] for name, values in query.items()})

    def data(self, path, query):
        if path == endpoints.DAILY_SUMMARY:
            endpoint = path
            start = end = date.fromisoformat(query["calendarDate"])
        elif path.startswith(HRV_PATH):
            endpoint = endpoints.HRV
            start, end = map(date.fromisoformat, path.removeprefix(HRV_PATH).split("/"))
        else:
            assert path in (endpoints.SLEEP, endpoints.ACTIVITIES), path
            endpoint = path
            start, end = (date.fromisoformat(query[name]) for name in ("startDate", "endDate"))
        body = api_response(self.dataset, endpoint, start, end)
        if endpoint == endpoints.ACTIVITIES:
            first = int(query["start"])
            body = body[first:first + int(query["limit"])]
        return (204, {}, "") if body is None else (200, {}, json.dumps(body))

    def count(self, path):
        return sum(request[1] == path for request in self.requests)


@pytest.fixture
def garmin(dataset, monkeypatch, tmp_path):
    fake = FakeGarmin(dataset)

    class Handler(BaseHTTPRequestHandler):
        def handle_any(self):
            url = urlsplit(self.path)
            answer = fake.answer(
                self.command, url.path, parse_qs(url.query), self.headers["Authorization"]
            )
            if answer == DROP:
                self.close_connection = True
                return
            status, headers, body = answer
            body = body.encode()
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            if status != 204:
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = handle_any

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    monkeypatch.setenv("GARMIN_PERSONAL_API_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("GARMIN_PERSONAL_API_KEY", KEY)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "garmin.db"))
    monkeypatch.setattr(cli, "local_today", lambda: TODAY)
    monkeypatch.setattr(sync, "local_today", lambda: TODAY)

    fake.pauses = []
    fake.token_cache = tmp_path / "token.json"
    monkeypatch.setattr(
        cli, "GarminApi",
        lambda key: GarminApi(key, token_cache=fake.token_cache, sleep=fake.pauses.append),
    )
    yield fake
    server.shutdown()
    server.server_close()


def query(tmp_path, sql):
    conn = connect(tmp_path / "garmin.db")
    try:
        return [tuple(row) for row in conn.execute(sql)]
    finally:
        conn.close()


def everything_saved(tmp_path):
    rows = query(tmp_path, "SELECT endpoint, date_key, payload_json FROM raw_payloads")
    return {(endpoint, day): json.loads(payload) for endpoint, day, payload in rows}


def saved(tmp_path, endpoint=endpoints.SLEEP):
    return {day: item for (path, day), item in everything_saved(tmp_path).items()
            if path == endpoint}


def expected(dataset, start, end):
    return {(endpoint, day.isoformat()): item for (endpoint, day), item in dataset.raw.items()
            if start <= day <= end}


def runs(tmp_path):
    return query(tmp_path, "SELECT service, status, error FROM sync_log ORDER BY id")


def test_check_accepts_key(garmin, capsys):
    assert cli.main(["check"]) == 0
    assert "Ключ принят" in capsys.readouterr().out


def test_check_ignores_cached_token(garmin):
    # Иначе отозванный ключ ещё сутки выглядел бы рабочим
    assert cli.main(["check"]) == 0
    garmin.planned_token = [(401, {}, "")]
    assert cli.main(["check"]) == 1


@pytest.mark.parametrize("status", [401, 403])
def test_rejected_key_is_not_retried(garmin, capsys, status):
    garmin.planned_token = [(status, {}, "")]
    assert cli.main(["check"]) == 1
    assert "отклонил ключ" in capsys.readouterr().err
    assert garmin.count(TOKEN_PATH) == 1


@pytest.mark.parametrize("key", ["", "  ", "два слова", "with space", "line\nbreak"])
def test_unusable_key_makes_no_requests(garmin, monkeypatch, capsys, key):
    monkeypatch.setenv("GARMIN_PERSONAL_API_KEY", key)
    assert cli.main(["check"]) == 1
    assert garmin.requests == []
    if key.strip():
        assert key not in capsys.readouterr().err


def test_seven_days_are_saved_unchanged(garmin, dataset, tmp_path):
    assert cli.main(["sync", "--days", "7"]) == 0
    assert everything_saved(tmp_path) == expected(dataset, date(2026, 3, 6), TODAY)
    assert saved(tmp_path)[MISSING_NIGHTS[1].isoformat()] is None
    sleep = [query for _, path, query in garmin.requests if path == endpoints.SLEEP]
    assert sleep == [{"startDate": ["2026-03-05"], "endDate": ["2026-03-12"]}]
    assert runs(tmp_path) == [("collector", "ok", None)]


def test_default_is_three_days(garmin, tmp_path):
    assert cli.main(["sync"]) == 0
    assert sorted(saved(tmp_path)) == ["2026-03-10", "2026-03-11", "2026-03-12"]


def test_second_sync_adds_no_rows_and_reuses_token(garmin, tmp_path):
    assert cli.main(["sync"]) == 0
    before = everything_saved(tmp_path)
    assert len(before) == 3 * len(endpoints.ALL)
    assert cli.main(["sync"]) == 0
    assert everything_saved(tmp_path) == before
    assert garmin.count(TOKEN_PATH) == 1


def test_late_data_replaces_empty_day(garmin, dataset, tmp_path):
    garmin.planned = [(200, {}, "[]")]
    assert cli.main(["sync"]) == 0
    assert set(saved(tmp_path).values()) == {None}
    assert cli.main(["sync"]) == 0
    assert saved(tmp_path)["2026-03-12"] == dataset.raw[endpoints.SLEEP, TODAY]


@pytest.mark.parametrize("empty", [(200, {}, "[]"), (200, {}, ""), (204, {}, "")])
def test_empty_answer_is_null_and_keeps_known_data(garmin, tmp_path, empty):
    assert cli.main(["sync", "--days", "1"]) == 0
    known = saved(tmp_path)
    garmin.planned = [empty]
    assert cli.main(["sync", "--days", "7"]) == 0
    assert saved(tmp_path)["2026-03-12"] == known["2026-03-12"] is not None
    assert [day for day, item in saved(tmp_path).items() if item is not None] == ["2026-03-12"]


def test_401_gets_new_token_once(garmin, tmp_path):
    garmin.planned = [(401, {}, "")]
    assert cli.main(["sync"]) == 0
    assert garmin.count(TOKEN_PATH) == 2
    assert garmin.count(endpoints.SLEEP) == 2


def test_second_401_stops(garmin, tmp_path):
    garmin.planned = [(401, {}, "")] * 5
    assert cli.main(["sync"]) == 1
    assert garmin.count(TOKEN_PATH) == 2
    assert garmin.count(endpoints.SLEEP) == 2
    assert runs(tmp_path) == [("collector", "error", "сон: HTTP 401")]


def test_429_waits_as_asked(garmin):
    garmin.planned = [(429, {"Retry-After": "7"}, "")]
    assert cli.main(["sync"]) == 0
    assert garmin.pauses == [7]


def test_429_retry_after_date(garmin):
    moment = format_datetime(datetime.now(UTC) + timedelta(seconds=100), usegmt=True)
    garmin.planned = [(429, {"Retry-After": moment}, "")]
    assert cli.main(["sync"]) == 0
    assert 95 <= garmin.pauses[0] <= 100


@pytest.mark.parametrize("headers", [{}, {"Retry-After": "soon"}])
def test_429_without_usable_header_gives_up_after_pauses(garmin, tmp_path, headers):
    garmin.planned = [(429, headers, "")] * 5
    assert cli.main(["sync"]) == 1
    assert garmin.pauses == [60, 120]
    assert garmin.count(endpoints.SLEEP) == 3
    assert saved(tmp_path) == {}


def test_429_with_long_wait_stops_at_once(garmin, tmp_path):
    garmin.planned = [(429, {"Retry-After": "3600"}, "")]
    assert cli.main(["sync"]) == 1
    assert garmin.pauses == []
    assert "3600" in runs(tmp_path)[0][2]


@pytest.mark.parametrize("failure", [(500, {}, "oops"), DROP])
def test_temporary_failure_is_retried(garmin, tmp_path, failure):
    garmin.planned = [failure, failure]
    assert cli.main(["sync"]) == 0
    assert garmin.pauses == [5, 15]
    assert len(saved(tmp_path)) == 3


@pytest.mark.parametrize("failure", [(500, {}, "oops"), DROP])
def test_lasting_failure_keeps_old_data(garmin, tmp_path, failure):
    assert cli.main(["sync"]) == 0
    before = saved(tmp_path)
    garmin.planned = [failure] * 5
    assert cli.main(["sync"]) == 1
    assert garmin.count(endpoints.SLEEP) == 1 + 3
    assert saved(tmp_path) == before
    assert [status for _, status, _ in runs(tmp_path)] == ["ok", "error"]


def test_token_request_is_retried(garmin):
    garmin.planned_token = [(500, {}, ""), DROP]
    assert cli.main(["check"]) == 0
    assert garmin.pauses == [5, 15]


@pytest.mark.parametrize("body", ["<html>", "{}", '[{"sleepTimeSeconds": 1}]'])
def test_unexpected_body_saves_nothing(garmin, tmp_path, body):
    garmin.planned = [(200, {}, body)]
    assert cli.main(["sync"]) == 1
    assert saved(tmp_path) == {}
    assert garmin.pauses == []


def nights(dataset, first, last):
    return api_response(dataset, endpoints.SLEEP, first, last)


@pytest.mark.parametrize(
    "extra",
    [
        # Набор полей заготовки с живого API, значения выдуманы
        {"calendarDate": None, "sleepTimeSeconds": None, "deviceRemCapable": True,
         "retro": False, "sleepNeed": {"baseline": 1}},
        {"sleepScores": {}},
        {"calendarDate": None, "id": 5, "awakeCount": 0, "napTimeSeconds": 0},
    ],
)
def test_empty_record_does_not_lose_nights(garmin, dataset, tmp_path, caplog, extra):
    # Так может выглядеть новый день сразу после полуночи
    start = date(2026, 3, 6)
    known = nights(dataset, start, TODAY - timedelta(days=1))
    garmin.planned = [(200, {}, json.dumps([extra, *known]))]
    assert cli.main(["sync", "--days", "7"]) == 0
    assert saved(tmp_path) == {
        **{day: item for (path, day), item in expected(dataset, start, TODAY).items()
           if path == endpoints.SLEEP},
        "2026-03-12": None,
    }
    assert runs(tmp_path) == [("collector", "ok", None)]
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


def test_empty_records_do_not_make_backfill_repeat(history, tmp_path):
    # В каждом окне заготовка вместо пустой ночи
    original = history.data

    def data(path, query):
        status, headers, body = original(path, query)
        if path == endpoints.SLEEP:
            body = json.dumps([{"retro": True, "sleepNeed": {"baseline": 1}}, *json.loads(body)])
        return status, headers, body

    history.data = data
    assert cli.main(BACKFILL) == 0
    assert everything_saved(tmp_path) == expected(history.dataset, START, END)
    history.requests.clear()
    assert cli.main(BACKFILL) == 0
    assert history.requests == []


@pytest.mark.parametrize("day", [None, 1773273600000, "12.03.2026", "2026-W11-4"])
def test_night_without_date_is_a_note_and_others_are_saved(
    garmin, dataset, tmp_path, caplog, day
):
    known = nights(dataset, date(2026, 3, 6), TODAY - timedelta(days=1))
    lost = {"calendarDate": day, "sleepTimeSeconds": 98765, "note": "PRIVATE"}
    garmin.planned = [(200, {}, json.dumps([*known, lost]))]
    assert cli.main(["sync", "--days", "7"]) == 0
    # Дней без записи в базе нет: они не выданы за дни без данных
    assert saved(tmp_path) == {item["calendarDate"]: item for item in known}
    _, status, error = runs(tmp_path)[0]
    assert status == "ok"
    assert error.endswith("не записаны дни: 2026-03-10, 2026-03-11, 2026-03-12")
    assert "но без даты" in error and "note, sleepTimeSeconds" in error
    assert "98765" not in error + caplog.text and "PRIVATE" not in error + caplog.text


def test_two_records_for_one_day_are_not_guessed(garmin, dataset, tmp_path, capsys):
    known = nights(dataset, date(2026, 3, 6), TODAY)
    garmin.planned = [(200, {}, json.dumps([*known, known[-1]]))]
    assert cli.main(["sync", "--days", "7"]) == 0
    assert "2026-03-12" not in saved(tmp_path) and len(saved(tmp_path)) == 6
    note = "сон: две записи за 2026-03-12; не записаны дни: 2026-03-12"
    assert runs(tmp_path) == [("collector", "ok", note)]
    assert f"Замечание: {note}" in capsys.readouterr().err


def test_unclear_day_keeps_its_saved_night(garmin, dataset, tmp_path):
    assert cli.main(["sync"]) == 0
    before = everything_saved(tmp_path)
    known = nights(dataset, date(2026, 3, 10), TODAY)
    garmin.planned = [(200, {}, json.dumps([*known, known[-1]]))]
    assert cli.main(["sync"]) == 0
    assert everything_saved(tmp_path) == before


def test_answer_without_a_single_saved_day_is_an_error(garmin, dataset, tmp_path):
    known = nights(dataset, TODAY, TODAY)
    garmin.planned = [(200, {}, json.dumps(known * 2))]
    assert cli.main(["sync", "--days", "1"]) == 1
    assert saved(tmp_path) == {}
    assert runs(tmp_path)[0][1] == "error"


def test_note_does_not_hide_a_failure(garmin, dataset, tmp_path):
    known = nights(dataset, date(2026, 3, 10), TODAY)
    garmin.planned = [(200, {}, json.dumps([*known, known[-1]]))]
    garmin.planned_for = {HRV_PATH: [(403, {}, "")]}
    assert cli.main(["sync"]) == 1
    _, status, error = runs(tmp_path)[0]
    assert status == "error"
    assert "HRV: HTTP 403" in error and "две записи за 2026-03-12" in error


def test_backfill_with_unclear_day_is_ok_and_asks_again(history, dataset, tmp_path, capsys):
    known = nights(dataset, date(2026, 3, 18), END)
    history.planned = [(200, {}, json.dumps([*known, known[-5]]))]
    unclear = known[-5]["calendarDate"]
    assert cli.main(BACKFILL) == 0
    assert unclear not in saved(tmp_path) and len(everything_saved(tmp_path)) == 239
    assert f"не записаны дни: {unclear}" in capsys.readouterr().err
    assert runs(tmp_path)[0][:2] == ("collector_backfill", "ok")
    assert cli.main(BACKFILL) == 0
    assert everything_saved(tmp_path) == expected(dataset, START, END)


def test_lost_night_keeps_saved_data(garmin, dataset, tmp_path):
    assert cli.main(["sync"]) == 0
    before = everything_saved(tmp_path)
    garmin.planned = [(200, {}, '[{"sleepTimeSeconds": 60}]')]
    assert cli.main(["sync"]) == 1
    assert everything_saved(tmp_path) == before


def test_interrupted_run_is_closed_in_log(garmin, tmp_path, monkeypatch):
    def interrupt(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "sync_days", interrupt)
    assert cli.main(["sync"]) == 130
    assert runs(tmp_path) == [("collector", "error", "KeyboardInterrupt")]


def test_show_prints_saved_days(garmin, dataset, capsys):
    assert cli.main(["sync", "--days", "7", "--show"]) == 0
    out = capsys.readouterr().out
    metrics = {row["date"]: row for row in dataset.metrics}
    today, missing = metrics["2026-03-12"], metrics["2026-03-10"]
    started = dataset.raw[endpoints.SLEEP, TODAY]["sleepStartTimestampLocal"]
    seconds = today["sleep_seconds"]
    training = dataset.raw[endpoints.ACTIVITIES, TODAY][0]
    assert (
        f"2026-03-12  сон: {seconds // 3600} ч {seconds % 3600 // 60:02} мин"
        f"  начало: {started[:16].replace('T', ' ')}  оценка: {today['sleep_score']}"
        f"  HRV: {today['hrv_night_avg']}\n"
        f"            пульс покоя: {today['resting_hr']}  стресс: {today['stress_avg']}"
        f"  Body Battery: {today['body_battery_min']}..{today['body_battery_max']}"
        f"  шаги: {today['steps']}\n"
        f"            тренировка: bouldering  {training['startTimeLocal']}"
    ) in out
    assert "2026-03-10  сон: нет  начало: нет  оценка: нет  HRV: нет\n" in out
    assert f"пульс покоя: {missing['resting_hr']} " in out


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        (1774735200000, "2026-03-28 23:00"),  # до перевода часов: UTC+1
        (1774832400000, "2026-03-30 03:00"),  # после: UTC+2
        ("2026-03-28T22:00:00Z", "2026-03-28 23:00"),
        ("2026-03-28T22:00:00", "2026-03-28 23:00"),
        (None, "нет"),
    ],
)
def test_sleep_start_is_shown_in_berlin_time(value, shown):
    assert cli.local_clock(value) == shown


@pytest.mark.parametrize("scores", [None, {}, {"overall": None}, {"overall": {}}])
def test_show_without_score(garmin, capsys, scores):
    item = {"calendarDate": "2026-03-12", "sleepTimeSeconds": 3600, "sleepScores": scores}
    garmin.planned = [(200, {}, json.dumps([item]))]
    assert cli.main(["sync", "--days", "1", "--show"]) == 0
    assert "сон: 1 ч 00 мин  начало: нет  оценка: нет  " in capsys.readouterr().out


@pytest.mark.parametrize("days", ["0", "32", "-1", "x"])
def test_bad_days_are_rejected(garmin, days):
    with pytest.raises(SystemExit):
        cli.main(["sync", f"--days={days}"])
    assert garmin.requests == []


def test_key_and_token_never_leak(garmin, tmp_path, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    echo = f"ApiKey {KEY} Bearer {make_token(0)}"
    cli.main(["check"])
    cli.main(["sync", "--show"])
    for answer in [(401, {}, echo), (429, {}, echo), (500, {}, echo), (400, {}, echo), DROP,
                   (200, {}, echo)]:
        garmin.planned = [answer] * 5
        cli.main(["sync"])
        garmin.planned_token = [answer] * 5
        cli.main(["check"])
        garmin.planned_token = []
    output = capsys.readouterr()
    everything = output.out + output.err + caplog.text + "".join(
        path.read_bytes().decode("latin-1") for path in tmp_path.glob("garmin.db*")
    )
    assert "повтор через" in everything  # логи действительно попали в проверку
    assert garmin.tokens
    for secret in [KEY, "SIGNATURE", *garmin.tokens]:
        assert secret not in everything


def test_malformed_token_is_not_shown(garmin, tmp_path, capsys):
    # requests цитирует такой заголовок в тексте своей ошибки
    garmin.planned_token = [(200, {}, make_token(0) + "\nTAIL")]
    assert cli.main(["sync"]) == 1
    assert "InvalidHeader" in runs(tmp_path)[0][2]
    assert "SIGNATURE" not in capsys.readouterr().err + runs(tmp_path)[0][2]


def run_command(folder, *args, **env):
    """Команда отдельным процессом, как её запускает пользователь."""
    clean = {name: value for name, value in os.environ.items() if name != "GARMIN_PERSONAL_API_KEY"}
    return subprocess.run(
        [sys.executable, "-m", "collector", *args],
        cwd=folder, env={**clean, **env}, capture_output=True,
    )


def test_env_file_with_bom_is_read(garmin, tmp_path):
    (tmp_path / ".env").write_text(f"GARMIN_PERSONAL_API_KEY={KEY}\r\n", encoding="utf-8-sig")
    home = {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    result = run_command(tmp_path, "check", PYTHONIOENCODING="utf-8", **home)
    assert result.returncode == 0, result.stderr.decode()
    assert garmin.count(TOKEN_PATH) == 1


def test_env_file_in_other_encoding_is_explained(tmp_path):
    (tmp_path / ".env").write_text(f"GARMIN_PERSONAL_API_KEY={KEY}\n", encoding="utf-16")
    result = run_command(tmp_path, "check", PYTHONIOENCODING="utf-8")
    assert result.returncode == 1
    error = result.stderr.decode()
    assert "UTF-8" in error and "Traceback" not in error and KEY not in error


def test_old_windows_encoding_does_not_crash(garmin, tmp_path):
    home = {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    result = run_command(
        tmp_path, "check", GARMIN_PERSONAL_API_KEY=KEY, PYTHONIOENCODING="cp1252", **home
    )
    assert result.returncode == 0, result.stderr
    assert b"?" in result.stdout


def test_key_with_dollar_is_read_as_is(garmin, tmp_path, monkeypatch):
    # С подстановкой переменных "${HOME}" превратилось бы в путь
    key = "synthetic-${HOME}-$HOME-key"
    monkeypatch.setattr(sys.modules[__name__], "KEY", key)
    (tmp_path / ".env").write_text(f"GARMIN_PERSONAL_API_KEY={key}\n", encoding="utf-8")
    home = {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    result = run_command(tmp_path, "check", PYTHONIOENCODING="utf-8", **home)
    assert result.returncode == 0, result.stderr.decode()


@pytest.mark.parametrize(
    ("name", "content", "hint"),
    [
        (None, "", ".env нет"),
        (".env.txt", f"GARMIN_PERSONAL_API_KEY={KEY}\n", "переименуйте"),
        (".env", "DB_PATH=x.db\n", "строки GARMIN_PERSONAL_API_KEY=ключ в нём нет"),
        (".env", "GARMIN_PERSONAL_API_KEY=\n", "пусто"),
        (".env", f"GARMIN_PERSONAL_API_KEY={KEY}\nGARMIN_PERSONAL_API_KEY=\n", "последняя"),
    ],
)
def test_missing_key_is_explained(tmp_path, name, content, hint):
    if name:
        (tmp_path / name).write_text(content, encoding="utf-8")
    result = run_command(tmp_path, "check", PYTHONIOENCODING="utf-8")
    error = result.stderr.decode()
    assert result.returncode == 1
    assert hint in error and KEY not in error


def test_empty_variable_over_env_file_is_explained(tmp_path):
    (tmp_path / ".env").write_text(f"GARMIN_PERSONAL_API_KEY={KEY}\n", encoding="utf-8")
    result = run_command(tmp_path, "check", PYTHONIOENCODING="utf-8", GARMIN_PERSONAL_API_KEY="")
    error = result.stderr.decode()
    assert "перекрывает" in error and KEY not in error


def test_own_exe_path_in_arguments_is_ignored(tmp_path):
    path = r"C:\Users\Some User\garmin-assistant1\.venv\Scripts\collector.exe"
    result = run_command(tmp_path, path, "check", PYTHONIOENCODING="utf-8")
    error = result.stderr.decode()
    assert "invalid choice" not in error
    assert "GARMIN_PERSONAL_API_KEY не задан" in error


def test_one_broken_endpoint_does_not_stop_others(garmin, dataset, tmp_path):
    garmin.planned_for = {HRV_PATH: [(403, {}, "")]}
    assert cli.main(["sync"]) == 1
    wanted = expected(dataset, date(2026, 3, 10), TODAY)
    assert everything_saved(tmp_path) == {
        key: item for key, item in wanted.items() if key[0] != endpoints.HRV
    }
    assert runs(tmp_path) == [("collector", "error", "HRV: HTTP 403")]


def test_rate_limit_stops_all_requests(garmin, tmp_path):
    garmin.planned_for = {HRV_PATH: [(429, {"Retry-After": "3600"}, "")]}
    assert cli.main(["sync"]) == 1
    assert garmin.count(endpoints.SLEEP) == 1
    assert garmin.count(endpoints.ACTIVITIES) == garmin.count(endpoints.DAILY_SUMMARY) == 0


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (HRV_PATH, "[]"),
        (HRV_PATH, '{"hrvSummaries": {}}'),
        (endpoints.ACTIVITIES, ""),
        (endpoints.ACTIVITIES, "{}"),
        (endpoints.ACTIVITIES, '[{"activityId": 1}]'),
        (endpoints.ACTIVITIES, '[{"startTimeLocal": "2026-01-01 10:00:00"}]'),
        (endpoints.DAILY_SUMMARY, "[]"),
        (endpoints.DAILY_SUMMARY, '{"calendarDate": "2026-01-01"}'),
    ],
)
def test_unexpected_body_of_other_endpoints(garmin, tmp_path, path, body):
    garmin.planned_for = {path: [(200, {}, body)]}
    assert cli.main(["sync", "--days", "1"]) == 1
    assert len(everything_saved(tmp_path)) == len(endpoints.ALL) - 1


def test_deleted_activity_disappears(garmin, tmp_path):
    assert cli.main(["sync", "--days", "1"]) == 0
    assert saved(tmp_path, endpoints.ACTIVITIES)["2026-03-12"]
    garmin.planned_for = {endpoints.ACTIVITIES: [(200, {}, "[]")]}
    assert cli.main(["sync", "--days", "1"]) == 0
    assert saved(tmp_path, endpoints.ACTIVITIES) == {"2026-03-12": []}


def test_activities_are_read_page_by_page(garmin, tmp_path):
    items = [{"activityId": n, "startTimeLocal": "2026-03-12 10:00:00"} for n in range(150)]
    # Между страницами появилась новая тренировка: последняя первой страницы пришла снова
    garmin.planned_for = {
        endpoints.ACTIVITIES: [
            (200, {}, json.dumps(items[:99])), (200, {}, json.dumps(items[98:])),
        ]
    }
    assert cli.main(["sync", "--days", "1"]) == 0
    assert saved(tmp_path, endpoints.ACTIVITIES) == {"2026-03-12": items}
    starts = [query["start"] for _, path, query in garmin.requests if path == endpoints.ACTIVITIES]
    assert starts == [["0"], ["99"]]


@pytest.fixture
def history(garmin, monkeypatch):
    """Вся синтетика: 60 дней, три окна. Паузы между запросами не ждём."""
    monkeypatch.setattr(cli, "local_today", lambda: END)
    monkeypatch.setattr(sync, "local_today", lambda: END)
    garmin.backfill_pauses = []
    monkeypatch.setattr(
        cli, "backfill", lambda *args: backfill(*args, sleep=garmin.backfill_pauses.append)
    )
    return garmin


BACKFILL = ["backfill", "--from", START.isoformat()]


def test_backfill_loads_whole_history(history, dataset, tmp_path):
    assert cli.main(BACKFILL) == 0
    assert everything_saved(tmp_path) == expected(dataset, START, END)
    windows = [query for _, path, query in history.requests if path == endpoints.SLEEP]
    assert windows == [
        {"startDate": ["2026-03-18"], "endDate": ["2026-04-15"]},
        {"startDate": ["2026-02-18"], "endDate": ["2026-03-19"]},
        {"startDate": ["2026-02-14"], "endDate": ["2026-02-19"]},
    ]
    assert len(history.backfill_pauses) == len(history.requests) - 1  # кроме токена
    assert runs(tmp_path) == [("collector_backfill", "ok", None)]


def test_second_backfill_requests_nothing(history, tmp_path):
    assert cli.main(BACKFILL) == 0
    before, count = everything_saved(tmp_path), len(history.requests)
    assert cli.main(BACKFILL) == 0
    assert len(history.requests) == count
    assert everything_saved(tmp_path) == before


@pytest.mark.parametrize("failure", [(429, {"Retry-After": "3600"}, ""), DROP])
def test_interrupted_backfill_continues(history, dataset, tmp_path, capsys, failure):
    original, summaries = history.answer, []

    def fail_on_fortieth_summary(method, path, query, auth):
        if path == endpoints.DAILY_SUMMARY:
            summaries.append(query["calendarDate"][0])
            if len(summaries) >= 40:
                return failure
        return original(method, path, query, auth)

    history.answer = fail_on_fortieth_summary
    assert cli.main(BACKFILL) == 1
    assert "Повторите ту же команду" in capsys.readouterr().err
    assert len(saved(tmp_path, endpoints.DAILY_SUMMARY)) == 39
    assert runs(tmp_path)[0][:2] == ("collector_backfill", "error")

    history.answer = original
    history.requests.clear()
    assert cli.main(BACKFILL) == 0
    assert everything_saved(tmp_path) == expected(dataset, START, END)
    # Уже загруженное второй раз не запрашивали
    assert history.count(endpoints.DAILY_SUMMARY) == 60 - 39
    assert history.count(endpoints.SLEEP) == 1


def test_ctrl_c_during_backfill_continues(history, dataset, tmp_path, monkeypatch):
    calls = []

    def interrupt(seconds):
        calls.append(seconds)
        if len(calls) == 20:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli, "backfill", lambda *args: backfill(*args, sleep=interrupt))
    assert cli.main(BACKFILL) == 130
    assert 0 < len(everything_saved(tmp_path)) < 240
    assert cli.main(BACKFILL) == 0
    assert everything_saved(tmp_path) == expected(dataset, START, END)


def test_days_saved_too_early_are_requested_again(history, tmp_path, monkeypatch):
    # История загружена вечером 15 апреля: последние три дня ещё могут измениться
    monkeypatch.setattr(sync, "utc_now_iso", lambda: "2026-04-15T20:00:00Z")
    assert cli.main(BACKFILL) == 0
    history.requests.clear()
    assert cli.main(BACKFILL) == 0
    assert {query["calendarDate"][0] for _, path, query in history.requests
            if path == endpoints.DAILY_SUMMARY} == {"2026-04-13", "2026-04-14", "2026-04-15"}
    # И период просим только за них, а не всё окно
    assert [query for _, path, query in history.requests if path == endpoints.SLEEP] == [
        {"startDate": ["2026-04-12"], "endDate": ["2026-04-15"]}
    ]


def test_backfill_skips_one_bad_window(history, dataset, tmp_path):
    history.planned = [(200, {}, "<html>")]
    assert cli.main(BACKFILL) == 1
    assert len(everything_saved(tmp_path)) == 240 - 28
    assert cli.main(BACKFILL) == 0
    assert everything_saved(tmp_path) == expected(dataset, START, END)


def test_backfill_gives_up_when_garmin_is_down(history, tmp_path):
    down = [(500, {}, "")] * 99
    history.planned_for = {path: list(down) for path in
                           (endpoints.SLEEP, HRV_PATH, endpoints.ACTIVITIES)}
    assert cli.main(BACKFILL) == 1
    assert history.count(endpoints.DAILY_SUMMARY) == 0
    assert everything_saved(tmp_path) == {}


@pytest.mark.parametrize("start", ["2026-02-30", "15.02.2026", "2026-04-16"])
def test_bad_backfill_date_is_rejected(history, start):
    with pytest.raises(SystemExit):
        cli.main(["backfill", "--from", start])
    assert history.requests == []


@pytest.mark.parametrize("answer", [(401, {}, ""), (429, {}, ""), DROP])
def test_common_failure_stops_the_run(garmin, answer):
    garmin.planned = [answer] * 5
    assert cli.main(["sync"]) == 1
    assert {path for _, path, _ in garmin.requests} == {TOKEN_PATH, endpoints.SLEEP}


def test_broken_token_service_stops_the_run(garmin):
    garmin.planned_token = [(500, {}, "")] * 9
    assert cli.main(["sync"]) == 1
    assert len(garmin.requests) == 3


def test_only_errors_in_a_row_stop_the_run(garmin, tmp_path):
    refused = [(403, {}, "")]
    garmin.planned_for = {
        endpoints.SLEEP: list(refused), HRV_PATH: list(refused),
        endpoints.DAILY_SUMMARY: list(refused),
    }
    assert cli.main(["sync"]) == 1
    assert len(saved(tmp_path, endpoints.DAILY_SUMMARY)) == 2


INCOMPLETE = [
    (endpoints.DAILY_SUMMARY, "{}"),
    (endpoints.DAILY_SUMMARY, '{"message": "maintenance"}'),
    (endpoints.DAILY_SUMMARY, '{"calendarDate": null}'),
    (HRV_PATH, "{}"),
    (HRV_PATH, '{"message": "maintenance"}'),
]


@pytest.mark.parametrize(("path", "body"), INCOMPLETE)
def test_incomplete_answer_keeps_known_data(garmin, tmp_path, path, body):
    assert cli.main(["sync"]) == 0
    before = everything_saved(tmp_path)
    garmin.planned_for = {path: [(200, {}, body)]}
    assert cli.main(["sync"]) == 1
    assert everything_saved(tmp_path) == before
    assert [status for _, status, _ in runs(tmp_path)] == ["ok", "error"]


@pytest.mark.parametrize(("path", "body"), INCOMPLETE)
def test_incomplete_answer_is_requested_again(history, dataset, tmp_path, path, body):
    history.planned_for = {path: [(200, {}, body)]}
    assert cli.main(BACKFILL) == 1
    assert everything_saved(tmp_path) != expected(dataset, START, END)
    assert cli.main(BACKFILL) == 0
    assert everything_saved(tmp_path) == expected(dataset, START, END)


@pytest.mark.parametrize(
    "answer",
    [(204, {}, ""), (200, {}, '{"hrvSummaries": []}'), (200, {}, '{"hrvSummaries": null}')],
)
def test_real_absence_of_hrv_is_not_an_error(garmin, tmp_path, answer):
    garmin.planned_for = {HRV_PATH: [answer]}
    assert cli.main(["sync"]) == 0
    assert set(saved(tmp_path, endpoints.HRV).values()) == {None}


def test_summary_of_day_without_watch_is_not_an_error(garmin, tmp_path):
    empty = {"calendarDate": "2026-03-12", "totalSteps": None, "restingHeartRate": None}
    garmin.planned_for = {endpoints.DAILY_SUMMARY: [(200, {}, json.dumps(empty))]}
    assert cli.main(["sync", "--days", "1"]) == 0
    assert saved(tmp_path, endpoints.DAILY_SUMMARY) == {"2026-03-12": empty}


def test_days_are_saved_all_or_nothing(db):
    with pytest.raises(sqlite3.IntegrityError):
        sync.save_days(db, endpoints.SLEEP, "сон", {"2026-03-11": None, "не дата": None})
    assert db.execute("SELECT count(*) FROM raw_payloads").fetchone()[0] == 0


def shift_period(garmin, prefix, before, after):
    """Garmin отдаёт период со сдвинутыми границами."""
    original = garmin.data

    def data(path, query):
        if not path.startswith(prefix):
            return original(path, query)
        if path == endpoints.SLEEP:
            first, last = (date.fromisoformat(query[name]) for name in ("startDate", "endDate"))
        else:
            first, last = map(date.fromisoformat, path.removeprefix(HRV_PATH).split("/"))
        first, last = first + timedelta(days=before), last + timedelta(days=after)
        if path == endpoints.SLEEP:
            return original(path, {"startDate": str(first), "endDate": str(last)})
        return original(f"{HRV_PATH}{first}/{last}", query)

    garmin.data = data


@pytest.mark.parametrize("path", [endpoints.SLEEP, HRV_PATH])
@pytest.mark.parametrize(("before", "after"), [(1, 1), (-1, 0), (0, 1), (1, -1)])
def test_shifted_period_loses_no_nights(history, dataset, tmp_path, path, before, after):
    shift_period(history, path, before, after)
    if after < 0:  # сегодняшний день при таком сдвиге получить нельзя
        history.dataset = without_night(history.dataset, END)
    assert cli.main(BACKFILL) == 0
    assert everything_saved(tmp_path) == expected(history.dataset, START, END)


def test_period_shifted_back_loses_no_nights(history, tmp_path):
    shift_period(history, endpoints.SLEEP, -1, -1)
    assert cli.main(BACKFILL) == 0
    wanted = expected(history.dataset, START, END)
    # Сегодняшнюю ночь при таком сдвиге получить нельзя. В базе её нет, а не "нет данных"
    del wanted[endpoints.SLEEP, END.isoformat()]
    assert everything_saved(tmp_path) == wanted
    note = "сон: Garmin прислал другой период; не записаны дни: 2026-04-15"
    assert runs(tmp_path) == [("collector_backfill", "ok", note)]


def without_night(dataset, day):
    empty = {(endpoints.SLEEP, day): None, (endpoints.HRV, day): None}
    return replace(dataset, raw={**dataset.raw, **empty})


def test_big_shift_leaves_days_unknown(garmin, dataset, tmp_path):
    # Ответ на 4 дня раньше: про последние дни периода ничего не известно
    shift_period(garmin, endpoints.SLEEP, -4, -4)
    assert cli.main(["sync", "--days", "7"]) == 0
    assert saved(tmp_path) == {
        day: item for (path, day), item in expected(
            dataset, date(2026, 3, 6), date(2026, 3, 8)
        ).items() if path == endpoints.SLEEP
    }
    assert "другой период" in runs(tmp_path)[0][2]


def test_repeated_backfill_does_not_ask_for_absent_nights(history, tmp_path):
    # Лишний день в каждом ответе не заставляет спрашивать пустые ночи снова и снова
    shift_period(history, endpoints.SLEEP, -1, 0)
    history.dataset = without_night(history.dataset, date(2026, 3, 18))
    assert cli.main(BACKFILL) == 0
    assert saved(tmp_path)["2026-03-18"] is None
    history.requests.clear()
    assert cli.main(BACKFILL) == 0
    assert history.requests == []


@pytest.mark.parametrize(
    "fields",
    [
        {"sleepScores": {"overall": {"value": 98765}}},
        {"deepSleepSeconds": 98765},
        {"sleepStartTimestampGMT": 98765},
        {"averageSpO2Value": 98765, "retro": True},
        {"dailyNapDTOS": [{"note": 98765}]},
    ],
)
def test_any_sleep_field_counts_as_data(garmin, tmp_path, fields):
    garmin.planned = [(200, {}, json.dumps([fields]))]
    assert cli.main(["sync"]) == 1
    assert saved(tmp_path) == {}
    assert "запись с данными, но без даты" in runs(tmp_path)[0][2]


def test_hrv_without_date_is_an_error(garmin, tmp_path):
    body = {"hrvSummaries": [{"lastNightAvg": 98765}]}
    garmin.planned_for = {HRV_PATH: [(200, {}, json.dumps(body))]}
    assert cli.main(["sync"]) == 1
    assert saved(tmp_path, endpoints.HRV) == {}
    assert runs(tmp_path)[0][2].startswith("HRV: запись с данными, но без даты")


def test_strange_date_is_not_printed(garmin, tmp_path, caplog):
    garmin.planned = [(200, {}, '[{"calendarDate": "PRIVATE", "sleepTimeSeconds": 60}]')]
    assert cli.main(["sync"]) == 1
    assert "PRIVATE" not in runs(tmp_path)[0][2] + caplog.text


def test_foreign_item_in_list_saves_nothing(garmin, dataset, tmp_path):
    known = nights(dataset, date(2026, 3, 10), TODAY)
    garmin.planned = [(200, {}, json.dumps([*known, "PRIVATE"]))]
    assert cli.main(["sync"]) == 1
    assert saved(tmp_path) == {}
    assert runs(tmp_path)[0][2] == "сон: в списке str вместо объекта"
