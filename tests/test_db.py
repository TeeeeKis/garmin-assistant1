import shutil
import sqlite3
import threading

import pytest

from common.db import connect, transaction
from common.migrate import migrate, migrations_dir

CONTRACT = {
    "raw_payloads": ["endpoint", "date_key", "payload_json", "fetched_at"],
    "daily_metrics": [
        "date", "sleep_seconds", "sleep_score", "hrv_night_avg", "resting_hr", "stress_avg",
        "body_battery_max", "body_battery_min", "steps", "updated_at",
    ],
    "activities": ["id", "start_local", "type", "duration_s", "avg_hr", "max_hr"],
    "journal": ["id", "date", "climb_grade", "rpe", "note", "created_at"],
    "readiness": ["date", "verdict", "reasons_json", "algo_version", "computed_at"],
    "sync_log": ["id", "service", "started_at", "finished_at", "status", "error"],
    # Миграция 0002
    "bot_messages": ["date", "kind", "status", "claimed_at", "sent_at"],
    "bot_updates": ["update_id", "processed_at"],
}
NOW = "2026-03-01T06:00:00Z"


def schema(conn):
    return conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY name").fetchall()


def test_tables_match_contract(db):
    tables = {
        row["name"]
        for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        if not row["name"].startswith("sqlite_")
    }
    assert tables == set(CONTRACT)
    for table, columns in CONTRACT.items():
        assert [r["name"] for r in db.execute(f"PRAGMA table_info({table})")] == columns


def test_primary_keys(db):
    def key(table):
        rows = [r for r in db.execute(f"PRAGMA table_info({table})") if r["pk"]]
        return [r["name"] for r in sorted(rows, key=lambda r: r["pk"])]

    assert key("raw_payloads") == ["endpoint", "date_key"]
    assert key("daily_metrics") == key("readiness") == ["date"]
    assert key("activities") == key("journal") == key("sync_log") == ["id"]


def test_migrate_twice_keeps_schema_and_data(tmp_path):
    path = tmp_path / "twice.db"
    conn = connect(path)
    assert migrate(conn) == [1, 2]
    conn.execute("INSERT INTO daily_metrics (date, updated_at) VALUES ('2026-03-01', ?)", (NOW,))
    before = [tuple(row) for row in schema(conn)]
    conn.close()

    conn = connect(path)
    assert migrate(conn) == []
    assert [tuple(row) for row in schema(conn)] == before
    assert conn.execute("SELECT count(*) FROM daily_metrics").fetchone()[0] == 1
    conn.close()


def test_parallel_migrate(tmp_path):
    path, results, errors = tmp_path / "parallel.db", [], []

    def run():
        try:
            conn = connect(path)
            results.append(migrate(conn))
            conn.close()
        except Exception as error:
            errors.append(error)

    threads = [threading.Thread(target=run) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    # Миграции могут достаться разным потокам, но каждая применяется ровно один раз.
    assert len(results) == 6
    assert sorted(number for applied in results for number in applied) == [1, 2]


def test_connect_waits_while_new_database_is_locked(tmp_path):
    """Без ожидания в connect() включение WAL падает с "database is locked"."""
    path = tmp_path / "busy.db"
    other = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    other.execute("BEGIN IMMEDIATE")
    other.execute("CREATE TABLE t (x)")
    release = threading.Timer(0.3, other.execute, ["COMMIT"])
    release.start()
    conn = connect(path)
    release.join()
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    conn.close()
    other.close()


def test_broken_migration_rolls_back(tmp_path):
    folder = tmp_path / "migrations"
    folder.mkdir()
    (folder / "0001_good.sql").write_text("CREATE TABLE a (x);\n")
    (folder / "0002_bad.sql").write_text("CREATE TABLE b (x);\nCREATE TABLE a (x);\n")
    conn = connect(tmp_path / "broken.db")
    with pytest.raises(sqlite3.OperationalError):
        migrate(conn, folder)
    assert [row["name"] for row in schema(conn)] == ["a"]
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    conn.close()


def test_database_newer_than_code_is_refused(db):
    db.execute("PRAGMA user_version = 99")
    with pytest.raises(RuntimeError):
        migrate(db)


def test_connection_settings(db):
    assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 10_000


def test_transaction_rolls_back(db):
    with pytest.raises(ZeroDivisionError):
        with transaction(db):
            db.execute("INSERT INTO journal (date, created_at) VALUES ('2026-03-01', ?)", (NOW,))
            1 / 0
    assert db.execute("SELECT count(*) FROM journal").fetchone()[0] == 0


def test_day_without_data_is_all_null(db):
    db.execute("INSERT INTO daily_metrics (date, updated_at) VALUES ('2026-03-01', ?)", (NOW,))
    row = dict(db.execute("SELECT * FROM daily_metrics").fetchone())
    assert {v for k, v in row.items() if k not in ("date", "updated_at")} == {None}


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("sleep_seconds", 0), ("hrv_night_avg", 0), ("resting_hr", 0), ("stress_avg", -1),
        ("body_battery_max", 101), ("body_battery_min", -1), ("sleep_score", 101),
        ("steps", -1), ("steps", "нет"),
    ],
)
def test_placeholders_are_rejected(db, column, value):
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(
            f"INSERT INTO daily_metrics (date, {column}, updated_at) VALUES ('2026-03-01', ?, ?)",
            (value, NOW),
        )


@pytest.mark.parametrize("day", ["2026-02-30", "01.03.2026", "2026-3-1", ""])
def test_bad_dates_are_rejected(db, day):
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO daily_metrics (date, updated_at) VALUES (?, ?)", (day, NOW))


def test_unknown_verdict_and_status_are_rejected(db):
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO readiness VALUES ('2026-03-01', 'maybe', '{}', 'v1', ?)", (NOW,))
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(
            "INSERT INTO sync_log (service, started_at, status) VALUES ('bot', ?, 'fine')", (NOW,)
        )


def test_upgrade_from_first_version_keeps_data(tmp_path):
    folder = tmp_path / "migrations"
    folder.mkdir()
    shutil.copy(migrations_dir() / "0001_init.sql", folder)
    conn = connect(tmp_path / "old.db")
    assert migrate(conn, folder) == [1]
    conn.execute("INSERT INTO journal (date, rpe, created_at) VALUES ('2026-03-01', 7, ?)", (NOW,))
    assert migrate(conn) == [2]
    assert conn.execute("SELECT rpe FROM journal").fetchone()[0] == 7
    conn.close()


def add_message(
    db, day="2026-03-01", kind="report", status="sending", claimed_at=NOW, sent_at=None
):
    db.execute(
        "INSERT INTO bot_messages VALUES (?, ?, ?, ?, ?)", (day, kind, status, claimed_at, sent_at)
    )


def test_bot_message_is_claimed_once_per_day_and_kind(db):
    add_message(db)
    add_message(db, kind="no_data")
    add_message(db, day="2026-03-02")
    later = "2026-03-01T09:30:00Z"  # перезапуск занимает строку уже в другое время
    with pytest.raises(sqlite3.IntegrityError):
        add_message(db, claimed_at=later)
    with pytest.raises(sqlite3.IntegrityError):
        add_message(db, status="sent", claimed_at=later, sent_at=later)
    db.execute("UPDATE bot_messages SET status = 'sent', sent_at = ? WHERE kind = 'report'", (NOW,))


@pytest.mark.parametrize(
    "fields",
    [
        {"kind": "other"}, {"status": "failed"}, {"day": "2026-02-30"},
        {"status": "sent"}, {"sent_at": NOW}, {"status": "sent", "sent_at": "вчера"},
    ],
)
def test_bad_bot_messages_are_rejected(db, fields):
    with pytest.raises(sqlite3.IntegrityError):
        add_message(db, **fields)


def test_repeated_update_rolls_back_journal(db):
    def climb():
        with transaction(db):
            add_climb(db, 7)
            db.execute("INSERT INTO bot_updates VALUES (1001, ?)", (NOW,))

    climb()
    with pytest.raises(sqlite3.IntegrityError):
        climb()
    assert db.execute("SELECT count(*) FROM journal").fetchone()[0] == 1


def add_climb(db, rpe):
    db.execute(
        "INSERT INTO journal (date, rpe, created_at) VALUES ('2026-03-01', ?, ?)", (rpe, NOW)
    )


@pytest.mark.parametrize("rpe", [0, 11, -1])
def test_rpe_outside_1_to_10_is_rejected(db, rpe):
    with pytest.raises(sqlite3.IntegrityError):
        add_climb(db, rpe)


@pytest.mark.parametrize("rpe", [1, 10, None])
def test_rpe_limits_and_null_are_accepted(db, rpe):
    add_climb(db, rpe)


def test_broken_json_can_be_stored_in_raw(db):
    db.execute("INSERT INTO raw_payloads VALUES ('/x', '2026-03-01', '{broken', ?)", (NOW,))
