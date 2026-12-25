"""Бот против поддельного Telegram на локальном порту: настоящий HTTP, без внешней сети."""

import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from bot import texts
from bot.__main__ import RedactingFormatter, main
from bot.data import HRV, SLEEP
from bot.service import Service
from bot.telegram import NotDelivered, Telegram, TelegramError
from common.timeutil import LOCAL_TZ
from test_bot import DAY, add_readiness, metric

TOKEN = "123456:SYNTHETIC-token_for_tests_000000000"
OWNER, STRANGER = 1001, 2002
MORNING = datetime(2026, 3, 1, 7, 30, tzinfo=LOCAL_TZ)
ELEVEN = datetime(2026, 3, 1, 11, 0, tzinfo=LOCAL_TZ)


class FakeTelegram(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.updates = []
        self.sent = []  # что дошло до пользователя
        self.attempts = 0
        self.failures = []  # очередь сбоев для sendMessage
        self.odd_answers = []  # очередь странных ответов на getUpdates
        self.url = f"http://127.0.0.1:{self.server_port}"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, code, body):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        params = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        token, method = self.path.removeprefix("/bot").split("/")
        if token != TOKEN:
            self.answer(401, {"ok": False, "error_code": 401, "description": "Unauthorized"})
        elif method == "getUpdates":
            assert params["allowed_updates"] == ["message"]
            if self.server.odd_answers:
                self.answer(200, self.server.odd_answers.pop(0))
                return
            offset = params.get("offset", 0)
            found = [u for u in self.server.updates if u["update_id"] >= offset]
            if not found and params["timeout"]:
                time.sleep(0.05)
            self.answer(200, {"ok": True, "result": found})
        else:
            self.server.attempts += 1
            failure = self.server.failures.pop(0) if self.server.failures else None
            if failure == "drop":  # дошло, но ответ потерян
                self.server.sent.append((params["chat_id"], params["text"]))
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
            elif failure:
                self.answer(*failure)
            else:
                self.server.sent.append((params["chat_id"], params["text"]))
                self.answer(200, {"ok": True, "result": {}})


REFUSED = (400, {"ok": False, "error_code": 400, "description": "Bad Request"})
TOO_MANY = (429, {"ok": False, "error_code": 429, "parameters": {"retry_after": 7}})


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    server = FakeTelegram()
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def bot(db, fake):
    """Каждый вызов создаёт бота заново, как после перезапуска."""
    pauses = []

    def start(now=MORNING, url=None):
        service = Service(
            db, Telegram(TOKEN, url or fake.url), OWNER, now=lambda: now, sleep=pauses.append
        )
        service.pauses = pauses
        return service

    return start


def message(update_id, text, chat=OWNER, sent=MORNING):
    body = {"date": int(sent.timestamp()), "chat": {"id": chat}, "text": text}
    return {"update_id": update_id, "message": body}


def rows(db, table):
    return [dict(row) for row in db.execute(f"SELECT * FROM {table}")]


# Утренний отчёт


def test_report_once_a_day_even_after_restart(db, bot, fake):
    add_readiness(db, "go")
    service = bot()
    service.step()
    service.step()
    bot().step()
    bot(ELEVEN).step()
    assert [chat for chat, _ in fake.sent] == [OWNER]
    assert fake.sent[0][1].startswith("На полную\nСон: ")
    assert [(r["date"], r["kind"], r["status"]) for r in rows(db, "bot_messages")] == [
        ("2026-03-01", "report", "sent")
    ]


def test_next_day_gets_its_own_report(db, bot, fake):
    add_readiness(db, "go")
    add_readiness(db, "rest", DAY + timedelta(days=1))
    bot().step()
    bot(MORNING + timedelta(days=1)).step()
    assert [text.splitlines()[0] for _, text in fake.sent] == ["На полную", "Отдых"]


def test_no_message_before_night_data(db, bot, fake):
    bot().step()
    add_readiness(db, "no_data", **{SLEEP: metric(None), HRV: metric(None)})
    bot(ELEVEN - timedelta(seconds=1)).step()
    assert fake.sent == [] and rows(db, "bot_messages") == []


def test_one_notice_at_eleven_then_late_report(db, bot, fake):
    bot(ELEVEN).step()
    bot(ELEVEN + timedelta(hours=1)).step()
    assert fake.sent == [(OWNER, texts.NO_NIGHT_DATA)]
    add_readiness(db, "easy")
    bot(ELEVEN + timedelta(hours=2)).step()
    bot(ELEVEN + timedelta(hours=3)).step()
    assert [text.splitlines()[0] for _, text in fake.sent[1:]] == ["Легко"]


def test_no_notice_after_report(db, bot, fake):
    add_readiness(db, "go")
    bot().step()
    db.execute("DELETE FROM readiness")  # например, analytics пересчитывает день
    bot(ELEVEN).step()
    assert len(fake.sent) == 1


def test_lost_answer_does_not_cause_second_report(db, bot, fake):
    add_readiness(db, "go")
    fake.failures = ["drop"]
    bot().step()
    bot().step()
    bot(ELEVEN).step()
    assert len(fake.sent) == fake.attempts == 1
    assert rows(db, "bot_messages")[0]["status"] == "sending"


@pytest.mark.parametrize("answer", [(502, b"<html>"), (500, {"ok": False}), (403, b"proxy")])
def test_unclear_failure_is_not_repeated(db, bot, fake, answer):
    add_readiness(db, "go")
    fake.failures = [answer]
    bot().step()
    bot().step()
    assert fake.attempts == 1


def test_crash_while_sending_does_not_cause_second_report(db, bot, fake, monkeypatch):
    add_readiness(db, "go")

    def die(*args):
        raise SystemExit

    monkeypatch.setattr(Telegram, "send", die)
    with pytest.raises(SystemExit):
        bot().step()
    monkeypatch.undo()
    bot().step()
    assert fake.sent == []


@pytest.mark.parametrize("answer", [REFUSED, TOO_MANY])
def test_refused_report_is_retried_later(db, bot, fake, answer):
    add_readiness(db, "go")
    fake.failures = [answer]
    service = bot()
    service.step()
    assert rows(db, "bot_messages") == []
    service.step()
    assert fake.attempts == 1  # пауза ещё не прошла
    service._morning_after = 0
    service.step()
    assert len(fake.sent) == 1


def test_report_waits_for_network(db, bot, fake):
    add_readiness(db, "go")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed = f"http://127.0.0.1:{probe.getsockname()[1]}"
    offline = bot(url=closed)
    offline.step()
    offline.step()
    assert offline.pauses == [2, 4]
    assert rows(db, "bot_messages") == []
    bot().step()
    assert len(fake.sent) == 1


def test_unreadable_reasons_are_not_called_missing_data(db, bot, fake):
    db.execute(
        "INSERT INTO readiness VALUES ('2026-03-01', 'go', '{}', 'v9', '2026-03-01T06:00:00Z')"
    )
    bot().step()
    assert fake.sent == []
    bot(ELEVEN).step()
    assert fake.sent == [(OWNER, texts.BROKEN_REASONS)]


# Команды


def test_climb_is_saved_once(db, bot, fake):
    fake.updates = [message(10, "/climb V5 7 нависание")]
    service = bot()
    service.step()
    service.step()
    bot().step()  # после перезапуска Telegram отдаёт то же сообщение снова
    assert fake.sent == [(OWNER, "Записал за 01.03: V5, нагрузка 7 из 10.\nЗаметка: нависание")]
    entry, = rows(db, "journal")
    assert (entry["date"], entry["climb_grade"], entry["rpe"], entry["note"]) == (
        "2026-03-01", "V5", 7, "нависание",
    )


def test_climb_without_note_is_null_and_wrong_input_is_not_saved(db, bot, fake):
    fake.updates = [message(1, "/climb V5 7"), message(2, "/climb V5 11")]
    bot().step()
    entry, = rows(db, "journal")
    assert entry["note"] is None
    assert fake.sent[1][1].startswith("Не записал: ")


def test_climb_day_is_when_the_message_was_sent(db, bot, fake):
    # 23:30 UTC 28 февраля это уже 1 марта в Берлине. Бот включили только 3 марта.
    sent = datetime.fromisoformat("2026-02-28T23:30:00+00:00")
    fake.updates = [message(1, "/climb V5 7", sent=sent)]
    bot(MORNING + timedelta(days=2)).step()
    assert rows(db, "journal")[0]["date"] == "2026-03-01"
    assert fake.sent[0][1].startswith("Записал за 01.03")


def test_long_note_is_saved_whole_but_answer_is_short(db, bot, fake):
    note = "ы" * 4000
    fake.updates = [message(1, f"/climb V5 7 {note}")]
    bot().step()
    assert rows(db, "journal")[0]["note"] == note
    assert len(fake.sent[0][1]) < 300


def test_stranger_gets_nothing(db, bot, fake, caplog):
    fake.updates = [
        message(1, "/today", chat=STRANGER),
        message(2, "/climb V5 7 чужое", chat=STRANGER),
        message(3, "/status", chat=str(OWNER)),
        {"update_id": 4, "edited_message": message(4, "/today")["message"]},
        {"update_id": 5},
    ]
    service = bot()
    service.step()
    assert fake.attempts == 0
    assert rows(db, "journal") == [] and rows(db, "bot_updates") == []
    assert "чужое" not in caplog.text and str(STRANGER) not in caplog.text
    fake.updates.append(message(6, "/status"))
    service.step()
    assert fake.sent == [(OWNER, "Успешной синхронизации ещё не было.")]


def test_message_without_text_gets_help(db, bot, fake):
    photo = message(1, "")
    del photo["message"]["text"]
    fake.updates = [photo]
    bot().step()
    assert fake.sent == [(OWNER, texts.HELP)]


def test_answer_is_retried_only_when_surely_not_delivered(db, bot, fake):
    fake.failures = [TOO_MANY]
    fake.updates = [message(1, "/climb V5 7")]
    service = bot()
    service.step()
    assert service.pauses == [7] and len(fake.sent) == 1
    fake.failures = ["drop"]
    fake.updates.append(message(2, "/status"))
    service.step()
    assert len(fake.sent) == 2
    assert len(rows(db, "journal")) == 1


def test_database_error_is_told_and_bot_keeps_working(db, bot, fake):
    db.execute("ALTER TABLE journal RENAME TO hidden")
    fake.updates = [message(1, "/climb V5 7"), message(2, "/status")]
    bot().step()
    assert [text for _, text in fake.sent] == [
        texts.COMMAND_FAILED, "Успешной синхронизации ещё не было."
    ]
    # Неудачная команда не считается обработанной.
    assert [row["update_id"] for row in rows(db, "bot_updates")] == [2]


@pytest.mark.parametrize(
    "answer",
    [{"ok": True}, {"ok": True, "result": None}, {"ok": True, "result": [{}]}, [], {}],
)
def test_odd_answer_is_logged_and_polling_goes_on(db, bot, fake, caplog, answer):
    fake.odd_answers = [answer]
    fake.updates = [message(1, "/status")]
    service = bot()
    service.step()
    assert service.pauses == [2] and fake.sent == []
    assert "getUpdates: непонятный ответ" in caplog.text
    service.step()
    assert len(fake.sent) == 1


def test_report_answer_without_result_is_not_repeated(db, bot, fake):
    add_readiness(db, "go")
    fake.failures = [(200, {"ok": True})]
    bot().step()
    bot().step()
    assert fake.attempts == 1


# Токен


def test_errors_never_contain_token(fake):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed = f"http://127.0.0.1:{probe.getsockname()[1]}"
    cases = [
        (Telegram(TOKEN, closed), NotDelivered),
        (Telegram(TOKEN + "x", fake.url), NotDelivered),
        (Telegram(TOKEN + "\n", fake.url), TelegramError),  # http.client цитирует адрес в ошибке
    ]
    for client, expected in cases:
        with pytest.raises(expected) as caught:
            client.send(OWNER, "x")
        shown = logging.Formatter().formatException(
            (caught.type, caught.value, caught.tb)
        )
        assert TOKEN not in shown


def test_log_formatter_hides_token_in_traceback():
    try:
        raise ValueError(f"https://api.telegram.org/bot{TOKEN}/getMe")
    except ValueError:
        record = logging.LogRecord("x", 40, "f", 1, "адрес %s", (TOKEN,), sys.exc_info())
    text = RedactingFormatter(TOKEN).format(record)
    assert TOKEN not in text and "***" in text


@pytest.mark.parametrize(
    ("token", "chat", "name"),
    [("", "1", "TOKEN"), ("битый токен", "1", "TOKEN"), (TOKEN, "", "CHAT_ID"),
     (TOKEN, "@name", "CHAT_ID")],
)
def test_bad_config_is_named_but_not_shown(monkeypatch, tmp_path, token, chat, name):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", token)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", chat)
    with pytest.raises(SystemExit) as caught:
        main(["run", "--db", str(tmp_path / "x.db")])
    assert name in str(caught.value)
    assert not token or token not in str(caught.value)


def test_wrong_token_stops_the_bot(db, fake):
    with pytest.raises(SystemExit, match="не принял токен") as caught:
        Service(db, Telegram("1:wrong", fake.url), OWNER, now=lambda: MORNING).step()
    assert "1:wrong" not in str(caught.value)


# Процесс целиком

# В Windows нет мягкого SIGTERM: send_signal(SIGTERM) сразу убивает процесс.
WINDOWS = os.name == "nt"


def start_process(folder, fake, *args, **env):
    # Адрес API в самом боте не настраивается, поэтому подменяем его при запуске.
    code = (
        "import sys, bot.telegram as t; from bot.__main__ import entry;"
        f"t.Telegram.__init__.__defaults__ = ({fake.url!r},); sys.argv = ['bot', *{args!r}]; entry()"
    )
    names = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "DB_PATH")
    clean = {name: value for name, value in os.environ.items() if name not in names}
    return subprocess.Popen(
        [sys.executable, "-c", code], cwd=folder, encoding="utf-8",
        env={**clean, "PYTHONIOENCODING": "utf-8", **env},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )


def test_process_restarts_and_hides_token(tmp_path, fake):
    """bot run отдельным процессом: .env, команда, остановка, перезапуск, чистый лог."""
    fake.updates = [message(1, "/climb V5 7 процесс")]
    (tmp_path / ".env").write_text(
        f"TELEGRAM_BOT_TOKEN={TOKEN}\r\nTELEGRAM_CHAT_ID={OWNER}\r\nDB_PATH=run.db\r\n",
        encoding="utf-8-sig", newline="",  # так файл сохраняет Блокнот
    )
    logs = ""
    for _ in range(2):
        process = start_process(tmp_path, fake, "run")
        try:
            deadline = time.monotonic() + 20
            while not fake.sent and time.monotonic() < deadline:
                time.sleep(0.05)
            time.sleep(1)
            process.send_signal(signal.SIGTERM)
            logs += process.communicate(timeout=10)[0]
        finally:
            process.kill()
        assert WINDOWS or process.returncode == 0, logs
    assert (tmp_path / "run.db").is_file()
    answers = [text for _, text in fake.sent if text.startswith("Записал")]
    assert len(answers) == 1
    assert logs.count("бот запущен") == 2
    assert WINDOWS or logs.count("бот остановлен") == 2
    assert TOKEN not in logs and "процесс" not in logs


def test_environment_wins_over_env_file(tmp_path, fake):
    (tmp_path / ".env").write_text(
        f"TELEGRAM_BOT_TOKEN={TOKEN}\nTELEGRAM_CHAT_ID={OWNER}\n", encoding="utf-8"
    )
    process = start_process(tmp_path, fake, "run", TELEGRAM_CHAT_ID="не число")
    output = process.communicate(timeout=20)[0]
    assert process.returncode == 1 and "TELEGRAM_CHAT_ID" in output
    assert TOKEN not in output


def test_env_file_is_not_interpolated_and_other_encoding_is_explained(tmp_path, fake):
    (tmp_path / ".env").write_text(
        f"TELEGRAM_BOT_TOKEN={TOKEN}${{HOME}}\n", encoding="utf-8"
    )
    output = start_process(tmp_path, fake, "run").communicate(timeout=20)[0]
    assert "TELEGRAM_BOT_TOKEN не задан или записан с ошибкой" in output
    (tmp_path / ".env").write_text(f"TELEGRAM_BOT_TOKEN={TOKEN}\n", encoding="utf-16")
    output = start_process(tmp_path, fake, "run").communicate(timeout=20)[0]
    assert "не в UTF-8" in output and TOKEN not in output and "Traceback" not in output
