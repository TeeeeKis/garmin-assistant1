FROM python:3.12-slim AS app

# Прямой вывод в docker logs; миграции лежат вне установленного пакета
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    MIGRATIONS_DIR=/app/migrations \
    DB_PATH=/data/garmin.db \
    BACKUP_DIR=/backups

# Папки томов создаём заранее: Docker переносит их владельца на новый том
RUN useradd --uid 10001 --create-home app \
    && install -d -o app -g app -m 700 /data /backups /home/app/.config /home/app/.config/garmin

WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir --root-user-action=ignore . && rm -rf build src
COPY migrations ./migrations

USER app

# Пробный запуск: поддельные Garmin и Telegram. В рабочий образ не попадает.
FROM app AS trial
USER root
RUN install -d -o app -g app -m 700 /certs
USER app
COPY trial /trial

# Последняя стадия собирается по умолчанию
FROM app
