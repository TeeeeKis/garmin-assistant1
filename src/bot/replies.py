"""Что ответить. Только чтение базы: ни отправки, ни записи в journal."""

import sqlite3
from datetime import datetime

from bot import data, texts
from bot.climb import ClimbError, parse_climb


def morning(conn: sqlite3.Connection, now: datetime) -> str:
    """Отчёт, а если данных за ночь нет, то сообщение, которое уйдёт в 11:00."""
    readiness = data.load_readiness(conn, now.date())
    if readiness is None or not readiness.has_night:
        return texts.NO_NIGHT_DATA
    return texts.report(readiness)


def reply(conn: sqlite3.Connection, message: str, now: datetime) -> str:
    """Ответ на команду. now: местное время Europe/Berlin."""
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
            return texts.climb_saved(parse_climb(arguments), now.date())
        except ClimbError as error:
            return texts.climb_rejected(str(error))
    return texts.HELP
