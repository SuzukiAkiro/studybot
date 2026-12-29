from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from studybot.icloud import ical, make_ics
from studybot.parsers import parse
from studybot.settings import Settings


@pytest.mark.parametrize("timezone", [None, ""])
def test_default_events_use_moscow_time(monkeypatch, timezone):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:fake")
    monkeypatch.setenv("CALDAV_USERNAME", "test@example.invalid")
    monkeypatch.setenv("CALDAV_APP_PASSWORD", "abcd-abcd-abcd-abcd")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "123")
    monkeypatch.setenv("DATABASE_URL", "sqlite:///data/test.sqlite3")
    if timezone is None:
        monkeypatch.delenv("TIMEZONE", raising=False)
    else:
        monkeypatch.setenv("TIMEZONE", timezone)

    zone = Settings.from_env().zone
    assert zone == ZoneInfo("Europe/Moscow")
    data = "Дата;Время;Предмет\n2026-12-07;09:00–10:30;Монтаж\n".encode()
    (lesson,) = parse(data, ".csv", zone).lessons
    (event,) = ical(make_ics(lesson, zone, "test-uid", "test-op")).walk("VEVENT")
    assert event.decoded("DTSTART") == datetime(2026, 12, 7, 6, 0, tzinfo=UTC)
    assert event.decoded("DTEND") == datetime(2026, 12, 7, 7, 30, tzinfo=UTC)
