"""Чтение daily_metrics и запись readiness."""

import json
import sqlite3
from datetime import date

from analytics.algorithm import Metrics, evaluate, reasons
from analytics.config import ALGO_VERSION, CONFIG
from common.db import transaction
from common.timeutil import local_today, utc_now_iso

SERVICE = "analytics"


def load_metrics(conn: sqlite3.Connection) -> Metrics:
    columns = list(CONFIG.rules)
    rows = conn.execute(f"SELECT date, {', '.join(columns)} FROM daily_metrics")
    return {
        date.fromisoformat(row["date"]): {name: row[name] for name in columns} for row in rows
    }


def _save(conn: sqlite3.Connection, metrics: Metrics, day: date) -> bool:
    """Записать вердикт. False, если такой же уже лежит: computed_at не трогаем."""
    result = evaluate(metrics, day)
    cursor = conn.execute(
        """
        INSERT INTO readiness (date, verdict, reasons_json, algo_version, computed_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (date) DO UPDATE SET
            verdict = excluded.verdict, reasons_json = excluded.reasons_json,
            algo_version = excluded.algo_version, computed_at = excluded.computed_at
        WHERE (verdict, reasons_json, algo_version)
            IS NOT (excluded.verdict, excluded.reasons_json, excluded.algo_version)
        """,
        (
            day.isoformat(), result.verdict,
            json.dumps(reasons(result), ensure_ascii=False), ALGO_VERSION, utc_now_iso(),
        ),
    )
    return cursor.rowcount > 0


def run(conn: sqlite3.Connection, day: date | None = None) -> tuple[int, int]:
    """Пересчитать readiness. Возвращает (сколько дней посчитано, сколько записано).

    Без day считаются все дни из daily_metrics и readiness и сегодняшний: Garmin
    досылает данные задним числом, и они меняют норму следующих 30 дней.
    """
    log_id = conn.execute(
        "INSERT INTO sync_log (service, started_at, status) VALUES (?, ?, 'running')",
        (SERVICE, utc_now_iso()),
    ).lastrowid
    try:
        # Чтение и запись под одной блокировкой: normalizer не вклинится между ними.
        with transaction(conn):
            metrics = load_metrics(conn)
            if day is not None:
                days = {day}
            else:
                stored = conn.execute("SELECT date FROM readiness")
                days = {date.fromisoformat(row["date"]) for row in stored}
                days |= {*metrics, local_today()}
            written = sum(_save(conn, metrics, item) for item in sorted(days))
            conn.execute(
                "UPDATE sync_log SET status = 'ok', finished_at = ? WHERE id = ?",
                (utc_now_iso(), log_id),
            )
    except Exception as error:
        conn.execute(
            "UPDATE sync_log SET status = 'error', finished_at = ?, error = ? WHERE id = ?",
            (utc_now_iso(), f"{type(error).__name__}: {error}", log_id),
        )
        raise
    return len(days), written
