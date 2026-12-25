import pytest

from common.db import connect
from common.migrate import migrate
from common.synthetic import generate, load_metrics, load_raw


@pytest.fixture
def db(tmp_path):
    """Пустая база со схемой."""
    conn = connect(tmp_path / "test.db")
    migrate(conn)
    yield conn
    conn.close()


@pytest.fixture(scope="session")
def dataset():
    return generate(seed=42)


@pytest.fixture
def raw_db(db, dataset):
    """База с raw_payloads: вход для normalizer."""
    load_raw(db, dataset)
    return db


@pytest.fixture
def metrics_db(db, dataset):
    """База с daily_metrics и activities: вход для analytics и bot."""
    load_metrics(db, dataset)
    return db
