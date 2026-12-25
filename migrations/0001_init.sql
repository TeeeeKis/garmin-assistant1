-- Все таблицы контракта. Причины решений: DECISIONS.md.
-- STRICT: SQLite не даст записать строку в числовую колонку.
-- Служебные моменты времени: UTC, 'YYYY-MM-DDTHH:MM:SSZ'. Дни: 'YYYY-MM-DD'.

-- Владелец: collector
CREATE TABLE IF NOT EXISTS raw_payloads (
    endpoint     TEXT NOT NULL CHECK (endpoint LIKE '/%'),
    date_key     TEXT NOT NULL CHECK (date_key IS date(date_key)),
    -- Без json_valid: битый ответ тоже хранится как есть, его разбирает normalizer.
    payload_json TEXT NOT NULL,
    fetched_at   TEXT NOT NULL CHECK (fetched_at GLOB '????-??-??T??:??:??Z'),
    PRIMARY KEY (endpoint, date_key)
) STRICT;

-- Владелец: normalizer. NULL = нет данных.
CREATE TABLE IF NOT EXISTS daily_metrics (
    date             TEXT NOT NULL PRIMARY KEY CHECK (date IS date(date)),
    sleep_seconds    INTEGER CHECK (sleep_seconds > 0),
    sleep_score      INTEGER CHECK (sleep_score BETWEEN 0 AND 100),
    hrv_night_avg    INTEGER CHECK (hrv_night_avg > 0),
    resting_hr       INTEGER CHECK (resting_hr > 0),
    stress_avg       INTEGER CHECK (stress_avg BETWEEN 0 AND 100),
    body_battery_max INTEGER CHECK (body_battery_max BETWEEN 0 AND 100),
    body_battery_min INTEGER CHECK (body_battery_min BETWEEN 0 AND 100),
    steps            INTEGER CHECK (steps >= 0),
    updated_at       TEXT NOT NULL CHECK (updated_at GLOB '????-??-??T??:??:??Z')
) STRICT;

-- Владелец: normalizer. id = activityId из Garmin.
CREATE TABLE IF NOT EXISTS activities (
    id          INTEGER PRIMARY KEY,
    start_local TEXT NOT NULL CHECK (start_local GLOB '????-??-?? ??:??:??'),
    type        TEXT,
    duration_s  REAL CHECK (duration_s >= 0),
    avg_hr      REAL CHECK (avg_hr > 0),
    max_hr      REAL CHECK (max_hr > 0)
) STRICT;
CREATE INDEX IF NOT EXISTS idx_activities_start_local ON activities (start_local);

-- Владелец: bot
CREATE TABLE IF NOT EXISTS journal (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    date        TEXT NOT NULL CHECK (date IS date(date)),
    climb_grade TEXT,
    rpe         INTEGER CHECK (rpe BETWEEN 1 AND 10),
    note        TEXT,
    created_at  TEXT NOT NULL CHECK (created_at GLOB '????-??-??T??:??:??Z')
) STRICT;
CREATE INDEX IF NOT EXISTS idx_journal_date ON journal (date);

-- Владелец: analytics
CREATE TABLE IF NOT EXISTS readiness (
    date         TEXT NOT NULL PRIMARY KEY CHECK (date IS date(date)),
    verdict      TEXT NOT NULL CHECK (verdict IN ('go', 'easy', 'rest', 'no_data')),
    reasons_json TEXT NOT NULL CHECK (json_valid(reasons_json)),
    algo_version TEXT NOT NULL,
    computed_at  TEXT NOT NULL CHECK (computed_at GLOB '????-??-??T??:??:??Z')
) STRICT;

-- Пишут все сервисы
CREATE TABLE IF NOT EXISTS sync_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    service     TEXT NOT NULL,
    started_at  TEXT NOT NULL CHECK (started_at GLOB '????-??-??T??:??:??Z'),
    finished_at TEXT CHECK (finished_at GLOB '????-??-??T??:??:??Z'),
    status      TEXT NOT NULL CHECK (status IN ('running', 'ok', 'error')),
    error       TEXT
) STRICT;
CREATE INDEX IF NOT EXISTS idx_sync_log_service ON sync_log (service, status, finished_at);
