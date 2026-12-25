"""Все тексты бота. Обычный текст без разметки, поэтому экранировать нечего."""

from datetime import date, datetime

from bot.climb import Climb
from bot.data import HRV, RESTING_HR, SLEEP, Metric, Readiness, SyncStatus, WeekDay

VERDICTS = {"go": "на полную", "easy": "легко", "rest": "отдых", "no_data": "мало данных"}
WEEKDAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
REASONS = {
    SLEEP: "сон короче нормы",
    HRV: "HRV ниже нормы",
    RESTING_HR: "пульс покоя выше нормы",
}
# В ответе заметка обрезается, чтобы он влез в одно сообщение. В базе она целиком.
NOTE_LIMIT = 200
CLIMB_EXAMPLE = "Пример: /climb V5 7 заметка"

NO_NIGHT_DATA = "К 11:00 данных за ночь нет.\nПроверьте, синхронизировались ли часы с Garmin Connect."
NO_VERDICT = "Вердикта за сегодня ещё нет."
BROKEN_REASONS = "Не удалось прочитать расчёт за этот день."
COMMAND_FAILED = "Не удалось выполнить команду. Попробуйте ещё раз."
HELP = (
    "/today: вердикт и метрики за сегодня\n"
    "/week: последние 7 дней\n"
    "/climb V5 7 заметка: записать болдеринг, нагрузка от 1 до 10\n"
    "/status: последняя синхронизация"
)


def report(readiness: Readiness) -> str:
    """Утренний отчёт и ответ на /today. Не больше 6 строк, первая вердикт."""
    metrics = readiness.metrics
    lines = [
        _capital(VERDICTS[readiness.verdict]),
        _metric_line("Сон", metrics[SLEEP], _duration),
        _metric_line("HRV", metrics[HRV], lambda value: f"{_number(value)} мс"),
        _metric_line("Пульс покоя", metrics[RESTING_HR], _number),
    ]
    reasons = [text for name, text in REASONS.items() if metrics[name].flag]
    if reasons and readiness.verdict in ("easy", "rest"):
        lines.append("Причина: " + ", ".join(reasons))
    return "\n".join(lines)


def week(days: list[WeekDay]) -> str:
    return "\n".join(_week_line(day) for day in days)


def status(sync: SyncStatus, now: datetime) -> str:
    if sync.last_ok:
        text = f"Последняя успешная синхронизация: {_moment(sync.last_ok, now)}."
    else:
        text = "Успешной синхронизации ещё не было."
    if sync.last_failed:
        text += f"\nПоследняя попытка не удалась: {_moment(sync.last_failed, now)}."
    return text


def climb_saved(climb: Climb, day: date) -> str:
    text = f"Записал за {day:%d.%m}: {climb.grade}, нагрузка {climb.rpe} из 10."
    if not climb.note:
        return text
    cut = climb.note[:NOTE_LIMIT] + ("…" if len(climb.note) > NOTE_LIMIT else "")
    return f"{text}\nЗаметка: {cut}"


def climb_rejected(error: str) -> str:
    return f"Не записал: {error}\n{CLIMB_EXAMPLE}"


def _metric_line(name: str, metric: Metric, show) -> str:
    if metric.value is None:
        return f"{name}: нет данных"
    if metric.norm is None:
        return f"{name}: {show(metric.value)}, нормы пока нет"
    line = f"{name}: {show(metric.value)}, норма {show(metric.norm)}"
    if metric.deviation is None:
        return line
    size = show(abs(metric.deviation))
    if size == show(0):
        return f"{line} (как обычно)"
    return f"{line} ({'+' if metric.deviation > 0 else '−'}{size})"


def _week_line(day: WeekDay) -> str:
    title = f"{WEEKDAYS[day.day.weekday()]} {day.day:%d.%m}"
    verdict = VERDICTS[day.verdict] if day.verdict else "нет вердикта"
    values = [
        ("сон", None if day.sleep_seconds is None else _duration(day.sleep_seconds)),
        ("HRV", day.hrv),
        ("пульс", day.resting_hr),
    ]
    known = [f"{name} {value}" for name, value in values if value is not None]
    return f"{title}: {verdict}. " + (_capital(", ".join(known)) if known else "Нет данных")


def _duration(seconds: float) -> str:
    hours, minutes = divmod(round(seconds / 60), 60)
    return f"{hours} ч {minutes} мин" if hours else f"{minutes} мин"


def _number(value: float) -> str:
    return f"{value:.1f}".removesuffix(".0").replace(".", ",")


def _moment(moment: datetime, now: datetime) -> str:
    days = (now.date() - moment.date()).days
    day = {0: "сегодня", 1: "вчера"}.get(days, f"{moment:%d.%m.%Y}")
    return f"{day} в {moment:%H:%M}"


def _capital(text: str) -> str:
    return text[:1].upper() + text[1:]
