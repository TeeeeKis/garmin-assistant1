# garmin-assistant

Личный сервис: забирает метрики Garmin, хранит их в SQLite и каждое утро присылает в Telegram оценку восстановления.

`Garmin Personal API -> collector -> SQLite -> normalizer -> analytics -> bot`

Готов фундамент: схема базы, подключение, миграции и синтетические данные. Готов сборщик данных Garmin.

## Установка и тесты

Нужен Python 3.12 или новее.

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
pytest
```

## Команды

```bash
collector check                             # проверить ключ Garmin
collector sync                              # забрать последние 3 дня
collector sync --days 7 --show              # 7 дней и таблица для сверки
collector backfill --from 2026-01-01        # история, повторный запуск продолжает
python -m common.migrate                    # создать или обновить базу из DB_PATH
python -m common.synthetic --seed 42 --out data/synthetic --db data/synthetic/garmin.db
```

Секреты лежат только в `.env` (образец: `.env.example`). Решения по схеме: [DECISIONS.md](DECISIONS.md). Сдачи этапов: [handoff/](handoff/).
