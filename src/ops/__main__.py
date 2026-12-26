"""Команды эксплуатации.

ops pipeline                       цепочка по расписанию (SYNC_EVERY_HOURS, по умолчанию 4)
ops pipeline --once                одна цепочка сейчас
ops guard                          ежедневный бэкап и предупреждения в Telegram
ops backup                         бэкап сейчас
ops hold КОМАНДА                   запустить сервис с отметкой «база занята»
ops restore ФАЙЛ|latest --to ФАЙЛ  восстановить и сверить число строк
"""

import argparse
import logging
import os
import signal
import sys
from collections.abc import Callable
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

from bot.__main__ import RedactingFormatter, read_config
from bot.telegram import Telegram
from common.console import use_utf8_output
from common.db import connect, db_path
from common.migrate import migrate
from common.timeutil import local_today
from ops import backup
from ops.guard import Guard
from ops.pipeline import Busy, Pipeline, database_free, database_in_use, hold

INTERVAL_NAME = "SYNC_EVERY_HOURS"
DEFAULT_HOURS = "4"  # 36 запросов к Garmin в сутки, лимит он не публикует
EXPIRES_NAME = "GARMIN_KEY_EXPIRES_ON"


def read_interval() -> timedelta:
    text = os.environ.get(INTERVAL_NAME, "").strip() or DEFAULT_HOURS
    if not text.isdecimal() or not 1 <= int(text) <= 12:
        raise SystemExit(f"{INTERVAL_NAME}: нужно целое число часов от 1 до 12")
    return timedelta(hours=int(text))


def read_expiry() -> date:
    try:
        return date.fromisoformat(os.environ.get(EXPIRES_NAME, "").strip())
    except ValueError:
        raise SystemExit(f"{EXPIRES_NAME}: нужна дата в виде YYYY-MM-DD") from None


def on_stop(stop: Callable[..., None]) -> None:
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)


def run_guard() -> None:
    token, chat_id = read_config()
    expires = read_expiry()
    for handler in logging.getLogger().handlers:
        handler.setFormatter(RedactingFormatter(token))
    with closing(connect()) as conn:
        migrate(conn)
        guard = Guard(conn, db_path(), backup.backup_dir(), Telegram(token), chat_id, expires)
        on_stop(guard.stop)
        guard.run_forever()


def run_restore(source: str, target: Path, replace: bool) -> None:
    if source == "latest":
        found = backup.list_backups(backup.backup_dir())
        if not found:
            raise backup.BackupError(f"бэкапов нет в {backup.backup_dir()}")
        path = found[-1]
    else:
        path = Path(source)
    if replace:
        try:
            with database_free():
                counts = backup.restore(path, target, replace)
        except Busy:
            raise backup.BackupError(
                "с базой работают бот, цепочка или сторож. Сначала: docker compose stop"
            ) from None
    else:
        counts = backup.restore(path, target)
    print(f"{path} -> {target}")
    for table, count in counts.items():
        print(f"  {table}: {count}")
    print("Целостность проверена, число строк совпало с бэкапом.")


def main(argv: list[str] | None = None) -> int:
    use_utf8_output()
    parser = argparse.ArgumentParser(prog="ops", description="Расписание, бэкапы, предупреждения")
    commands = parser.add_subparsers(dest="command", required=True)
    pipeline_parser = commands.add_parser("pipeline", help="цепочка по расписанию")
    pipeline_parser.add_argument("--once", action="store_true", help="один раз и выйти")
    commands.add_parser("guard", help="бэкап и предупреждения")
    commands.add_parser("backup", help="бэкап сейчас")
    hold_parser = commands.add_parser("hold", help="запустить сервис с отметкой о работе")
    hold_parser.add_argument("service", nargs=argparse.REMAINDER, help="команда")
    restore_parser = commands.add_parser("restore", help="восстановить из бэкапа")
    restore_parser.add_argument("source", help="файл бэкапа или latest")
    restore_parser.add_argument("--to", type=Path, required=True, help="куда")
    restore_parser.add_argument("--replace", action="store_true", help="заменить базу")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    try:
        if args.command == "pipeline":
            pipeline = Pipeline(read_interval())
            on_stop(pipeline.stop)
            if args.once:
                return 0 if pipeline.run_once() else 1
            with database_in_use():
                pipeline.run_forever()
        elif args.command == "guard":
            with database_in_use():
                run_guard()
        elif args.command == "hold":
            if not args.service:
                parser.error("нужна команда")
            hold(args.service)
        elif args.command == "backup":
            path, counts = backup.make_backup(db_path(), backup.backup_dir(), local_today())
            print(f"{path}: строк {sum(counts.values())}, копия проверена")
        else:
            run_restore(args.source, args.to, args.replace)
    except Busy:
        print("Ошибка: идёт замена базы, запуск невозможен", file=sys.stderr)
        return 1
    except (backup.BackupError, OSError) as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
