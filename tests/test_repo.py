import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def ignored(path):
    # --no-index: проверяем сами правила, даже если файл уже кто-то добавил
    return subprocess.run(
        ["git", "check-ignore", "--no-index", "-q", path], cwd=ROOT
    ).returncode == 0


@pytest.mark.skipif(
    not shutil.which("git") or not (ROOT / ".git").exists(), reason="нужен git-репозиторий"
)
def test_secrets_and_databases_are_ignored():
    for path in (
        ".env", ".env.local", "data/garmin.db", "data/garmin.db-wal", "data/garmin.db-shm",
        "garmin.db", "src/x.sqlite3", "backup/garmin.sqlite", "data/synthetic/raw_payloads.json",
    ):
        assert ignored(path), path
    for path in (".env.example", "migrations/0001_init.sql", "tests/fixtures/swagger_fields.json"):
        assert not ignored(path), path


def test_env_example_has_no_secrets():
    secrets = {"GARMIN_PERSONAL_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"}
    lines = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    values = dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))
    assert secrets <= set(values)
    assert all(values[name] == "" for name in secrets)
