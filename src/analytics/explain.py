"""Расчёт по шагам, чтобы его можно было повторить вручную."""

from analytics.algorithm import MetricResult, Result
from analytics.config import ALGO_VERSION, CONFIG, Config

TITLES = {
    "hrv_night_avg": "HRV за ночь, мс",
    "resting_hr": "Пульс покоя, уд/мин",
    "sleep_seconds": "Сон, секунды",
}


def _number(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _quantity(name: str, value: float) -> str:
    text = _number(value)
    if name == "sleep_seconds":
        minutes = round(value / 60)
        text += f" ({minutes // 60} ч {minutes % 60:02d} мин)"
    return text


def _metric_lines(name: str, metric: MetricResult, config: Config) -> list[str]:
    value = "нет данных" if metric.value is None else _quantity(name, metric.value)
    count = len(metric.history)
    lines = [f"  Значение за день: {value}", f"  Значений в окне: {count}, нужно {config.min_values}"]
    if metric.history:
        lines.append("  По дням: " + ", ".join(f"{d:%m-%d}={v}" for d, v in metric.history))
    if metric.baseline is None:
        return [*lines, "  Нормы нет: мало значений. Метрика не учитывается."]

    lines.append("  По возрастанию: " + " ".join(str(v) for v in sorted(v for _, v in metric.history)))
    lines.append(f"  Норма (медиана): {_quantity(name, float(metric.baseline))}")
    factor, base, limit = metric.rule.factor, _number(float(metric.baseline)), _number(metric.limit)
    if metric.rule.kind == "below_ratio":
        sign = "<"
        lines.append(f"  Граница: {factor} * {base} = {limit}")
    else:
        sign, operation = ("<", "-") if metric.rule.kind == "below_std" else (">", "+")
        std = _number(metric.std)
        mean = _number(sum(v for _, v in metric.history) / count)
        lines.append(f"  Стандартное отклонение (от среднего {mean}, делитель n-1 = {count - 1}): {std}")
        lines.append(f"  Граница: {base} {operation} {factor} * {std} = {limit}")
    if metric.value is None:
        return [*lines, "  Значения за день нет. Метрика не учитывается."]
    lines.append(f"  Отклонение от нормы: {metric.delta:+.2f}")
    answer = "да, ФЛАГ" if metric.flag else "нет, флага нет"
    return [*lines, f"  Проверка: {metric.value} {sign} {limit}? {answer}"]


def explain(result: Result, stored: str, config: Config = CONFIG) -> str:
    lines = [
        f"Дата: {result.day}",
        f"Вердикт: {result.verdict}",
        f"Алгоритм: {ALGO_VERSION}",
        f"Окно нормы: {result.window_from}..{result.window_to} ({config.window_days} дней, сам день не входит)",
    ]
    for step, (name, metric) in enumerate(result.metrics.items(), 1):
        lines += ["", f"{step}. {TITLES[name]} [{name}]", *_metric_lines(name, metric, config)]
    lines += [
        "",
        f"{len(result.metrics) + 1}. Вердикт",
        f"  Метрик со значением и нормой: {result.available}, нужно {config.min_metrics}",
        f"  Флагов: {result.flags}",
        f"  Правило: метрик меньше {config.min_metrics} -> no_data; флагов 0 -> go;"
        f" {config.rest_flags} и больше -> rest; иначе easy",
        f"  Итог: {result.verdict}",
        "",
        f"В таблице readiness: {stored}",
        "Числа округлены до сотых, сравнение идёт по точным. Это эвристика, а не медицинская оценка.",
    ]
    return "\n".join(lines)
