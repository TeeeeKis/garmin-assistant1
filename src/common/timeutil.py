"""Единые форматы времени для всех сервисов."""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

LOCAL_TZ = ZoneInfo("Europe/Berlin")


def to_utc_iso(moment: datetime) -> str:
    """Момент времени для служебных колонок: 'YYYY-MM-DDTHH:MM:SSZ'."""
    if moment.tzinfo is None:
        raise ValueError("нужно время с часовым поясом")
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_now_iso() -> str:
    return to_utc_iso(datetime.now(UTC))


def local_today() -> date:
    """Сегодняшний день в Europe/Berlin, а не в поясе сервера."""
    return datetime.now(LOCAL_TZ).date()
