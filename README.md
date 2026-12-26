# garmin-assistant

Личный сервис: забирает метрики Garmin, хранит их в SQLite и каждое утро присылает в Telegram оценку восстановления.

`Garmin Personal API -> collector -> SQLite -> normalizer -> analytics -> bot`

Все части готовы. На сервере они работают в Docker Compose, три контейнера из одного образа:

| Контейнер | Что делает |
|---|---|
| `pipeline` | раз в 4 часа: `collector`, затем `normalizer`, затем `analytics` |
| `bot` | отвечает на команды и шлёт утренний отчёт |
| `guard` | ежедневный бэкап, предупреждения о синхронизации и о сроке ключа |

## Пробный запуск без ключей

Garmin и Telegram поддельные, данные синтетические, выхода в интернет у контейнеров нет. Подходит для Linux, macOS и Windows с Docker Desktop.

Три условия, чтобы не задеть настоящий сервис:

1. Запускайте из новой папки, в которой нет файла `.env`.
2. Пишите `--env-file trial/trial.env` в каждой команде.
3. В конце удалите пробный запуск командой `down -v`, она ниже.

```bash
docker compose --env-file trial/trial.env up -d --build
docker compose --env-file trial/trial.env ps
docker compose --env-file trial/trial.env logs mock
```

В журнале `mock` видно всё, что бот отправил бы в Telegram. Утренний отчёт появляется примерно через минуту. После 11:00 перед ним может прийти сообщение «К 11:00 данных за ночь нет»: бот запускается раньше, чем собраны данные. Написать боту:

```bash
docker compose --env-file trial/trial.env exec mock python /trial/mock_server.py say "/status"
```

Удалить пробный запуск вместе с его базой: `docker compose --env-file trial/trial.env down -v`. Настоящую базу это не затрагивает: у пробного запуска своё имя `garmin-trial`.

## Установка на сервер

Нужен любой постоянно включённый Linux. Команды выполняются по порядку.

1. Docker и автозапуск при включении сервера:

```bash
curl -fsSL https://get.docker.com | sudo sh
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"    # затем выйдите и войдите снова
docker compose version
```

2. Код и настройки:

```bash
git clone https://github.com/TeeeeKis/garmin-assistant1
cd garmin-assistant1
install -m 600 .env.example .env
nano .env
stat -c %a .env                    # должно быть 600
```

Заполните ключ Garmin, дату его истечения, токен бота и chat_id. Значение со знаком `$` или `#` возьмите в одинарные кавычки.

3. Данные. Сделайте это до запуска бота: отчёт уходит один раз в день, без истории он будет без нормы. Первый вариант, загрузить историю из Garmin:

```bash
docker compose up -d --build pipeline
docker compose exec pipeline collector backfill --from 2026-10-01
docker compose exec pipeline ops pipeline --once
```

Второй вариант, перенести готовую базу. На старом компьютере в папке проекта `python -m ops backup` создаст файл в `data/backups`. Скопируйте его на сервер в папку проекта и выполните (имя файла своё):

```bash
docker compose build
docker compose run --rm -T guard sh -c 'cat > /backups/import.db' < garmin-2026-12-26.db
docker compose run --rm guard ops restore /backups/import.db --to /data/garmin.db
docker compose run --rm guard rm /backups/import.db
rm garmin-2026-12-26.db
```

4. Остановите бота на других компьютерах: два бота с одним токеном мешают друг другу. Затем запустите всё:

```bash
docker compose up -d --build
docker compose ps                  # три контейнера, состояние Up
docker compose logs --tail 50
```

5. Проверьте перезагрузку: `sudo reboot`, через пару минут снова `docker compose ps` и `/status` в Telegram.

## Обслуживание

```bash
docker compose logs -f pipeline                  # журнал
docker compose exec pipeline ops pipeline --once # синхронизация сейчас
docker compose up -d                             # применить изменения .env
git pull && docker compose up -d --build         # обновить код
docker compose stop                              # остановить; сам не поднимется до up -d
```

Не запускайте `docker compose down -v`: ключ `-v` удаляет базу и бэкапы.

- **Нет сети.** Контейнеры продолжают работать, цепочка пробует снова в следующий раз по расписанию. После простоя пропущенные дни находятся по базе и загружаются сами, но не старше 90 дней. Более старые: `docker compose exec pipeline collector backfill --from ДАТА`.
- **Непонятный день.** Если Garmin отвечает за какой-то день непонятно, остальные дни сохраняются и цепочка идёт дальше. Этот день не записывается и запрашивается снова: сначала вместе со всеми, потом отдельно, не чаще раза в 6 часов.
- **Предупреждения.** Сообщение приходит, если успешной синхронизации нет 24 часа, и повторяется раз в сутки. О ключе бот напоминает один раз, за 7 дней до даты `GARMIN_KEY_EXPIRES_ON`, после 9:00.
- **Ошибка 429.** Garmin ограничивает число запросов, лимит не опубликован. Одна цепочка это 6 запросов, раз в 4 часа это 36 в сутки. Интервал задаёт `SYNC_EVERY_HOURS` в `.env`, от 1 до 12: реже, если 429 повторяется, чаще, если отчёт нужен раньше. Раз в час это 144 запроса.

## Бэкап и восстановление

Бэкап создаётся каждый день в 3:30 по Берлину, хранится 14 копий. Каждая проверяется: целостность и число строк.

```bash
docker compose exec guard ls -l /backups
docker compose exec guard ops backup
# Проверка: восстановить в отдельный файл, рабочая база не меняется
docker compose exec guard ops restore latest --to /tmp/check.db
# Забрать копию с сервера
docker compose cp guard:/backups/garmin-2026-12-26.db .
```

Копии лежат на том же диске, что и база. От поломки диска спасёт только копия в другом месте.

Вернуть рабочую базу из бэкапа:

```bash
docker compose stop
docker compose run --rm guard ops restore latest --to /data/garmin.db --replace
docker compose up -d
```

Пока работает хотя бы один сервис, команда откажется заменять базу. Прежняя база остаётся рядом под именем `garmin.db.before-…`. Вместо `latest` можно указать файл, например `/backups/garmin-2026-12-20.db`.

## Разработка и тесты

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
normalizer run                              # сырые данные -> метрики
analytics run                               # вердикты
bot run                                     # бот
python -m common.migrate                    # создать или обновить базу из DB_PATH
python -m common.synthetic --seed 42 --out data/synthetic --db data/synthetic/garmin.db
```

Секреты лежат только в `.env` (образец: `.env.example`). Решения по схеме: [DECISIONS.md](DECISIONS.md). Сдачи этапов: [handoff/](handoff/).
