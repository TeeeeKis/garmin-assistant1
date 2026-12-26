"""Поддельные Garmin и Telegram для пробного запуска. Данные синтетические.

python mock_server.py serve          оба сервера
python mock_server.py say "/week"    написать боту
python mock_server.py check          проверка готовности

Garmin: http, порт 8080. Telegram: https, порт 443, самоподписанный сертификат: адрес
Telegram записан в коде бота, поэтому подменяется имя узла, а не адрес.
"""

import base64
import json
import re
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from common import endpoints
from common.synthetic import DAYS, START, generate
from common.timeutil import local_today

CERTS = Path("/certs")
CHAT_ID = 1
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
HRV_PATH = "/hrv-service/hrv/daily/"
DAY_MS = 86_400_000
POLL_S = 25

DATA = generate(seed=42)
messages: list[dict] = []


def move(value, days: int):
    """Перенести все даты внутри ответа на столько-то дней."""
    if isinstance(value, dict):
        return {key: move(item, days) for key, item in value.items()}
    if isinstance(value, list):
        return [move(item, days) for item in value]
    if isinstance(value, str):
        return re.sub(
            r"\d{4}-\d\d-\d\d",
            lambda found: str(date.fromisoformat(found[0]) + timedelta(days=days)), value,
        )
    if isinstance(value, int) and value > 10**12:  # время в миллисекундах
        return value + days * DAY_MS
    return value


def day_data(endpoint: str, day: date):
    """60 синтетических дней повторяются по кругу. У одной даты ответ всегда одинаковый."""
    source = START + timedelta(days=day.toordinal() % DAYS)
    found = move(DATA.raw[endpoint, source], (day - source).days)
    if endpoint == endpoints.ACTIVITIES:
        for item in found:
            item["activityId"] = 9_000_000_000 + day.toordinal()
    return found


def period(endpoint: str, start: str, end: str) -> list:
    first, last = date.fromisoformat(start), min(date.fromisoformat(end), local_today())
    days = [first + timedelta(days=n) for n in range((last - first).days + 1)]
    return [found for day in days if (found := day_data(endpoint, day)) is not None]


def garmin_answer(path: str, query: dict[str, str]):
    if path == TOKEN_PATH:
        claims = json.dumps({"exp": int(time.time()) + 86400}).encode()
        return f"trial.{base64.urlsafe_b64encode(claims).decode().rstrip('=')}.trial"
    if path == endpoints.SLEEP:
        return period(path, query["startDate"], query["endDate"])
    if path.startswith(HRV_PATH):
        start, end = path.removeprefix(HRV_PATH).split("/")
        return {"hrvSummaries": period(endpoints.HRV, start, end)}
    if path == endpoints.DAILY_SUMMARY:
        return day_data(path, date.fromisoformat(query["calendarDate"]))
    if path == endpoints.ACTIVITIES:
        days = period(path, query["startDate"], query["endDate"])
        first = int(query["start"])
        return [item for day in reversed(days) for item in day][first:first + int(query["limit"])]
    return None


def telegram_answer(method: str, params: dict):
    if method == "sendMessage":
        print(f"\n--- бот написал ---\n{params['text']}\n", flush=True)
        return {}
    deadline = time.monotonic() + min(params.get("timeout", 0), POLL_S)
    while True:
        found = [item for item in messages if item["update_id"] >= params.get("offset", 0)]
        if found or time.monotonic() >= deadline:
            return found
        time.sleep(0.2)


class Handler(BaseHTTPRequestHandler):
    def answer(self, code: int, body: str) -> None:
        raw = body.encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def body(self) -> bytes:
        return self.rfile.read(int(self.headers["Content-Length"] or 0))

    def log_message(self, *args):
        pass


class Garmin(Handler):
    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/check":
            self.answer(200, "ok")
            return
        query = {name: values[0] for name, values in parse_qs(url.query).items()}
        found = garmin_answer(url.path, query)
        print(f"Garmin: {self.command} {self.path}", flush=True)
        if found is None:
            self.answer(404, "")
        else:
            self.answer(200, found if isinstance(found, str) else json.dumps(found))

    def do_POST(self):
        if self.path == "/say":
            messages.append({
                "update_id": time.time_ns() // 1_000_000,
                "message": {
                    "date": int(time.time()), "chat": {"id": CHAT_ID},
                    "text": self.body().decode(),
                },
            })
            self.answer(200, "")
        else:
            self.do_GET()


class Telegram(Handler):
    def do_POST(self):
        params = json.loads(self.body())
        found = telegram_answer(self.path.rsplit("/", 1)[1], params)
        self.answer(200, json.dumps({"ok": True, "result": found}))


def make_certificate() -> tuple[Path, Path]:
    cert, key = CERTS / "cert.pem", CERTS / "key.pem"
    if not cert.exists():
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650",
             "-subj", "/CN=api.telegram.org", "-addext", "subjectAltName=DNS:api.telegram.org",
             "-keyout", key, "-out", cert],
            check=True, capture_output=True,
        )
    return cert, key


def serve() -> None:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(*make_certificate())
    telegram = ThreadingHTTPServer(("", 443), Telegram)
    telegram.socket = context.wrap_socket(telegram.socket, server_side=True)
    threading.Thread(target=telegram.serve_forever, daemon=True).start()
    print("mock: готов", flush=True)
    ThreadingHTTPServer(("", 8080), Garmin).serve_forever()


def main() -> None:
    action = sys.argv[1] if len(sys.argv) > 1 else ""
    if action == "serve":
        serve()
    elif action == "check":
        urllib.request.urlopen("http://127.0.0.1:8080/check", timeout=2).read()
    elif action == "say" and len(sys.argv) == 3:
        urllib.request.urlopen("http://127.0.0.1:8080/say", sys.argv[2].encode(), timeout=5)
        print("Отправлено. Ответ бота появится в журнале mock.")
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
