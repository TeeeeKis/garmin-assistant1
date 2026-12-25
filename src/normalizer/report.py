"""Таблица метрик по дням для сверки с Garmin Connect."""

import sqlite3
from datetime import date, timedelta

from normalizer.service import METRICS

EMPTY = "—"


def _cell(column: str, value: int | None) -> str:
    if value is None:
        return EMPTY
    if column == "sleep_seconds":  # Garmin Connect показывает часы и минуты
        return f"{value} ({value // 3600}:{value % 3600 // 60:02d})"
    return str(value)


def report(conn: sqlite3.Connection, days: int, end: date | None = None) -> str:
    """Последние `days` дней до `end`; по умолчанию до последнего дня в базе."""
    if end is None:
        last = conn.execute("SELECT max(date) FROM daily_metrics").fetchone()[0]
        if last is None:
            return "В daily_metrics нет ни одного дня."
        end = date.fromisoformat(last)
    period = [(end - timedelta(days=back)).isoformat() for back in reversed(range(days))]
    rows = {
        row["date"]: row
        for row in conn.execute(
            "SELECT * FROM daily_metrics WHERE date BETWEEN ? AND ?", (period[0], period[-1])
        )
    }

    table = [["date", *METRICS]]
    for day in period:
        row = rows.get(day)
        table.append([day, *(_cell(name, row[name] if row else None) for name in METRICS)])
    gaps = [sum(day not in rows or rows[day][name] is None for day in period) for name in METRICS]
    table.append(["пропуски", *(f"{gap}/{days} ({gap / days:.0%})" for gap in gaps)])

    widths = [max(len(line[index]) for line in table) for index in range(len(table[0]))]
    lines = [
        "  ".join(cell.rjust(width) for cell, width in zip(line, widths, strict=True))
        for line in table
    ]
    rule = "-" * len(lines[0])
    text = [f"Период {period[0]}..{period[-1]}, {EMPTY} = нет данных", ""]
    text += [lines[0], rule, *lines[1:-1], rule, lines[-1]]
    absent = [day for day in period if day not in rows]
    if absent:
        text += ["", f"Нет строки в базе: {', '.join(absent)}"]
    return "\n".join(text)
