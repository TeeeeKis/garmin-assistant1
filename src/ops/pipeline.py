"""Цепочка collector -> normalizer -> analytics по расписанию.

Сервисы запускаются отдельными процессами, их код не меняется. Следующий шаг идёт
только после кода выхода 0. Вторую цепочку не пускает блокировка файла: она общая
для всех контейнеров с этим томом и снимается сама, если процесс убит.
"""

import logging
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime, timedelta

from collector.sync import SERVICE as COLLECTOR
from collector.sync import SETTLED_AFTER_DAYS, WINDOW_DAYS
from common.db import connect, db_path
from common.migrate import migrate
from common.timeutil import LOCAL_TZ, local_today

STEP_TIMEOUT_S = 45 * 60  # с запасом на паузы сборщика при 429 и 5xx
STOP_TIMEOUT_S = 10
POLL_S = 1

log = logging.getLogger(__name__)


class AlreadyRunning(Exception):
    """Цепочка уже работает в другом процессе."""


@contextmanager
def chain_lock() -> Iterator[int]:
    import fcntl  # на Windows его нет, а остальные команды там должны работать

    path = db_path().with_name("pipeline.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AlreadyRunning from None
        yield file.fileno()


def parse_utc(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def _last_start(conn: sqlite3.Connection, only_ok: bool) -> datetime | None:
    condition = " AND status = 'ok'" if only_ok else ""
    row = conn.execute(
        f"SELECT max(started_at) FROM sync_log WHERE service = ?{condition}", (COLLECTOR,)
    ).fetchone()
    return parse_utc(row[0]) if row[0] else None


def plan(last_ok: date | None, today: date) -> list[list[str]]:
    """Шаги цепочки. После простоя запрашиваются все дни с последней удачной синхронизации."""
    days = SETTLED_AFTER_DAYS
    steps = []
    if last_ok is not None:
        days += max(0, (today - last_ok).days)
        if days > WINDOW_DAYS:  # больше sync за раз не умеет
            start = last_ok - timedelta(days=SETTLED_AFTER_DAYS - 1)
            steps.append(["collector", "backfill", "--from", start.isoformat()])
            days = SETTLED_AFTER_DAYS
    steps.append(["collector", "sync", "--days", str(days)])
    return [*steps, ["normalizer", "run"], ["analytics", "run"]]


class Pipeline:
    def __init__(self, interval: timedelta, run_step: Callable[..., int] | None = None):
        self._interval = interval
        self._run_step = run_step or self._run_process
        self._last_attempt: datetime | None = None
        self._stopping = False

    def stop(self, *_) -> None:
        self._stopping = True

    def run_forever(self) -> None:
        log.info("цепочка запускается раз в %s", self._interval)
        self._last_attempt = self._previous_start()
        while not self._stopping:
            if self.due(datetime.now(UTC)):
                self.run_once()
            time.sleep(POLL_S)
        log.info("расписание остановлено")

    def due(self, now: datetime) -> bool:
        """Пора ли. Время из будущего значит, что часы перевели: ждать его не нужно."""
        last = self._last_attempt
        return last is None or not timedelta() <= now - last < self._interval

    def _previous_start(self) -> datetime | None:
        """Запуск до перезапуска контейнера: частые перезапуски не должны дёргать Garmin."""
        try:
            with closing(connect()) as conn:
                migrate(conn)
                return _last_start(conn, only_ok=False)
        except (sqlite3.Error, OSError) as error:
            log.error("база недоступна: %s", error)
            return None

    def run_once(self) -> bool:
        """Вся цепочка. False, если какой-то шаг не удался или цепочка уже работает."""
        self._last_attempt = datetime.now(UTC)
        try:
            with chain_lock() as lock:
                with closing(connect()) as conn:
                    migrate(conn)
                    last_ok = _last_start(conn, only_ok=True)
                last_day = last_ok.astimezone(LOCAL_TZ).date() if last_ok else None
                for step in plan(last_day, local_today()):
                    name = " ".join(step)
                    log.info("шаг: %s", name)
                    code = self._run_step(step, lock)
                    if code != 0:
                        log.error("%s: код выхода %s, цепочка прервана", name, code)
                        return False
        except AlreadyRunning:
            log.warning("цепочка уже работает, второй запуск пропущен")
            return False
        except (sqlite3.Error, OSError) as error:
            log.error("цепочка не выполнена: %s", error)
            return False
        log.info("цепочка выполнена")
        return True

    def _run_process(self, step: list[str], lock: int) -> int:
        # Дочерний процесс тоже держит блокировку: если убьют только нас, вторая не начнётся
        process = subprocess.Popen([sys.executable, "-m", *step], pass_fds=(lock,))
        deadline = time.monotonic() + STEP_TIMEOUT_S
        while True:
            try:
                return process.wait(timeout=POLL_S)
            except subprocess.TimeoutExpired:
                if not self._stopping and time.monotonic() < deadline:
                    continue
            log.warning("%s: останавливаю", step[0])
            # Как Ctrl+C: сборщик успевает закрыть свою запись в sync_log
            process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=STOP_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            return 130


def lock_is_free() -> bool:
    """Для восстановления: не заменять базу, пока работает цепочка."""
    try:
        with chain_lock():
            return True
    except AlreadyRunning:
        return False
