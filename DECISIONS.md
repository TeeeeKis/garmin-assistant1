# Решения

Схема базы, значения `raw_payloads.endpoint` и синтетические данные меняются только через чат 0 и только с новой записью здесь.

## 1. Схема (2026-12-25, миграция 0001)

- Таблицы и колонки ровно из контракта. Служебной таблицы миграций нет: версия схемы хранится в `PRAGMA user_version`.
- Таблицы `STRICT`, поэтому строка не попадёт в числовую колонку.
- `CHECK` не пускает заглушки вместо данных: сон, HRV и пульс строго больше 0, стресс, Body Battery и оценка сна от 0 до 100. Шаги могут быть 0, это настоящее значение. NULL разрешён во всех метриках.
- `sleep_seconds`, `sleep_score`, `hrv_night_avg`, `resting_hr`, `stress_avg`, `body_battery_*`, `steps` целые, как в Swagger. `duration_s`, `avg_hr`, `max_hr` дробные, как в Swagger.
- `payload_json` намеренно без проверки JSON: битый ответ хранится как есть, а разбирается с ним normalizer.
- `readiness.verdict`: `go`, `easy`, `rest`, `no_data` (из задания чата 3).
- `sync_log.status`: `running`, `ok`, `error`. Запись создаётся с `running` и закрывается одним из двух других. Предупреждение при успешном запуске пишется в `error` со статусом `ok`.
- `journal.rpe` от 1 до 10 (из задания чата 4).

## 2. Форматы времени (2026-12-25)

- Дни: `YYYY-MM-DD`, день в Europe/Berlin.
- `fetched_at`, `updated_at`, `created_at`, `computed_at`, `started_at`, `finished_at`: UTC, `YYYY-MM-DDTHH:MM:SSZ`. Для них есть `common.timeutil.utc_now_iso()`.
- `activities.start_local`: `YYYY-MM-DD HH:MM:SS`, как `startTimeLocal` в Garmin.

## 3. Что лежит в raw_payloads (2026-12-25)

Одна строка на эндпоинт и день. `endpoint` это путь из Swagger, константы в `src/common/endpoints.py`. Ответ за период collector режет на дни, сами элементы не меняет.

| Константа | Путь | `payload_json` за день | Как определить день |
|---|---|---|---|
| `SLEEP` | `/sleep-service/sleep/dailySleepSummariesByDate` | один `DailySleepDTO` | `calendarDate` |
| `HRV` | `/hrv-service/hrv/daily/{fromDate}/{toDate}` | один `HrvSummaryDTO` из `hrvSummaries` | `calendarDate` |
| `DAILY_SUMMARY` | `/usersummary-service/usersummary/daily` | `UserDailySummaryDto` целиком | `calendarDate` |
| `ACTIVITIES` | `/activitylist-service/activities/search/activities` | массив `SummarizedActivityDTO` за день | дата из `startTimeLocal` |

- День запрошен, данных нет: `null`, для тренировок `[]`. Строки нет вообще: день ещё не запрашивали.
- Периоды выбраны ради числа запросов: лимиты не опубликованы. Сон отдаётся до 31 дня за запрос. Сводка только по одному дню.
- `/usersummary-service/v2/dailysummaries` отдаёт до года сразу, но не используется: его `restingValue` при отсутствии пульса покоя подставляет минимальный пульс (так написано в Swagger). Это нарушило бы правило 1.

## 4. Соответствие колонок и полей (2026-12-25)

Имена и типы сверены со Swagger, кроме отмеченного.

| Колонка | Источник |
|---|---|
| `sleep_seconds` | `SLEEP.sleepTimeSeconds` (без дневного сна) |
| `sleep_score` | `SLEEP.sleepScores.overall.value`, **ключ `overall` не подтверждён** |
| `hrv_night_avg` | `HRV.lastNightAvg` |
| `resting_hr` | `DAILY_SUMMARY.restingHeartRate` |
| `stress_avg` | `DAILY_SUMMARY.averageStressLevel` |
| `body_battery_max`, `body_battery_min` | `DAILY_SUMMARY.bodyBatteryHighestValue`, `bodyBatteryLowestValue` |
| `steps` | `DAILY_SUMMARY.totalSteps` |
| `activities.*` | `ACTIVITIES.activityId`, `startTimeLocal`, `activityType.typeKey`, `duration`, `averageHR`, `maxHR` |

## 5. Синтетика (2026-12-25)

- 60 дней, 2026-02-15..2026-04-15. Особые дни стоят на одних датах при любом seed.
- Генератор пишет в `raw_payloads`, `daily_metrics` и `activities`, хотя владельцы у них разные. Это допустимо только для учебной базы: она помечена через `PRAGMA application_id`, а в базу без метки консольная команда писать отказывается.
- Отпечаток данных для seed 42 закреплён в `tests/test_synthetic.py`. Если он изменился, нужна запись здесь.

## 6. Таблицы бота для защиты от повторов (2026-12-25, миграция 0002)

По запросу чата 4, план это разрешает. Владелец обеих таблиц: bot.

- `bot_messages(date, kind, status, claimed_at, sent_at)`, ключ `(date, kind)`. `kind`: `report` или `no_data`. `status`: `sending` или `sent`, `sent_at` заполнен только у `sent`. Бот занимает строку до отправки. Если он упал между отправкой и отметкой, строка останется в `sending`: сообщение могло уйти, а могло и нет. Повторно его не посылать, потому что второй отчёт план запрещает. Исключение: если Telegram явно ответил ошибкой и сообщение точно не ушло, бот удаляет строку и может попробовать снова. Таймаут и обрыв связи явной ошибкой не считаются.
- `bot_updates(update_id, processed_at)`. Номер пишется в одной транзакции со строкой `journal`, поэтому повтор от Telegram не создаёт дубль.
- `sync_log` не подошёл: в нём нет уникальности по дню, а лишние строки испортили бы `/status`.
