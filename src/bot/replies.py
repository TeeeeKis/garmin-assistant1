"""Что ответить. Сам модуль ничего не отправляет и не пишет в базу."""

import sqlite3
from collections.abc import Callable
from datetime import date, datetime

from bot import data, texts
from bot.climb import Climb, ClimbError, parse_climb


def morning(conn: sqlite3.Connection, now: datetime) -> str:
    """Отчёт, а если данных за ночь нет, то сообщение, которое уйдёт в 11:00."""
    readiness = data.load_readiness(conn, now.date())
    if readiness is None or not readiness.has_night:
        return texts.NO_NIGHT_DATA
    return texts.report(readiness)


def reply(
    conn: sqlite3.Connection,
    message: str,
    now: datetime,
    save_climb: Callable[[Climb], None] = lambda climb: None,
    climb_day: date | None = None,
) -> str:
    """Ответ на команду. now: местное время Europe/Berlin.

    save_climb получает разобранную запись; по умолчанию она никуда не пишется.
    """
    first, *rest = message.split(maxsplit=1) or [""]
    arguments = rest[0] if rest else ""
    command = first.partition("@")[0].lower()
    if command == "/today":
        try:
            readiness = data.load_readiness(conn, now.date())
        except data.ReasonsError:
            return texts.BROKEN_REASONS
        return texts.report(readiness) if readiness else texts.NO_VERDICT
    if command == "/week":
        return texts.week(data.load_week(conn, now.date()))
    if command == "/status":
        return texts.status(data.load_sync_status(conn), now)
    if command == "/climb":
        try:
            climb = parse_climb(arguments)
        except ClimbError as error:
            return texts.climb_rejected(str(error))
        save_climb(climb)
        return texts.climb_saved(climb, climb_day or now.date())
    return texts.HELP
