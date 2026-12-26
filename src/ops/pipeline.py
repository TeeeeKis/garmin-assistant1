"""Цепочка collector -> normalizer -> analytics по расписанию.

Сервисы запускаются отдельными процессами, их код не меняется. Следующий шаг идёт
только после кода выхода 0. Вторую цепочку не пускает блокировка файла: она общая
для всех контейнеров с этим томом и снимается сама, если процесс убит.

Пропущенные дни загружает отдельный шаг после удачного sync. Его неудача цепочку не
прерывает: иначе один день, на который Garmin отвечает непонятно, остановил бы и новые.
"""

import logging
import os
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime, timedelta

from collector.sync import BACKFILL_SERVICE
from collector.sync import SERVICE as COLLECTOR
from common import endpoints
from common.db import connect, db_path
from common.migrate import migrate
from common.timeutil import local_today

STEP_TIMEOUT_S = 45 * 60  # с запасом на паузы сборщика при 429 и 5xx
STOP_TIMEOUT_S = 10
POLL_S = 1
SYNC_DAYS = 3
CATCH_UP_DAYS = 90  # более старые пропуски сами не догоняем, для них есть collector backfill
CATCH_UP_EVERY = timedelta(hours=6)  # день, который не загружается, не должен тратить лимит Garmin

log = logging.getLogger(__name__)


class AlreadyRunning(Exception):
    """Цепочка уже работает в другом процессе."""


class Busy(Exception):
    """С базой работают другие процессы."""


@contextmanager
def _locked(name: str, *, shared: bool = False) -> Iterator[int]:
    import fcntl  # на Windows его нет, а остальные команды там должны работать

    path = db_path().with_name(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as file:
        try:
            fcntl.flock(file, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy from None
        yield file.fileno()


@contextmanager
def chain_lock() -> Iterator[int]:
    try:
        with _locked("pipeline.lock") as lock:
            yield lock
    except Busy:
        raise AlreadyRunning from None


@contextmanager
def database_in_use() -> Iterator[int]:
    """Отметка постоянно работающего сервиса. Их может быть несколько сразу."""
    with _locked("services.lock", shared=True) as lock:
        yield lock


@contextmanager
def database_free() -> Iterator[None]:
    """Для замены базы: ни один сервис не работает и не запустится до конца замены."""
    with _locked("services.lock"), _locked("pipeline.lock"):
        yield


def hold(command: Sequence[str]) -> None:
    """Стать командой, оставив отметку database_in_use: она живёт, пока жив процесс."""
    with database_in_use() as lock:
        os.set_inheritable(lock, True)
        os.execvp(command[0], command)


def parse_utc(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def _last_start(conn: sqlite3.Connection, service: str) -> datetime | None:
    row = conn.execute(
        "SELECT max(started_at) FROM sync_log WHERE service = ?", (service,)
    ).fetchone()
    return parse_utc(row[0]) if row[0] else None


def oldest_gap(conn: sqlite3.Connection, today: date) -> date | None:
    """Самый старый пропущенный день среди тех, которые обычный sync уже не запросит.

    Смотрим на сами данные, а не на успешность запусков. Пропущен день, которого нет или
    который получен раньше, чем его увидел бы последний sync: Garmin досылает данные.
    """
    first = conn.execute("SELECT min(date_key) FROM raw_payloads").fetchone()[0]
    if first is None:
        return None
    day = max(date.fromisoformat(first), today - timedelta(days=CATCH_UP_DAYS))
    fetched = {
        (row["endpoint"], row["date_key"])
        for row in conn.execute(
            "SELECT endpoint, date_key FROM raw_payloads"
            " WHERE date_key >= ? AND date(fetched_at) >= date(date_key, ?)",
            (day.isoformat(), f"+{SYNC_DAYS - 1} days"),
        )
    }
    while day <= today - timedelta(days=SYNC_DAYS):
        if any((endpoint, day.isoformat()) not in fetched for endpoint in endpoints.ALL):
            return day
        day += timedelta(days=1)
    return None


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
                return _last_start(conn, COLLECTOR)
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
                if not self._step(["collector", "sync", "--days", str(SYNC_DAYS)], lock):
                    return False
                self._catch_up(lock)
                for step in (["normalizer", "run"], ["analytics", "run"]):
                    if self._stopping or not self._step(step, lock):
                        return False
        except AlreadyRunning:
            log.warning("цепочка уже работает, второй запуск пропущен")
            return False
        except (sqlite3.Error, OSError) as error:
            log.error("цепочка не выполнена: %s", error)
            return False
        log.info("цепочка выполнена")
        return True

    def _step(self, step: list[str], lock: int) -> bool:
        name = " ".join(step)
        log.info("шаг: %s", name)
        code = self._run_step(step, lock)
        if code != 0:
            log.error("%s: код выхода %s", name, code)
        return code == 0

    def _catch_up(self, lock: int) -> None:
        """Догнать дни, пропущенные за время простоя. Связь с Garmin только что была."""
        now = datetime.now(UTC)
        with closing(connect()) as conn:
            gap = oldest_gap(conn, local_today())
            last = _last_start(conn, BACKFILL_SERVICE)
        if gap is None or (last is not None and timedelta() <= now - last < CATCH_UP_EVERY):
            return
        if not self._step(["collector", "backfill", "--from", gap.isoformat()], lock):
            log.warning("пропущенные дни загружены не полностью, повтор через %s", CATCH_UP_EVERY)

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

