"""Команды normalizer.

python -m normalizer run                 обработать сырые данные
python -m normalizer rebuild             пересобрать таблицы с нуля
python -m normalizer report --days 7     таблица метрик и доля пропусков
"""

import argparse
from datetime import date
from pathlib import Path

from common.console import use_utf8_output
from common.db import connect, db_path
from common.migrate import migrate
from normalizer.report import report
from normalizer.service import normalize


def _days(text: str) -> int:
    value = int(text)
    if not 1 <= value <= 3660:
        raise argparse.ArgumentTypeError("нужно число от 1 до 3660")
    return value


def main(argv: list[str] | None = None) -> None:
    use_utf8_output()
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", type=Path, default=None, help="по умолчанию DB_PATH")
    parser = argparse.ArgumentParser(prog="normalizer", description="Сырые данные -> метрики")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", parents=[common], help="обработать сырые данные")
    commands.add_parser("rebuild", parents=[common], help="пересобрать таблицы с нуля")
    show = commands.add_parser("report", parents=[common], help="таблица метрик по дням")
    show.add_argument("--days", type=_days, default=7)
    show.add_argument(
        "--end", type=date.fromisoformat, default=None,
        help="последний день, YYYY-MM-DD; по умолчанию последний в базе",
    )
    args = parser.parse_args(argv)

    target = args.db or db_path()
    if not target.exists():
        parser.exit(1, f"Базы нет: {target}\n")
    conn = connect(target)
    try:
        migrate(conn)
        if args.command == "report":
            print(report(conn, args.days, args.end))
            return
        result = normalize(conn, rebuild=args.command == "rebuild")
    finally:
        conn.close()
    print(f"{args.command}: дней {result.days}, тренировок {result.activities}")
    if result.warnings:
        print(f"Замечания (записаны в sync_log):\n{result.text()}")


if __name__ == "__main__":
    main()
