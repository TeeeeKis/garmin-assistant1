# garmin-assistant

Личный сервис: забирает метрики Garmin, хранит их в SQLite и каждое утро присылает в Telegram оценку восстановления.

`Garmin Personal API -> collector -> SQLite -> normalizer -> analytics -> bot`

Сейчас готов фундамент: схема базы, подключение, миграции и синтетические данные. Сервисов ещё нет.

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
python -m common.migrate                    # создать или обновить базу из DB_PATH
python -m common.synthetic --seed 42 --out data/synthetic --db data/synthetic/garmin.db
```

Секреты лежат только в `.env` (образец: `.env.example`). Решения по схеме: [DECISIONS.md](DECISIONS.md). Сдачи этапов: [handoff/](handoff/).
