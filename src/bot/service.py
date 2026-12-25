"""Работа бота: приём команд и утренний отчёт. Один поток, один цикл."""

import logging
import sqlite3
import time as clock
from collections.abc import Callable
from datetime import UTC, date, datetime, time

from bot import data, replies, texts
from bot.climb import Climb
from bot.telegram import NotDelivered, Telegram, TelegramError
from common.db import transaction
from common.timeutil import LOCAL_TZ, utc_now_iso

log = logging.getLogger("bot")

NOTICE_TIME = time(11)  # к этому часу Europe/Berlin ждём данные за ночь
POLL_S = 50  # заодно это самая большая задержка утреннего отчёта
SEND_ATTEMPTS = 3
RETRY_S = 60  # пауза перед новой попыткой утреннего сообщения
MAX_PAUSE_S = 60


class Service:
    def __init__(
        self,
        conn: sqlite3.Connection,
        telegram: Telegram,
        chat_id: int,
        now: Callable[[], datetime] = lambda: datetime.now(LOCAL_TZ),
        sleep: Callable[[float], None] = clock.sleep,
    ):
        self._conn = conn
        self._telegram = telegram
        self._chat_id = chat_id
        self._now = now
        self._sleep = sleep
        self._offset: int | None = None
        self._failures = 0
        self._morning_after = 0.0
        self._stopping = False
        self._waiting = False

    def stop(self, *_) -> None:
        """Обработчик SIGTERM и Ctrl+C. Начатую отправку доводит до конца."""
        self._stopping = True
        if self._waiting:
            raise KeyboardInterrupt

    def run(self) -> None:
        log.info("бот запущен")
        while not self._stopping:
            self.step()
        log.info("бот остановлен")

    def step(self) -> None:
        self.morning()
        try:
            updates = self._wait(self._telegram.get_updates, self._offset, POLL_S)
        except TelegramError as error:
            if isinstance(error, NotDelivered) and error.code in (401, 404):
                raise SystemExit("Telegram не принял токен. Проверьте TELEGRAM_BOT_TOKEN.") from None
            self._failures += 1
            pause = min(2**self._failures, MAX_PAUSE_S)
            pause = max(pause, getattr(error, "retry_after", None) or 0)
            log.warning("%s, повтор через %s с", error, pause)
            self._wait(self._sleep, pause)
            return
        self._failures = 0
        for update in updates:
            self.handle(update)
            self._offset = update["update_id"] + 1
            if self._stopping:
                return

    def _wait(self, action, *args):
        """Только здесь сигнал остановки прерывает работу сразу."""
        self._waiting = True
        try:
            if self._stopping:
                raise KeyboardInterrupt
            return action(*args)
        finally:
            self._waiting = False

    # Команды

    def handle(self, update: dict) -> None:
        message = update.get("message") or {}
        if (message.get("chat") or {}).get("id") != self._chat_id:
            log.warning("сообщение из чужого чата пропущено")
            return
        try:
            answer = self._process(update["update_id"], message)
        except Exception as error:
            log.error("команда не выполнена: %s", type(error).__name__)
            answer = texts.COMMAND_FAILED
        if answer is not None:
            self._answer(answer)

    def _process(self, update_id: int, message: dict) -> str | None:
        """Ответ или None, если это сообщение уже обработано до перезапуска."""
        # День записи берём из самого сообщения: бот мог быть выключен.
        sent = datetime.fromtimestamp(message["date"], UTC).astimezone(LOCAL_TZ)
        with transaction(self._conn):
            added = self._conn.execute(
                "INSERT OR IGNORE INTO bot_updates (update_id, processed_at) VALUES (?, ?)",
                (update_id, utc_now_iso()),
            )
            if added.rowcount == 0:
                return None
            return replies.reply(
                self._conn,
                message.get("text") or "",
                self._now(),
                save_climb=lambda climb: self._save_climb(climb, sent.date()),
                climb_day=sent.date(),
            )

    def _save_climb(self, climb: Climb, day: date) -> None:
        self._conn.execute(
            "INSERT INTO journal (date, climb_grade, rpe, note, created_at) VALUES (?, ?, ?, ?, ?)",
            (day.isoformat(), climb.grade, climb.rpe, climb.note, utc_now_iso()),
        )

    def _answer(self, text: str) -> None:
        for attempt in range(1, SEND_ATTEMPTS + 1):
            try:
                self._telegram.send(self._chat_id, text)
                return
            except NotDelivered as error:
                log.warning("ответ не отправлен: %s", error)
                refused = error.code is not None and error.code != 429
                if refused or attempt == SEND_ATTEMPTS:
                    return
                self._sleep(min(error.retry_after or 2**attempt, MAX_PAUSE_S))
            except TelegramError as error:
                log.warning("неизвестно, дошёл ли ответ: %s", error)
                return

    # Утренний отчёт

    def morning(self) -> None:
        now = self._now()
        if clock.monotonic() < self._morning_after:
            return
        try:
            message = self._morning_message(now)
            if message:
                self._send_once(now.date(), *message)
        except sqlite3.Error as error:
            log.error("утренний отчёт отложен, ошибка базы: %s", error)

    def _morning_message(self, now: datetime) -> tuple[str, str] | None:
        """(kind, текст) или None, если отправлять пока нечего."""
        text = texts.NO_NIGHT_DATA
        try:
            readiness = data.load_readiness(self._conn, now.date())
            if readiness and readiness.has_night:
                return "report", texts.report(readiness)
        except data.ReasonsError as error:
            log.error("%s", error)
            text = texts.BROKEN_REASONS
        if now.time() < NOTICE_TIME or self._report_claimed(now.date()):
            return None
        return "no_data", text

    def _report_claimed(self, day: date) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM bot_messages WHERE date = ? AND kind = 'report'", (day.isoformat(),)
        ).fetchone() is not None

    def _send_once(self, day: date, kind: str, text: str) -> None:
        """Сначала занять день в базе, потом отправить.

        Строка, оставшаяся в 'sending', значит «могло дойти»: повтора не будет.
        """
        key = (day.isoformat(), kind)
        claimed = self._conn.execute(
            "INSERT OR IGNORE INTO bot_messages (date, kind, status, claimed_at)"
            " VALUES (?, ?, 'sending', ?)",
            (*key, utc_now_iso()),
        )
        if claimed.rowcount == 0:
            return
        try:
            self._telegram.send(self._chat_id, text)
        except NotDelivered as error:
            self._conn.execute("DELETE FROM bot_messages WHERE date = ? AND kind = ?", key)
            pause = max(error.retry_after or 0, RETRY_S)
            self._morning_after = clock.monotonic() + pause
            log.warning("утреннее сообщение не отправлено: %s, повтор через %s с", error, pause)
        except TelegramError as error:
            log.warning("неизвестно, дошло ли утреннее сообщение, повтора не будет: %s", error)
        else:
            self._conn.execute(
                "UPDATE bot_messages SET status = 'sent', sent_at = ? WHERE date = ? AND kind = ?",
                (utc_now_iso(), *key),
            )
            log.info("утреннее сообщение отправлено: %s", kind)
