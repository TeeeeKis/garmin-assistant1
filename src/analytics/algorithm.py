"""Расчёт вердикта. Чистые функции: ни базы, ни часов."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from fractions import Fraction
from math import sqrt
from statistics import median, variance
from typing import Any

from analytics.config import CONFIG, Config, Rule

# День -> {колонка: значение или None}
Metrics = Mapping[date, Mapping[str, int | None]]


@dataclass(frozen=True)
class MetricResult:
    rule: Rule
    value: int | None
    history: tuple[tuple[date, int], ...]  # известные значения в окне
    baseline: Fraction | None  # медиана; None, если значений мало
    var: Fraction | None  # выборочная дисперсия, делитель n - 1
    flag: bool | None  # None = метрика недоступна

    @property
    def status(self) -> str:
        if self.value is None:
            return "no_value"
        if self.baseline is None:
            return "no_baseline"
        return "flag" if self.flag else "ok"

    @property
    def std(self) -> float | None:
        return None if self.var is None else sqrt(self.var)

    @property
    def limit(self) -> float | None:
        """Граница флага."""
        if self.baseline is None:
            return None
        factor = float(self.rule.factor)
        if self.rule.kind == "below_ratio":
            return factor * float(self.baseline)
        sign = -1 if self.rule.kind == "below_std" else 1
        return float(self.baseline) + sign * factor * self.std

    @property
    def delta(self) -> float | None:
        """Отклонение значения от нормы."""
        if self.value is None or self.baseline is None:
            return None
        return float(self.value - self.baseline)


@dataclass(frozen=True)
class Result:
    day: date
    window_from: date
    window_to: date
    metrics: dict[str, MetricResult]
    verdict: str

    @property
    def available(self) -> int:
        return sum(metric.flag is not None for metric in self.metrics.values())

    @property
    def flags(self) -> int:
        return sum(metric.flag is True for metric in self.metrics.values())


def is_flagged(rule: Rule, value: int, baseline: Fraction, var: Fraction) -> bool:
    factor = Fraction(rule.factor)
    if rule.kind == "below_ratio":
        return value < factor * baseline
    if rule.kind == "below_std":
        excess = baseline - value
    elif rule.kind == "above_std":
        excess = value - baseline
    else:
        raise ValueError(f"неизвестное правило: {rule.kind}")
    # Сравниваем квадраты: корень округляется, и граница перестала бы быть точной.
    return excess > 0 and excess**2 > factor**2 * var


def evaluate(metrics: Metrics, day: date, config: Config = CONFIG) -> Result:
    """Вердикт за день. Из metrics берутся только сам день и окно перед ним."""
    window = [day - timedelta(days=n) for n in range(config.window_days, 0, -1)]
    results = {}
    for name, rule in config.rules.items():
        value = metrics.get(day, {}).get(name)
        history = tuple(
            (past, known)
            for past in window
            if (known := metrics.get(past, {}).get(name)) is not None
        )
        baseline = var = flag = None
        if len(history) >= config.min_values:
            known_values = [Fraction(known) for _, known in history]
            baseline, var = median(known_values), variance(known_values)
            if value is not None:
                flag = is_flagged(rule, value, baseline, var)
        results[name] = MetricResult(rule, value, history, baseline, var, flag)

    result = Result(day, window[0], window[-1], results, "no_data")
    if result.available < config.min_metrics:
        verdict = "no_data"
    elif result.flags >= config.rest_flags:
        verdict = "rest"
    else:
        verdict = "easy" if result.flags else "go"
    return Result(day, window[0], window[-1], results, verdict)


def _rounded(number: float | None) -> float | None:
    return None if number is None else round(number, 2)


def reasons(result: Result, config: Config = CONFIG) -> dict[str, Any]:
    """Содержимое reasons_json. Формат описан в handoff/3.md, его читает bot."""
    return {
        "window": {
            "from": result.window_from.isoformat(),
            "to": result.window_to.isoformat(),
            "min_values": config.min_values,
        },
        "available": result.available,
        "flags": result.flags,
        "metrics": {
            name: {
                "status": metric.status,
                "value": metric.value,
                "baseline": _rounded(metric.baseline and float(metric.baseline)),
                "delta": _rounded(metric.delta),
                "std": _rounded(metric.std),
                "limit": _rounded(metric.limit),
                "n": len(metric.history),
                "rule": metric.rule.kind,
                "factor": float(metric.rule.factor),
            }
            for name, metric in result.metrics.items()
        },
    }
