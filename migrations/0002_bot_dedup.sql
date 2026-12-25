-- Защита бота от повторов. Запрос чата 4, решение 6 в DECISIONS.md.

-- Владелец: bot. Строка занимается до отправки, поэтому перезапуск не пошлёт второе сообщение.
CREATE TABLE IF NOT EXISTS bot_messages (
    date       TEXT NOT NULL CHECK (date IS date(date)),
    kind       TEXT NOT NULL CHECK (kind IN ('report', 'no_data')),
    status     TEXT NOT NULL CHECK (status IN ('sending', 'sent')),
    claimed_at TEXT NOT NULL CHECK (claimed_at GLOB '????-??-??T??:??:??Z'),
    sent_at    TEXT CHECK (sent_at GLOB '????-??-??T??:??:??Z'),
    PRIMARY KEY (date, kind),
    -- Время отправки есть только у отправленных
    CHECK ((status = 'sent') = (sent_at IS NOT NULL))
) STRICT;

-- Владелец: bot. Обработанные update_id из Telegram.
CREATE TABLE IF NOT EXISTS bot_updates (
    update_id    INTEGER PRIMARY KEY,
    processed_at TEXT NOT NULL CHECK (processed_at GLOB '????-??-??T??:??:??Z')
) STRICT;
