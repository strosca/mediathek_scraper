from datetime import datetime

from app.autodl import due, parse_time, time_reached

CFG = {"enabled": True, "time": "06:00"}


def test_runs_once_per_day_after_time():
    assert not due(datetime(2026, 11, 30, 5, 59), CFG, "2026-11-29")
    assert due(datetime(2026, 11, 30, 6, 0), CFG, "2026-11-29")
    assert not due(datetime(2026, 11, 30, 6, 1), CFG, "2026-11-30")  # already ran today


def test_catches_up_after_downtime():
    # server was off at 06:00, comes back at 14:30 -> run once
    assert due(datetime(2026, 11, 30, 14, 30), CFG, "2026-11-28")
    assert due(datetime(2026, 11, 30, 14, 30), CFG, None)


def test_disabled_never_runs():
    assert not due(datetime(2026, 11, 30, 12, 0), {"enabled": False, "time": "06:00"}, None)


def test_parse_time():
    assert parse_time("23:45") == (23, 45)
    assert parse_time("25:00") == (6, 0)
    assert parse_time("quatsch") == (6, 0)
    assert parse_time(None) == (6, 0)


def test_time_reached_ignores_enabled():
    # maintenance shares the auto download time, also when the auto download is switched off
    off = {"enabled": False, "time": "06:00"}
    assert not time_reached(datetime(2026, 11, 30, 5, 59), off, None)
    assert time_reached(datetime(2026, 11, 30, 6, 0), off, "2026-11-29")
    assert not time_reached(datetime(2026, 11, 30, 7, 0), off, "2026-11-30")
