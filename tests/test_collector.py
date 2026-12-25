"""Сборщик против поддельного Garmin: настоящий HTTP-сервер на 127.0.0.1."""

import base64
import json
import logging
import os
import subprocess
import sys
import threading
import time
from datetime import UTC, date, datetime, timedelta
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from collector import __main__ as cli
from collector.api import ApiError, GarminApi
from collector.sync import split_by_day
from common import endpoints
from common.db import connect
from common.synthetic import MISSING_NIGHTS, api_response

KEY = "synthetic-key-DO-NOT-LEAK"
TODAY = date(2026, 3, 12)  # в последних 7 днях две пропущенные ночи: 03-10 и 03-11
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
DROP = "обрыв"


def make_token(number):
    claims = json.dumps({"exp": int(time.time()) + 86400, "n": number}).encode()
    return f"head.{base64.urlsafe_b64encode(claims).decode().rstrip('=')}.SIGNATURE{number}"


class FakeGarmin:
    """Без заданных ответов отдаёт синтетический сон. planned и planned_token: очередь
    ответов (статус, заголовки, тело) или DROP, которые уйдут раньше обычных."""

    def __init__(self, dataset):
        self.dataset = dataset
        self.planned = []
        self.planned_token = []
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
        if self.planned:
            return self.planned.pop(0)
        if not self.tokens or auth != f"Bearer {self.tokens[-1]}":
            return 401, {}, f"bad token: {auth}"
        assert path == endpoints.SLEEP
        start, end = (date.fromisoformat(query[name][0]) for name in ("startDate", "endDate"))
        return 200, {}, json.dumps(api_response(self.dataset, endpoints.SLEEP, start, end))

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


def saved(tmp_path):
    rows = query(tmp_path, "SELECT endpoint, date_key, payload_json FROM raw_payloads")
    assert {endpoint for endpoint, _, _ in rows} <= {endpoints.SLEEP}
    return {day: json.loads(payload) for _, day, payload in rows}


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


def test_seven_days_of_sleep_are_saved_unchanged(garmin, dataset, tmp_path):
    assert cli.main(["sync", "--days", "7"]) == 0
    days = [TODAY - timedelta(days=n) for n in range(7)]
    assert saved(tmp_path) == {
        day.isoformat(): dataset.raw[endpoints.SLEEP, day] for day in days
    }
    assert saved(tmp_path)[MISSING_NIGHTS[1].isoformat()] is None
    assert garmin.requests[-1][2] == {"startDate": ["2026-03-06"], "endDate": ["2026-03-12"]}
    assert runs(tmp_path) == [("collector", "ok", None)]


def test_default_is_three_days(garmin, tmp_path):
    assert cli.main(["sync"]) == 0
    assert sorted(saved(tmp_path)) == ["2026-03-10", "2026-03-11", "2026-03-12"]


def test_second_sync_adds_no_rows_and_reuses_token(garmin, tmp_path):
    assert cli.main(["sync"]) == 0
    before = saved(tmp_path)
    assert cli.main(["sync"]) == 0
    assert saved(tmp_path) == before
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


def test_two_records_for_one_day_are_not_guessed():
    item = {"calendarDate": "2026-03-12"}
    with pytest.raises(ApiError, match="две записи"):
        split_by_day([item, item], TODAY, TODAY)


def test_interrupted_run_is_closed_in_log(garmin, tmp_path, monkeypatch):
    def interrupt(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "sync_sleep", interrupt)
    with pytest.raises(KeyboardInterrupt):
        cli.main(["sync"])
    assert runs(tmp_path) == [("collector", "error", "KeyboardInterrupt")]


def test_show_prints_saved_nights(garmin, dataset, capsys):
    assert cli.main(["sync", "--days", "7", "--show"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 7
    assert out[4] == "2026-03-10  нет данных"
    night = dataset.raw[endpoints.SLEEP, TODAY]
    started = night["sleepStartTimestampLocal"][:16].replace("T", " ")
    assert f"начало: {started}  " in out[6]
    assert out[6].endswith(f"оценка: {night['sleepScores']['overall']['value']}")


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
    assert capsys.readouterr().out.endswith("сон: 1 ч 00 мин  начало: нет  оценка: нет\n")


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
