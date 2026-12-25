"""Вывод консольных команд."""

import sys


def use_utf8_output() -> None:
    """Печатать в UTF-8 при любой кодировке системы.

    Если вывод идёт в файл или канал, Windows берёт cp1252, и print с кириллицей
    падает с UnicodeEncodeError.
    """
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
