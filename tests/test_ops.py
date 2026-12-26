"""Расписание, бэкапы и предупреждения. Настоящие процессы и база, без сети и Docker."""

import json
import logging
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from bot.telegram import NotDelivered
from collector import __main__ as cli
from collector import sync
from common import endpoints
from common.db import connect
from common.migrate import migrate
from ops import backup, pipeline
from ops.__main__ import main, read_expiry, read_interval
from ops.backup import BackupError, list_backups, make_backup, restore
from ops.guard import Guard
from ops.pipeline import AlreadyRunning, Pipeline, chain_lock, oldest_gap
from test_collector import garmin  # noqa: F401 фикстура

TODAY = date(2026, 3, 20)
NOON = datetime(2026, 3, 20, 12, 0, tzinfo=UTC)  # 13:00 в Берлине
FAR = date(2027, 1, 1)
needs_flock = pytest.mark.skipif(sys.platform == "win32", reason="цепочка работает в Linux")


@pytest.fixture
def path(tmp_path, monkeypatch):
    path = tmp_path / "data" / "garmin.db"
    monkeypatch.setenv("DB_PATH", str(path))
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "backups"))
    return path


@pytest.fixture
def live(path):
    with closing(connect(path)) as conn:
        migrate(conn)
        yield conn


def add_run(conn, moment, status="ok", service="collector", error=None):
    text = moment.strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute(
        "INSERT INTO sync_log (service, started_at, finished_at, status, error)"
        " VALUES (?, ?, ?, ?, ?)", (service, text, text, status, error),
    )


def add_raw(conn, day="2026-03-19"):
    conn.execute(
        "INSERT INTO raw_payloads VALUES ('/x', ?, 'null', '2026-03-20T00:00:00Z')", (day,)
    )


# Цепочка


def fetch(conn, first, last, on, skip=()):
    """Как будто sync получил дни first..last в день on."""
    for n in range((last - first).days + 1):
        day = first + timedelta(days=n)
        for endpoint in endpoints.ALL:
            if (endpoint, day) not in skip:
                conn.execute(
                    "INSERT OR REPLACE INTO raw_payloads VALUES (?, ?, 'null', ?)",
                    (endpoint, day.isoformat(), f"{on}T10:00:00Z"),
                )


def ago(days):
    return TODAY - timedelta(days=days)


def test_no_gap_in_normal_work_and_empty_base(live):
    assert oldest_gap(live, TODAY) is None
    for n in range(20, -1, -1):  # каждый день sync за 3 дня
        fetch(live, ago(n + 2), ago(n), ago(n))
    assert oldest_gap(live, TODAY) is None


def test_gap_after_outage(live):
    for n in range(20, 9, -1):
        fetch(live, ago(n + 2), ago(n), ago(n))
    # Последние два дня до обрыва получены рано: Garmin мог дослать данные
    assert oldest_gap(live, TODAY) == ago(11)
    fetch(live, ago(2), TODAY, TODAY)  # сегодняшний успех пропуск не прячет
    assert oldest_gap(live, TODAY) == ago(11)
    fetch(live, ago(11), ago(3), TODAY)
    assert oldest_gap(live, TODAY) is None


def test_gap_in_one_endpoint_and_age_limit(live):
    fetch(live, ago(120), TODAY, TODAY + timedelta(days=5),
          skip={(endpoints.HRV, ago(7)), (endpoints.SLEEP, ago(100))})
    assert oldest_gap(live, TODAY) == ago(7)


@needs_flock
def test_failed_run_does_not_hide_gap(path, live, monkeypatch):
    """Неудачный запуск не считается успешным: пропуск ищется по данным."""
    monkeypatch.setattr(pipeline, "local_today", lambda: TODAY)
    fetch(live, ago(20), ago(10), ago(5))
    add_run(live, NOON, "error")
    steps = []
    chain = Pipeline(timedelta(hours=1), lambda step, lock: steps.append(step) or 0)
    assert chain.run_once()
    assert steps == [
        ["collector", "sync", "--days", "3"],
        ["collector", "backfill", "--from", ago(9).isoformat()],
        ["normalizer", "run"], ["analytics", "run"],
    ]


@needs_flock
def test_failed_catch_up_does_not_block_and_is_not_repeated_hourly(path, live, monkeypatch):
    monkeypatch.setattr(pipeline, "local_today", lambda: TODAY)
    fetch(live, ago(20), ago(10), ago(5))
    steps = []

    def run_step(step, lock):
        steps.append(step[1])
        if step[1] == "backfill":
            add_run(live, datetime.now(UTC), "error", service="collector_backfill")
            return 1
        return 0

    chain = Pipeline(timedelta(hours=1), run_step)
    assert chain.run_once() and chain.run_once()
    assert steps == ["sync", "backfill", "run", "run", "sync", "run", "run"]
    live.execute("DELETE FROM sync_log")
    add_run(live, datetime.now(UTC) - timedelta(hours=6), "error", service="collector_backfill")
    assert chain.run_once()
    assert steps[7:] == ["sync", "backfill", "run", "run"]


@needs_flock
@pytest.mark.parametrize("problem", ["две записи", "без даты"])
def test_one_bad_day_does_not_stop_new_days(garmin, live, monkeypatch, problem):  # noqa: F811
    """Настоящий collector, 30 дней подряд, в один из них Garmin всегда отвечает непонятно."""
    bad = date(2026, 3, 14)  # рядом нет дней без ночи
    normal = garmin.data

    def data(path, query):
        status, headers, body = normal(path, query)
        if path == endpoints.SLEEP and query["startDate"] <= str(bad) <= query["endDate"]:
            night = garmin.dataset.raw[endpoints.SLEEP, bad]
            night = {**night, "calendarDate": str(bad) if problem == "две записи" else None}
            others = [item for item in json.loads(body) if item["calendarDate"] != str(bad)]
            body = json.dumps([*others, night, night])
        return status, headers, body

    monkeypatch.setattr(garmin, "data", data)
    monkeypatch.setattr("collector.sync.real_sleep", lambda seconds: None)
    monkeypatch.setattr("collector.sync.backfill.__defaults__", (lambda seconds: None,))
    good = {}
    for n in range(30):
        today = date(2026, 3, 1) + timedelta(days=n)
        for module in (cli, sync, pipeline):
            monkeypatch.setattr(module, "local_today", lambda today=today: today)

        def run_step(step, lock):
            return cli.main(step[1:]) if step[0] == "collector" else 0

        good[today] = Pipeline(timedelta(hours=1), run_step).run_once()
    assert len(good) == 30 and all(good.values())  # ни одной остановки, даже в сам плохой день
    notes = live.execute(
        "SELECT count(*) FROM sync_log"
        " WHERE service = 'collector' AND status = 'ok' AND error LIKE 'сон:%'"
    ).fetchone()[0]
    assert notes == 4  # плохой день виден, пока он в запросе: три дня и день запаса
    saved = {row[0] for row in live.execute(
        "SELECT date_key FROM raw_payloads WHERE endpoint = ?", (endpoints.SLEEP,))}
    wanted = {str(date(2026, 3, 1) + timedelta(days=n)) for n in range(30)} - {str(bad)}
    assert wanted <= saved and str(bad) not in saved


@needs_flock
@pytest.mark.parametrize("broken", [None, "collector", "normalizer", "analytics"])
def test_next_step_only_after_success(path, broken):
    done = []

    def run_step(step, lock):
        done.append(step[0])
        return 1 if step[0] == broken else 0

    assert Pipeline(timedelta(hours=1), run_step).run_once() is (broken is None)
    order = ["collector", "normalizer", "analytics"]
    assert done == (order[:order.index(broken) + 1] if broken else order)


@needs_flock
def test_second_chain_is_refused(path):
    done = []
    with chain_lock():
        assert not Pipeline(timedelta(hours=1), lambda *args: done.append(args) or 0).run_once()
    assert done == []
    assert Pipeline(timedelta(hours=1), lambda *args: 0).run_once()


@needs_flock
def test_child_keeps_lock_after_parent_is_gone(path):
    with chain_lock() as lock:
        child = subprocess.Popen(
            [sys.executable, "-c", "input()"], stdin=subprocess.PIPE, pass_fds=(lock,)
        )
    try:
        with pytest.raises(AlreadyRunning), chain_lock():
            pass
    finally:
        child.communicate(b"\n")
    with chain_lock():
        pass


@needs_flock
def test_real_step_gives_exit_code_and_stops(path, monkeypatch, tmp_path):
    (tmp_path / "fails.py").write_text("raise SystemExit(3)")
    (tmp_path / "has_lock.py").write_text("import os, sys; os.fstat(int(sys.argv[1]))")
    (tmp_path / "hangs.py").write_text("import time; time.sleep(60)")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    chain = Pipeline(timedelta(hours=1))
    with chain_lock() as lock:
        assert chain._run_process(["fails"], lock) == 3
        assert chain._run_process(["has_lock", str(lock)], lock) == 0
        monkeypatch.setattr(pipeline, "STEP_TIMEOUT_S", 0)
        assert chain._run_process(["hangs"], lock) == 130


def test_schedule_survives_restart(live):
    add_run(live, NOON, "error")
    chain = Pipeline(timedelta(hours=1))
    chain._last_attempt = chain._previous_start()
    assert not chain.due(NOON + timedelta(minutes=59))
    assert chain.due(NOON + timedelta(minutes=60))
    assert chain.due(NOON - timedelta(minutes=1))  # часы перевели назад


@needs_flock
def test_restarted_schedule_waits_for_its_time(live, monkeypatch):
    done = []
    for minutes, expected in ((59, 0), (61, 1)):
        live.execute("DELETE FROM sync_log")
        add_run(live, datetime.now(UTC) - timedelta(minutes=minutes))
        chain = Pipeline(timedelta(hours=1), lambda step, lock: done.append(step) or 0)
        monkeypatch.setattr(pipeline.time, "sleep", chain.stop)
        chain.run_forever()
        assert len([step for step in done if step[1] == "sync"]) == expected


@needs_flock
def test_step_is_stopped_softly(path, monkeypatch, tmp_path):
    (tmp_path / "soft.py").write_text(
        "import sys, time\n"
        "try:\n    open(sys.argv[1] + '.up', 'w').close()\n    time.sleep(60)\n"
        "except KeyboardInterrupt:\n    open(sys.argv[1], 'w').close()\n"
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    closed = tmp_path / "closed"
    chain = Pipeline(timedelta(hours=1))
    real_wait = subprocess.Popen.wait

    def wait(process, timeout=None):
        while not (tmp_path / "closed.up").exists():
            time.sleep(0.01)
        chain.stop()
        return real_wait(process, timeout)

    monkeypatch.setattr(subprocess.Popen, "wait", wait)
    with chain_lock() as lock:
        assert chain._run_process(["soft", str(closed)], lock) == 130
    assert closed.exists()


def test_first_start_is_immediate(live):
    chain = Pipeline(timedelta(hours=1))
    assert chain._previous_start() is None
    assert chain.due(NOON)


# Бэкап


def test_backup_restores_with_same_rows(live, path, tmp_path, dataset):
    from common.synthetic import load_metrics, load_raw

    load_raw(live, dataset)
    load_metrics(live, dataset)
    target, counts = make_backup(path, tmp_path / "backups", TODAY)
    assert target.name == "garmin-2026-03-20.db"
    assert counts["daily_metrics"] == 60 and counts["raw_payloads"] == 240
    restored = tmp_path / "check.db"
    assert restore(target, restored) == counts
    with closing(sqlite3.connect(restored)) as made:
        assert made.execute("SELECT * FROM daily_metrics").fetchall() == [
            tuple(row) for row in live.execute("SELECT * FROM daily_metrics")
        ]
    assert not list(tmp_path.rglob("*.partial"))


@pytest.mark.skipif(sys.platform == "win32", reason="права POSIX")
def test_backup_is_private(live, path, tmp_path):
    target, _ = make_backup(path, tmp_path, TODAY)
    assert target.stat().st_mode & 0o077 == 0


def test_keeps_14_backups_and_foreign_files(live, path, tmp_path):
    (tmp_path / "check.db").write_text("моё")
    for n in range(16):
        make_backup(path, tmp_path, TODAY + timedelta(days=n))
    make_backup(path, tmp_path, TODAY + timedelta(days=15))  # повтор не добавляет копию
    names = [item.name for item in list_backups(tmp_path)]
    assert len(names) == 14
    assert names[0] == "garmin-2026-03-22.db" and names[-1] == "garmin-2026-04-04.db"
    assert (tmp_path / "check.db").exists()


def test_failed_backup_keeps_previous(live, path, tmp_path, monkeypatch):
    target, _ = make_backup(path, tmp_path, TODAY)
    before = target.read_bytes()
    counts = iter([{"journal": 1}, {"journal": 2}])
    monkeypatch.setattr(backup, "count_rows", lambda conn: next(counts))
    with pytest.raises(BackupError, match="не совпало"):
        make_backup(path, tmp_path, TODAY)
    assert target.read_bytes() == before
    assert not list(tmp_path.glob("*.partial"))


def test_backup_with_failed_integrity_check_is_refused(live, path, tmp_path):
    live.execute("PRAGMA ignore_check_constraints = ON")
    live.execute("INSERT INTO journal (date, rpe, created_at) VALUES ('2026-03-20', 99, 'x')")
    with pytest.raises(BackupError, match="повреждена"):
        make_backup(path, tmp_path, TODAY)
    assert list_backups(tmp_path) == []


def test_count_and_copy_see_one_snapshot(live, path, tmp_path, monkeypatch):
    real_count = backup.count_rows
    calls = []

    def count(conn):
        found = real_count(conn)
        if not calls:
            add_raw(live)  # другой сервис пишет между подсчётом и копией
        calls.append(found)
        return found

    monkeypatch.setattr(backup, "count_rows", count)
    _, counts = make_backup(path, tmp_path, TODAY)
    assert counts["raw_payloads"] == 0


def test_restore_refuses_bad_sources(live, path, tmp_path):
    good, _ = make_backup(path, tmp_path, TODAY)
    broken = tmp_path / "broken.db"
    broken.write_text("это не база " * 500, encoding="utf-8")
    newer = tmp_path / "newer.db"
    restore(good, newer)
    with closing(sqlite3.connect(newer)) as conn:
        conn.execute("PRAGMA user_version = 99")
    for source in (broken, newer, tmp_path / "нет.db"):
        with pytest.raises(BackupError):
            restore(source, tmp_path / "out.db")
    with pytest.raises(BackupError, match="--replace"):
        restore(good, path)
    assert not (tmp_path / "out.db").exists()


def test_replace_keeps_old_database_with_wal(path, tmp_path):
    with closing(connect(path)) as conn:
        migrate(conn)
        add_raw(conn, "2026-03-18")
        good, _ = make_backup(path, tmp_path, TODAY)
        add_raw(conn, "2026-03-19")
        assert path.with_name("garmin.db-wal").exists()
        restore(good, path, replace=True)
    old = [item for item in path.parent.iterdir() if ".before-" in item.name]
    main_file = next(item for item in old if item.name.endswith("Z"))
    for file, rows in ((path, 1), (main_file, 2)):
        with closing(sqlite3.connect(file)) as conn:
            assert conn.execute("SELECT count(*) FROM raw_payloads").fetchone()[0] == rows


@needs_flock
def test_replace_is_refused_while_chain_works(live, path, tmp_path, capsys):
    make_backup(path, tmp_path / "backups", TODAY)
    with chain_lock():
        assert main(["restore", "latest", "--to", str(path), "--replace"]) == 1
    assert "docker compose stop" in capsys.readouterr().err


@needs_flock
def test_replace_is_refused_while_bot_works(live, path, tmp_path, capsys):
    make_backup(path, tmp_path / "backups", TODAY)
    restore_live = ["restore", "latest", "--to", str(path), "--replace"]
    # Вместо бота любая команда: отметку держит сам процесс
    held = subprocess.Popen(
        [sys.executable, "-m", "ops", "hold", sys.executable, "-c", "print('up', flush=True); input()"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )
    try:
        assert held.stdout.readline().strip() == b"up"
        assert main(restore_live) == 1
        assert "docker compose stop" in capsys.readouterr().err
    finally:
        held.communicate(b"\n")
    assert main(restore_live) == 0


def test_cli_backup_and_restore(live, path, tmp_path, capsys):
    assert main(["restore", "latest", "--to", str(tmp_path / "r.db")]) == 1
    assert main(["backup"]) == 0
    assert main(["restore", "latest", "--to", str(tmp_path / "r.db")]) == 0
    assert "число строк совпало" in capsys.readouterr().out


# Сторож


class FakeTelegram:
    def __init__(self):
        self.sent, self.fail = [], False

    def send(self, chat_id, text):
        if self.fail:
            raise NotDelivered("sendMessage: нет связи (gaierror)")
        self.sent.append(text)


class World:
    def __init__(self, conn, path, tmp_path, expires=FAR):
        self.conn, self.path, self.backups = conn, path, tmp_path / "backups"
        self.expires = expires
        self.telegram = FakeTelegram()
        self.now = NOON
        self.restart()

    def restart(self):
        self.guard = Guard(
            self.conn, self.path, self.backups, self.telegram, 1, self.expires, lambda: self.now
        )

    def after(self, **delta):
        self.now += timedelta(**delta)
        self.guard.step()
        return self.telegram.sent


@pytest.fixture
def world(live, path, tmp_path):
    return World(live, path, tmp_path)


def test_alert_only_after_24_hours(world):
    add_run(world.conn, NOON)
    assert world.after(hours=23, minutes=59) == []
    assert len(world.after(minutes=1)) == 1
    assert "20.03 в 13:00" in world.telegram.sent[0]


def test_alert_repeats_daily_but_not_after_restart(world):
    add_run(world.conn, NOON)
    world.after(hours=24)
    world.restart()
    assert len(world.after(hours=1)) == 1
    assert len(world.after(hours=22, minutes=59)) == 1
    assert len(world.after(minutes=2)) == 2


def test_new_outage_alerts_again(world):
    add_run(world.conn, NOON)
    world.after(hours=24)
    add_run(world.conn, NOON + timedelta(hours=25))
    assert len(world.after(hours=24)) == 1
    assert len(world.after(hours=1)) == 2


def test_alert_gives_reason_and_ignores_other_services(world):
    add_run(world.conn, NOON)
    add_run(world.conn, NOON + timedelta(hours=20), service="collector_backfill")
    add_run(world.conn, NOON + timedelta(hours=21), "error", error="Garmin отклонил ключ")
    assert "Последняя ошибка: Garmin отклонил ключ" in world.after(hours=24)[0]


def test_alert_when_sync_never_succeeded(world):
    assert world.after(hours=23) == []
    assert "Успешных пока не было" in world.after(hours=1)[0]


def test_after_host_start_chain_gets_time_to_catch_up(world):
    add_run(world.conn, NOON - timedelta(days=3))
    assert world.after(minutes=14) == []
    assert len(world.after(minutes=1)) == 1


def test_unsent_alert_is_retried(world):
    add_run(world.conn, NOON)
    world.telegram.fail = True
    assert world.after(hours=24) == []
    world.telegram.fail = False
    assert world.after(minutes=9) == []
    assert len(world.after(minutes=1)) == 1


def test_key_reminder_7_days_before_once(live, path, tmp_path):
    world = World(live, path, tmp_path, expires=TODAY + timedelta(days=8))
    add_run(live, NOON + timedelta(days=20))  # синхронизация здесь ни при чём
    assert world.after(hours=1) == []
    world.now = datetime(2026, 3, 21, 7, 59, tzinfo=UTC)  # 08:59 в Берлине
    assert world.after() == []
    assert "28.03.2026, осталось дней: 7" in world.after(minutes=1)[0]
    world.restart()
    assert len(world.after(days=1)) == 1
    world.expires = date(2026, 3, 25)  # новый ключ, новая дата
    world.restart()
    assert len(world.after(minutes=1)) == 2


def test_key_reminder_when_host_was_off(live, path, tmp_path):
    world = World(live, path, tmp_path, expires=TODAY - timedelta(days=1))
    assert "истёк 19.03.2026" in world.after()[0]


def test_daily_backup_schedule(world):
    add_run(world.conn, NOON + timedelta(days=30))
    world.after()
    assert list_backups(world.backups) == []  # пустую базу не копируем
    add_raw(world.conn)
    world.after(minutes=1)
    assert [item.name for item in list_backups(world.backups)] == ["garmin-2026-03-20.db"]
    world.now = datetime(2026, 3, 21, 2, 29, tzinfo=UTC)
    world.after()
    assert len(list_backups(world.backups)) == 1
    world.after(minutes=1)
    assert len(list_backups(world.backups)) == 2
    world.after(hours=1)
    rows = world.conn.execute("SELECT status FROM sync_log WHERE service = 'backup'").fetchall()
    assert [row["status"] for row in rows] == ["ok", "ok"]


def test_failed_backup_does_not_block_alerts(world, monkeypatch):
    add_raw(world.conn)
    add_run(world.conn, NOON - timedelta(days=2))
    monkeypatch.setattr("ops.guard.make_backup", lambda *args: (_ for _ in ()).throw(OSError(28, "нет места")))
    assert len(world.after(hours=1)) == 1
    world.after(minutes=1)  # повтор не каждую минуту
    rows = world.conn.execute("SELECT status FROM sync_log WHERE service = 'backup'").fetchall()
    assert [row["status"] for row in rows] == ["error"]


# Настройки


def test_settings(monkeypatch):
    monkeypatch.delenv("SYNC_EVERY_HOURS", raising=False)
    assert read_interval() == timedelta(hours=4)
    root = Path(__file__).resolve().parents[1]  # то же значение и там, где его видит человек
    assert "SYNC_EVERY_HOURS=4\n" in (root / ".env.example").read_text(encoding="utf-8")
    assert "${SYNC_EVERY_HOURS:-4}" in (root / "compose.yml").read_text(encoding="utf-8")
    for text in ("0", "13", "1.5", "час"):
        monkeypatch.setenv("SYNC_EVERY_HOURS", text)
        with pytest.raises(SystemExit):
            read_interval()
    for text in ("", "31.12.2026"):
        monkeypatch.setenv("GARMIN_KEY_EXPIRES_ON", text)
        with pytest.raises(SystemExit, match="YYYY-MM-DD"):
            read_expiry()


def test_guard_log_hides_token(live, path, monkeypatch, capsys):
    token = "123456:SYNTHETIC-token"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", token)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    monkeypatch.setenv("GARMIN_KEY_EXPIRES_ON", "2099-01-01")
    root = logging.getLogger()
    before = root.handlers[:]
    root.handlers = []
    monkeypatch.setattr(Guard, "run_forever", lambda self: logging.error("адрес bot%s", token))
    monkeypatch.setattr("ops.__main__.on_stop", lambda stop: None)
    try:
        assert main(["guard"]) == 0
    finally:
        root.handlers = before
    logged = capsys.readouterr().err
    assert "адрес bot***" in logged and token not in logged
