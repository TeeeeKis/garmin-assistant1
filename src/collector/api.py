"""Официальный клиент Garmin плюс то, чего в нём нет: повторы и новый токен при 401.

Тексты ошибок клиента и requests наружу не передаются: в них может оказаться
тело ответа или заголовок с ключом.
"""

import logging
from collections.abc import Callable
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from time import sleep as real_sleep
from typing import Any

import requests
from garmin_personal_api import (
    DEFAULT_BEARER_TOKEN_CACHE_FILE,
    BearerToken,
    GarminPersonalApiClient,
    GarminPersonalApiError,
    HttpError,
    PersonalApiAuthenticator,
)

from common import endpoints

MAX_ATTEMPTS = 3
# Паузы перед второй и третьей попыткой, секунды
RATE_LIMIT_PAUSES = (60, 120)
FAILURE_PAUSES = (5, 15)
# Если Garmin просит ждать дольше, заканчиваем работу, а не висим
MAX_RETRY_AFTER = 300
ACTIVITIES_PAGE = 99  # значение по умолчанию из Swagger

log = logging.getLogger(__name__)


class ApiError(Exception):
    """Запрос не удался. Текст безопасен для логов и sync_log."""

    def __init__(
        self, message: str, status: int | None = None, *, stops_run: bool = False
    ) -> None:
        super().__init__(message)
        self.status = status
        # Следующие запросы тоже не пройдут: нет ключа, связи или исчерпан лимит
        self.stops_run = stops_run


class GarminApi:
    def __init__(
        self,
        api_key: str,
        *,
        token_cache: str | Path = DEFAULT_BEARER_TOKEN_CACHE_FILE,
        sleep: Callable[[float], None] = real_sleep,
    ) -> None:
        self._key = api_key.strip()
        if not self._key:
            raise ApiError(
                "GARMIN_PERSONAL_API_KEY не задан, заполните его в .env", stops_run=True
            )
        # Иначе requests покажет заголовок с ключом в тексте своей ошибки
        if not all("!" <= char <= "~" for char in self._key):
            raise ApiError(
                "в GARMIN_PERSONAL_API_KEY есть пробел или недопустимый символ", stops_run=True
            )
        self._sleep = sleep
        self._retry_after: str | None = None
        self._session = requests.Session()
        # HttpError клиента не содержит заголовков, поэтому запоминаем Retry-After сами
        self._session.hooks["response"].append(self._remember_retry_after)
        self._auth = PersonalApiAuthenticator(
            session=self._session, bearer_token_cache_file=token_cache
        )
        self._client: GarminPersonalApiClient | None = None

    def close(self) -> None:
        self._session.close()

    def __enter__(self) -> "GarminApi":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def new_token(self) -> datetime:
        """Обменять ключ на новый токен. Возвращает момент, до которого он действует."""
        token = self._obtain_token(force_refresh=True)
        return datetime.fromtimestamp(token.expires_at, UTC)

    def sleep_summaries(self, start: date, end: date) -> Any:
        return self._get("сон", lambda client: client.get_daily_sleep_summaries(start, end))

    def hrv_summaries(self, start: date, end: date) -> Any:
        return self._get("HRV", lambda client: client.get_daily_hrv_summaries(start, end))

    def daily_summary(self, day: date) -> Any:
        # Готового метода в клиенте нет: он предлагает v2, см. DECISIONS.md, решение 3
        return self._get(
            "сводка дня",
            lambda client: client.get(
                endpoints.DAILY_SUMMARY, params={"calendarDate": day.isoformat()}
            ),
        )

    def activities(self, start: date, end: date) -> list[Any]:
        """Все страницы списка тренировок."""
        found: list[Any] = []
        while True:
            offset = len(found)
            page = self._get(
                "тренировки",
                lambda client: client.search_activities(
                    start=offset, limit=ACTIVITIES_PAGE, start_date=start, end_date=end
                ),
            )
            if not isinstance(page, list):
                raise ApiError(f"тренировки: {type(page).__name__} вместо списка")
            found += page
            if len(page) < ACTIVITIES_PAGE:
                return found

    def _get(self, what: str, request: Callable[[GarminPersonalApiClient], Any]) -> Any:
        if self._client is None:
            token = self._obtain_token()
            self._client = GarminPersonalApiClient(token.access_token, session=self._session)
        client = self._client
        try:
            return self._send(what, lambda: request(client))
        except ApiError as error:
            if error.status != 401:
                raise
        log.info("%s: токен отклонён, получаю новый", what)
        client.update_bearer_token(self._obtain_token(force_refresh=True).access_token)
        try:
            return self._send(what, lambda: request(client))
        except ApiError as error:
            error.stops_run = error.stops_run or error.status == 401
            raise

    def _obtain_token(self, force_refresh: bool = False) -> BearerToken:
        try:
            return self._send(
                "получение токена",
                lambda: self._auth.obtain_token(self._key, force_refresh=force_refresh),
            )
        except ApiError as error:
            if error.status in (401, 403):
                raise ApiError(
                    f"Garmin отклонил ключ (HTTP {error.status}): "
                    "он неверный, удалён или истёк",
                    error.status,
                    stops_run=True,
                ) from None
            error.stops_run = True
            raise

    def _send(self, what: str, request: Callable[[], Any]) -> Any:
        for attempt in range(MAX_ATTEMPTS):
            self._retry_after = None
            status = None
            pauses = FAILURE_PAUSES
            try:
                return request()
            except HttpError as error:
                status = error.status_code
                problem = f"{what}: HTTP {status}"
                if status == 429:
                    pauses = RATE_LIMIT_PAUSES
                elif status < 500:
                    raise ApiError(problem, status) from None
            except requests.exceptions.JSONDecodeError:
                raise ApiError(f"{what}: ответ не похож на JSON") from None
            except (
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
                requests.exceptions.ChunkedEncodingError,
            ) as error:
                problem = f"{what}: нет связи с Garmin ({type(error).__name__})"
            except requests.RequestException as error:
                raise ApiError(f"{what}: ошибка запроса ({type(error).__name__})") from None
            except GarminPersonalApiError:
                raise ApiError(f"{what}: клиент Garmin не понял ответ") from None
            except OSError as error:
                raise ApiError(
                    f"{what}: не удалось прочитать или записать файл токена "
                    f"({type(error).__name__})"
                ) from None

            # 5xx бывает у одного эндпоинта, остальное касается всех
            stops_run = status is None or status == 429
            asked = _parse_retry_after(self._retry_after)
            if asked is not None and asked > MAX_RETRY_AFTER:
                raise ApiError(
                    f"{problem}, Garmin просит подождать {asked} с", status, stops_run=True
                )
            if attempt == MAX_ATTEMPTS - 1:
                raise ApiError(f"{problem}, попыток: {MAX_ATTEMPTS}", status, stops_run=stops_run)
            pause = pauses[attempt] if asked is None else max(1, asked)
            log.warning("%s, повтор через %d с", problem, pause)
            self._sleep(pause)

    def _remember_retry_after(self, response: requests.Response, **_: Any) -> None:
        self._retry_after = response.headers.get("Retry-After")


def _parse_retry_after(value: str | None) -> int | None:
    """Retry-After бывает числом секунд или датой. Непонятное значение = None."""
    if value is None:
        return None
    value = value.strip()
    if value.isascii() and value.isdecimal():
        return int(value)
    try:
        moment = parsedate_to_datetime(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0, round((moment - datetime.now(UTC)).total_seconds()))
