"""Клиент Telegram Bot API: getUpdates и sendMessage.

Токен входит в адрес запроса, поэтому исходные ошибки сети наружу не выпускаются:
в их тексте может оказаться адрес. Вместо них свои, без адреса и без токена.
"""

import http.client
import json
import urllib.error
import urllib.request

API_URL = "https://api.telegram.org"
# Запас сверх ожидания самого Telegram при long polling.
NETWORK_TIMEOUT_S = 15


class TelegramError(Exception):
    """Запрос не удался. Для отправки: неизвестно, дошло ли сообщение."""


class NotDelivered(TelegramError):
    """Запрос точно не выполнен, его можно повторить."""

    def __init__(self, text: str, code: int | None = None, retry_after: int | None = None):
        super().__init__(text)
        self.code = code
        self.retry_after = retry_after


class Telegram:
    def __init__(self, token: str, api_url: str = API_URL):
        self._base = f"{api_url}/bot{token}/"

    def get_updates(self, offset: int | None, timeout: int) -> list[dict]:
        """Long polling: Telegram держит запрос до timeout секунд, пока нет сообщений."""
        params = {"timeout": timeout, "allowed_updates": ["message"]}
        if offset is not None:
            params["offset"] = offset
        updates = self._call("getUpdates", params, timeout + NETWORK_TIMEOUT_S)
        if not isinstance(updates, list) or not all(map(_is_update, updates)):
            raise TelegramError("getUpdates: непонятный ответ")
        return updates

    def send(self, chat_id: int, text: str) -> None:
        self._call("sendMessage", {"chat_id": chat_id, "text": text}, NETWORK_TIMEOUT_S)

    def _call(self, method: str, params: dict, timeout: float):
        request = urllib.request.Request(
            self._base + method,
            data=json.dumps(params).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = json.load(response)
        except urllib.error.HTTPError as error:
            raise _http_error(method, error) from None
        except urllib.error.URLError as error:
            # urllib оборачивает в URLError только сбои до конца отправки запроса.
            raise NotDelivered(f"{method}: нет связи ({type(error.reason).__name__})") from None
        except (OSError, http.client.HTTPException, ValueError) as error:
            raise TelegramError(f"{method}: ответ не получен ({type(error).__name__})") from None
        if not isinstance(body, dict) or body.get("ok") is not True or "result" not in body:
            raise TelegramError(f"{method}: непонятный ответ")
        return body["result"]


def _is_update(item) -> bool:
    return isinstance(item, dict) and isinstance(item.get("update_id"), int)


def _http_error(method: str, error: urllib.error.HTTPError) -> TelegramError:
    text = f"{method}: Telegram ответил {error.code}"
    try:
        body = json.load(error)
    except (OSError, http.client.HTTPException, ValueError):
        body = None
    # Отказ самого Telegram это JSON с ok = false. 5xx или страница прокси ничего не гарантируют.
    if error.code >= 500 or not isinstance(body, dict) or body.get("ok") is not False:
        return TelegramError(text)
    parameters = body.get("parameters") or {}
    return NotDelivered(text, error.code, parameters.get("retry_after"))
