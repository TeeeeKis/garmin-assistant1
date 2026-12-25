"""Команды analytics.

analytics run [--date YYYY-MM-DD]      посчитать и записать в readiness
analytics explain --date YYYY-MM-DD    показать расчёт, ничего не записывая
"""

import argparse
import re
import sqlite3
import sys
from contextlib import closing
from datetime import date
from pathlib import Path

from analytics.algorithm import evaluate
from analytics.config import ALGO_VERSION
from analytics.explain import explain
from analytics.service import load_metrics, run
from common.console import use_utf8_output
from common.db import connect, db_path


def _day(text: str) -> date:
    # fromisoformat принимает и 20260317, а контракт знает только YYYY-MM-DD
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
        raise argparse.ArgumentTypeError(f"нужна дата YYYY-MM-DD, получено: {text}")
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"такой даты нет: {text}") from None


def _explain(conn: sqlite3.Connection, day: date) -> str:
    result = evaluate(load_metrics(conn), day)
    row = conn.execute(
        "SELECT verdict, algo_version, computed_at FROM readiness WHERE date = ?",
        (day.isoformat(),),
    ).fetchone()
    if row is None:
        stored = "записи за этот день нет, запустите analytics run"
    else:
        stored = f"{row['verdict']} ({row['algo_version']}, {row['computed_at']})"
        if (row["verdict"], row["algo_version"]) != (result.verdict, ALGO_VERSION):
            stored += ". Отличается от расчёта выше, запустите analytics run"
    return explain(result, stored)


def main(argv: list[str] | None = None) -> int:
    use_utf8_output()
    parser = argparse.ArgumentParser(prog="analytics", description="Норма и вердикт дня")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, needs_date, text in (
        ("run", False, "посчитать и записать в readiness"),
        ("explain", True, "показать расчёт по шагам, ничего не записывая"),
    ):
        command = commands.add_parser(name, help=text, description=text)
        command.add_argument("--date", type=_day, required=needs_date, help="YYYY-MM-DD")
        command.add_argument("--db", type=Path, default=None, help="по умолчанию DB_PATH")
    args = parser.parse_args(argv)

    target = args.db or db_path()
    if not target.is_file():  # connect() молча создал бы пустую базу
        print(f"базы нет: {target}", file=sys.stderr)
        return 1
    try:
        with closing(connect(target)) as conn:
            if args.command == "explain":
                print(_explain(conn, args.date))
            else:
                total, written = run(conn, args.date)
                print(f"{target}: посчитано дней {total}, записано {written}")
    except sqlite3.Error as error:
        print(f"ошибка базы: {error}. Схему создаёт python -m common.migrate", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
