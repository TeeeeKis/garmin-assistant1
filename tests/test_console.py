import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize("module", ["common.migrate", "common.synthetic"])
def test_cyrillic_output_with_windows_encoding(tmp_path, module):
    """Вывод в канал на Windows идёт в cp1252, где кириллицы нет."""
    result = subprocess.run(
        [sys.executable, "-m", module, "--db", str(tmp_path / "test.db")],
        capture_output=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"},
    )
    assert result.returncode == 0, result.stderr
    assert "верси" in result.stdout or "База" in result.stdout
