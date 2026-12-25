"""Пороги алгоритма. Это стартовая эвристика, а не медицинская норма.

Изменили любое число: поднимите ALGO_VERSION, иначе старые и новые вердикты
в readiness будет не отличить. За этим следит tests/test_analytics.py.
"""

from dataclasses import dataclass
from decimal import Decimal

ALGO_VERSION = "v1"


@dataclass(frozen=True)
class Rule:
    """Когда метрика получает флаг. На самой границе флага нет.

    below_std:   значение < норма - factor * стандартное отклонение
    above_std:   значение > норма + factor * стандартное отклонение
    below_ratio: значение < factor * норма
    """

    kind: str
    factor: Decimal


@dataclass(frozen=True)
class Config:
    window_days: int = 30  # календарные дни до даты, сам день не входит
    min_values: int = 14  # меньше значений метрики в окне: нормы нет
    min_metrics: int = 2  # меньше метрик со значением и нормой: no_data
    rest_flags: int = 2  # столько флагов и больше: rest; меньше, но не ноль: easy
    # Decimal, а не float: граница 85% должна быть точной.
    hrv: Rule = Rule("below_std", Decimal("1"))
    resting_hr: Rule = Rule("above_std", Decimal("1"))
    sleep: Rule = Rule("below_ratio", Decimal("0.85"))

    @property
    def rules(self) -> dict[str, Rule]:
        """Колонка daily_metrics -> правило."""
        return {
            "hrv_night_avg": self.hrv,
            "resting_hr": self.resting_hr,
            "sleep_seconds": self.sleep,
        }


CONFIG = Config()
