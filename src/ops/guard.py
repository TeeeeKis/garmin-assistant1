"""Сторож: ежедневный бэкап и предупреждения в Telegram.

Работает отдельно от цепочки, чтобы заметить, что она зависла или не запускается.
Что уже отправлено, хранится в sync_log: перезапуск не повторяет сообщение.
"""

import logging
import sqlite3
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from datetime import time as clock_time
from pathlib import Path

from bot.telegram import Telegram, TelegramError
from collector.sync import SERVICE as COLLECTOR
from common.timeutil import LOCAL_TZ, to_utc_iso
from ops.backup import BackupError, list_backups, make_backup
from ops.pipeline import parse_utc

BACKUP_TIME = clock_time(3, 30)
KEY_ALERT_TIME = clock_time(9)  # напоминание не срочное, ночью не будим
STALE_AFTER = timedelta(hours=24)
REPEAT_AFTER = timedelta(hours=24)
KEY_WARNING_DAYS = 7
# После включения хоста цепочке нужно время, чтобы догнать данные
START_GRACE = timedelta(minutes=15)
RETRY_AFTER = timedelta(minutes=10)
CHECK_EVERY_S = 60
MAX_REASON = 300

BACKUP, ALERT_SYNC, ALERT_KEY = "backup", "alert_sync", "alert_key"

log = logging.getLogger(__name__)


def _moment(moment: datetime) -> str:
    return f"{moment.astimezone(LOCAL_TZ):%d.%m в %H:%M}"


def stale_text(last_ok: datetime | None, reason: str | None) -> str:
    text = "Нет успешной синхронизации с Garmin больше 24 часов."
    text += f"\nПоследняя: {_moment(last_ok)}." if last_ok else "\nУспешных пока не было."
    if reason:
        text += f"\nПоследняя ошибка: {reason[:MAX_REASON]}"
    return text + "\nПопытки продолжаются, пропущенные дни загрузятся сами."


def key_text(expires: date, today: date) -> str:
    left = (expires - today).days
    if left < 0:
        text = f"Ключ Garmin истёк {expires:%d.%m.%Y}."
    elif left == 0:
        text = "Ключ Garmin истекает сегодня."
    else:
        text = f"Ключ Garmin истекает {expires:%d.%m.%Y}, осталось дней: {left}."
    return (
        text + "\nСоздайте новый в Garmin Connect Web, впишите его и новую дату в .env"
        " на сервере и выполните: docker compose up -d"
    )


class Guard:
    def __init__(
        self,
        conn: sqlite3.Connection,
        db: Path,
        backups: Path,
        telegram: Telegram,
        chat_id: int,
        key_expires: date,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self._conn = conn
        self._db = db
        self._backups = backups
        self._telegram = telegram
        self._chat_id = chat_id
        self._key_expires = key_expires
        self._now = now
        self._started = now()
        self._retry_at: dict[str, datetime] = {}
        self._stopping = False

    def stop(self, *_) -> None:
        self._stopping = True

    def run_forever(self) -> None:
        log.info("сторож запущен")
        next_check = 0.0
        while not self._stopping:
            if time.monotonic() >= next_check:
                self.step()
                next_check = time.monotonic() + CHECK_EVERY_S
            time.sleep(1)
        log.info("сторож остановлен")

    def step(self) -> None:
        for name, check in (
            (BACKUP, self._backup), (ALERT_SYNC, self._check_sync), (ALERT_KEY, self._check_key)
        ):
            now = self._now()
            if now < self._retry_at.get(name, now):
                continue
            try:
                check(now)
            except (sqlite3.Error, OSError, BackupError, TelegramError) as error:
                log.error("%s: %s", name, error)
                self._retry_at[name] = now + RETRY_AFTER

    def _record(self, service: str, started: datetime, status: str, note: str | None) -> None:
        self._conn.execute(
            "INSERT INTO sync_log (service, started_at, finished_at, status, error)"
            " VALUES (?, ?, ?, ?, ?)",
            (service, to_utc_iso(started), to_utc_iso(self._now()), status, note),
        )

    # Бэкап

    def _backup(self, now: datetime) -> None:
        local = now.astimezone(LOCAL_TZ)
        made = [path.name for path in list_backups(self._backups)]
        # Самый первый делаем сразу, как появились данные
        if made and (local.time() < BACKUP_TIME or f"garmin-{local.date()}.db" in made):
            return
        if self._conn.execute("SELECT 1 FROM raw_payloads LIMIT 1").fetchone() is None:
            return  # пустая база не должна вытеснить хорошие копии
        try:
            target, counts = make_backup(self._db, self._backups, local.date())
        except (OSError, BackupError) as error:
            self._record(BACKUP, now, "error", str(error))
            raise
        self._record(BACKUP, now, "ok", None)
        log.info("бэкап %s, строк: %d", target.name, sum(counts.values()))

    # Предупреждения

    def _sent(self, service: str, condition: str, value: str) -> bool:
        return self._conn.execute(
            f"SELECT 1 FROM sync_log WHERE service = ? AND status = 'ok' AND {condition}",
            (service, value),
        ).fetchone() is not None

    def _check_sync(self, now: datetime) -> None:
        last_ok = self._max_ok()
        # Успехов не было: считаем от самой первой записи, а без неё от своего запуска
        first = self._conn.execute("SELECT min(started_at) FROM sync_log").fetchone()[0]
        since = last_ok or (parse_utc(first) if first else self._started)
        if now - since < STALE_AFTER or now - self._started < START_GRACE:
            return
        repeat_from = max(since, now - REPEAT_AFTER)
        if self._sent(ALERT_SYNC, "started_at > ?", to_utc_iso(repeat_from)):
            return
        row = self._conn.execute(
            "SELECT error FROM sync_log WHERE service = ? AND status = 'error'"
            " AND started_at >= ? ORDER BY id DESC LIMIT 1",
            (COLLECTOR, to_utc_iso(since)),
        ).fetchone()
        self._telegram.send(self._chat_id, stale_text(last_ok, row["error"] if row else None))
        self._record(ALERT_SYNC, now, "ok", None)
        log.info("отправлено предупреждение: нет синхронизации")

    def _max_ok(self) -> datetime | None:
        value = self._conn.execute(
            "SELECT max(finished_at) FROM sync_log WHERE service = ? AND status = 'ok'",
            (COLLECTOR,),
        ).fetchone()[0]
        return parse_utc(value) if value else None

    def _check_key(self, now: datetime) -> None:
        local = now.astimezone(LOCAL_TZ)
        days_left = (self._key_expires - local.date()).days
        if days_left > KEY_WARNING_DAYS or local.time() < KEY_ALERT_TIME:
            return
        # Дата в записи: после замены ключа напоминание придёт заново
        note = f"ключ истекает {self._key_expires.isoformat()}"
        if self._sent(ALERT_KEY, "error = ?", note):
            return
        self._telegram.send(self._chat_id, key_text(self._key_expires, local.date()))
        self._record(ALERT_KEY, now, "ok", note)
        log.info("отправлено напоминание о ключе")
