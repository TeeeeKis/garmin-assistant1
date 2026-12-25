"""Разбор команды /climb V5 7 заметка."""

import re
from dataclasses import dataclass

MAX_GRADE = 17


class ClimbError(ValueError):
    """Текст ошибки показывается пользователю."""


@dataclass(frozen=True)
class Climb:
    grade: str
    rpe: int
    note: str | None  # None, если заметки нет


def parse_climb(arguments: str) -> Climb:
    parts = arguments.split(maxsplit=2)
    if not parts:
        raise ClimbError("нужны категория и нагрузка.")
    # С русской клавиатуры легко набрать «В5» кириллицей.
    grade = parts[0].upper().replace("В", "V")
    match = re.fullmatch(r"V([0-9]{1,2})", grade)
    if not match or int(match[1]) > MAX_GRADE:
        raise ClimbError(f"категория должна быть от V0 до V{MAX_GRADE}.")
    if len(parts) < 2:
        raise ClimbError("не хватает нагрузки от 1 до 10.")
    if not re.fullmatch(r"[1-9]|10", parts[1]):
        raise ClimbError("нагрузка должна быть целым числом от 1 до 10.")
    note = parts[2].strip() if len(parts) == 3 else ""
    return Climb(f"V{int(match[1])}", int(parts[1]), note or None)
