from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from common import timeutil


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        # Зимой Берлин = UTC+1, летом UTC+2: около полуночи день уже следующий.
        (datetime(2026, 1, 10, 23, 30, tzinfo=UTC), date(2026, 1, 11)),
        (datetime(2026, 7, 10, 22, 30, tzinfo=UTC), date(2026, 7, 11)),
        (datetime(2026, 1, 10, 22, 30, tzinfo=UTC), date(2026, 1, 10)),
    ],
)
def test_local_today_is_berlin_day(monkeypatch, moment, expected):
    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment.astimezone(tz)

    monkeypatch.setattr(timeutil, "datetime", FrozenDatetime)
    assert timeutil.local_today() == expected


def test_to_utc_iso_converts_to_utc():
    summer = datetime(2026, 7, 11, 0, 30, tzinfo=timeutil.LOCAL_TZ)
    assert timeutil.to_utc_iso(summer) == "2026-07-10T22:30:00Z"
    west = datetime(2026, 1, 10, 20, 0, tzinfo=timezone(timedelta(hours=-5)))
    assert timeutil.to_utc_iso(west) == "2026-01-11T01:00:00Z"


def test_to_utc_iso_refuses_naive_time():
    with pytest.raises(ValueError):
        timeutil.to_utc_iso(datetime(2026, 1, 10, 12, 0))
