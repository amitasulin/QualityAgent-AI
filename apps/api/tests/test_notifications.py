"""Due-date classification for in-app notifications (no database required)."""
from datetime import date

from app.api.v1.notifications import classify_due

TODAY = date(2026, 11, 28)


def test_past_due_is_overdue_with_negative_days():
    assert classify_due(date(2026, 11, 20), TODAY) == ("overdue", -8)


def test_today_and_next_week_are_due_soon():
    assert classify_due(TODAY, TODAY) == ("due_soon", 0)
    assert classify_due(date(2026, 12, 5), TODAY) == ("due_soon", 7)


def test_later_dates_are_not_notified():
    assert classify_due(date(2026, 12, 6), TODAY) is None
    assert classify_due(date(2027, 1, 1), TODAY, soon_days=3) is None
