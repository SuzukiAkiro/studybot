from dataclasses import replace
from datetime import UTC, date, datetime, time
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

import httpx
import pytest
from icalendar import Alarm

from studybot import icloud, store
from studybot.icloud import CalendarError, ICloud, ical, make_ics
from studybot.importer import Importer
from studybot.models import Lesson, Schedule
from studybot.store import StateError, Store

HOST = "https://p11-caldav.icloud.com"
PATH = "/user/calendars/study/"
ZONE = ZoneInfo("Asia/Yekaterinburg")
LESSON = Lesson(
    date(2026, 12, 7), time(1, 30), time(3), "Монтаж", "Иванов", "42", "лист, строка 2", ""
)


def multi(*rows):
    return httpx.Response(
        207,
        text=(
            '<D:multistatus xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
            + "".join(
                f"<D:response><D:href>{href}</D:href><D:propstat><D:prop>{prop}</D:prop>"
                "<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>"
                for href, prop in rows
            )
            + "</D:multistatus>"
        ),
    )


class Server:
    def __init__(self):
        self.events = {}
        self.etags = {}
        self.writes = []
        self.requests = []
        self.study_calendars = 1
        self.offline = False
        self.drop_after = None
        self.race = False

    def __call__(self, request):
        path = request.url.path
        self.requests.append((request.method, str(request.url)))
        assert request.headers["Authorization"].startswith("Basic ")
        if self.offline:
            raise httpx.ReadTimeout("sensitive message should not be logged", request=request)
        if request.method == "PROPFIND":
            if path == "/":
                assert request.url.host == "caldav.icloud.com"
                assert b"current-user-principal" in request.content
                return httpx.Response(301, headers={"Location": HOST + "/discovery"})
            if path == "/discovery":
                return multi(
                    (
                        path,
                        "<D:current-user-principal><D:href>/user/principal/</D:href></D:current-user-principal>",
                    )
                )
            if path == "/user/principal/":
                return multi(
                    (
                        path,
                        "<C:calendar-home-set><D:href>/user/calendars/</D:href></C:calendar-home-set>",
                    )
                )
            assert request.headers["Depth"] == "1"
            entries = [
                (
                    path,
                    "<D:resourcetype><D:collection/></D:resourcetype><D:displayname>Учёба</D:displayname>",
                )
            ]
            for i in range(self.study_calendars):
                entries.append(
                    (
                        PATH if not i else PATH + "second/",
                        "<D:resourcetype><C:calendar/></D:resourcetype><D:displayname>Учёба</D:displayname>",
                    )
                )
            return multi(*entries)
        if request.method == "REPORT":
            assert (
                b"calendar-query" in request.content
                and b"expand" in request.content
                and b"time-range" in request.content
            )
            return multi(
                *[
                    (href, f"<C:calendar-data>{escape(value)}</C:calendar-data>")
                    for href, value in self.events.items()
                ]
            )
        if request.method == "GET":
            return (
                httpx.Response(200, text=self.events[path], headers={"ETag": self.etags[path]})
                if path in self.events
                else httpx.Response(404)
            )
        assert request.method == "PUT"
        assert not self.race or path in self.events
        if path in self.events:
            if request.headers.get("If-Match") != self.etags[path] or self.race:
                return httpx.Response(412)
        else:
            assert request.headers["If-None-Match"] == "*"
        self.writes.append(path)
        self.events[path] = request.content.decode()
        self.etags[path] = f'"v{len(self.writes)}"'
        if self.drop_after == len(self.writes):
            self.offline = True
            raise httpx.ReadTimeout("lost PUT response", request=request)
        return httpx.Response(201)


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(icloud.time, "sleep", lambda seconds: None)
    server = Server()
    with_client = ICloud(
        "test@invalid.test", "not-used", ZONE, transport=httpx.MockTransport(server)
    )
    with_client.discover()
    db = Store(tmp_path / "test.db")
    db.initialize()
    try:
        yield server, Importer(db, with_client)
    finally:
        with_client.close()


def stage(app, *lessons):
    return app.store.stage(100, 101, app.scope, Schedule(list(lessons), []))


def test_confirm_duplicate_upload_and_callback(app):
    server, importer = app
    token = stage(importer, LESSON)
    assert not server.writes
    with pytest.raises(StateError, match="недоступно"):
        importer.confirm(token, 200, 101, "add")
    with pytest.raises(StateError, match="недоступно"):
        importer.confirm(token, 100, 201, "add")
    assert not server.writes
    assert importer.confirm(token, 100, 101, "add")[0].added == 1
    assert importer.confirm(token, 100, 101, "add")[0].added == 1
    assert importer.confirm(stage(importer, LESSON), 100, 101, "add")[0].skipped == 1
    assert len(server.writes) == 1
    event = ical(server.events[server.writes[0]]).walk("VEVENT")[0]
    assert event.decoded("DTSTART") == datetime(2026, 12, 6, 20, 30, tzinfo=UTC)
    with importer.store.connect() as db:
        row = db.execute("SELECT * FROM links").fetchone()
        assert row["uid"] == event["UID"] and row["lesson_key"] == LESSON.key


def test_update_manual_event_preserves_uid_notes_and_alarms(app):
    server, importer = app
    path = PATH + "existing.ics"
    cal = ical(
        make_ics(
            replace(LESSON, room="20", subject="МОНТАЖ", teacher=""), ZONE, "manual-uid", "other-op"
        )
    )
    event = cal.walk("VEVENT")[0]
    event.pop("DTEND")
    event.add("DURATION", LESSON.interval(ZONE)[1] - LESSON.interval(ZONE)[0])
    event.add("DESCRIPTION", "Важная заметка")
    event.add("CATEGORIES", ["Учёба"])
    alarm = Alarm()
    alarm.add("ACTION", "DISPLAY")
    event.add_component(alarm)
    server.events[path] = cal.to_ical().decode()
    server.etags[path] = '"manual"'
    new = replace(LESSON, start=time(10), end=time(12))
    result, retry = importer.confirm(stage(importer, LESSON, new), 100, 101, "update")
    assert retry is None and result.added == result.updated == 1
    actual = ical(server.events[path]).walk("VEVENT")[0]
    assert str(actual["UID"]) == "manual-uid"
    assert str(actual["LOCATION"]) == "42"
    assert str(actual["DESCRIPTION"]) == "Важная заметка\nПреподаватель: Иванов"
    assert actual["CATEGORIES"].cats == ["Учёба"]
    assert "DURATION" not in actual and "DTEND" in actual and actual.walk("VALARM")
    assert importer.confirm(stage(importer, LESSON), 100, 101, "update")[0].skipped == 1
    assert len(server.writes) == 2


def test_conflicts_no_automatic_writes(app):
    server, importer = app
    for n in (1, 2):
        path = f"{PATH}{n}.ics"
        server.events[path] = make_ics(LESSON, ZONE, str(n), "other")
        server.etags[path] = '"v1"'
    report, _ = importer.confirm(stage(importer, LESSON), 100, 101, "add")
    assert report.conflicts == report.skipped == 1
    assert "несколько совпадающих" in report.details[0].reason
    server.events.pop(PATH + "2.ics")
    server.race = True
    report, _ = importer.confirm(stage(importer, replace(LESSON, room="43")), 100, 101, "update")
    assert "изменено после проверки" in report.details[0].reason and not server.writes


def test_recurring_match_is_not_updated(app):
    server, importer = app
    path = PATH + "recurring.ics"
    cal = ical(make_ics(LESSON, ZONE, "recurring", "other-op"))
    cal.walk("VEVENT")[0].add("RECURRENCE-ID", LESSON.interval(ZONE)[0])
    server.events[path] = cal.to_ical().decode()
    server.etags[path] = '"v1"'
    report, _ = importer.confirm(stage(importer, replace(LESSON, room="43")), 100, 101, "update")
    assert "Повторяющееся событие" in report.details[0].reason
    assert not server.writes


def test_retry_after_uncertain_write_and_restart(app):
    server, importer = app
    token = stage(
        importer, LESSON, replace(LESSON, subject="Сольфеджио"), replace(LESSON, subject="Кино")
    )
    server.drop_after = 2
    report, retry = importer.confirm(token, 100, 101, "update")
    assert report.added == 1 and report.pending == 2 and retry == "update"
    assert len(server.writes) == 2
    with pytest.raises(StateError, match="Режим уже выбран"):
        importer.confirm(token, 100, 101, "add")
    server.offline = False
    db = Store(importer.store.path)
    db.initialize()
    resumed = Importer(db, importer.calendar)
    report, retry = resumed.confirm(token, 100, 101, "update")
    assert report.added == 3 and not report.pending and retry is None
    assert len(server.writes) == 3


def test_expiry_and_cancel(app, monkeypatch):
    server, importer = app
    token = stage(importer, LESSON)
    assert importer.confirm(token, 100, 101, "cancel")[0].cancelled
    assert importer.confirm(token, 100, 101, "add")[0].cancelled
    token = stage(importer, LESSON)
    later = store.time.time() + store.TTL + 1
    monkeypatch.setattr(store.time, "time", lambda: later)
    with pytest.raises(StateError, match="истёк"):
        importer.confirm(token, 100, 101, "add")
    assert not server.writes


@pytest.mark.parametrize("count", [0, 2])
def test_discovery_ambiguous_or_missing(app, count):
    server, importer = app
    server.study_calendars = count
    with pytest.raises(CalendarError, match=f"найдено: {count}"):
        importer.calendar.discover()
    assert not server.writes


def test_discovery_does_not_send_credentials_to_external_hosts():
    requests = []

    def redirect(request):
        requests.append(request)
        return httpx.Response(302, headers={"Location": "https://other.invalid/dav/"})

    client = ICloud("test@invalid.test", "not-used", ZONE, transport=httpx.MockTransport(redirect))
    try:
        with pytest.raises(CalendarError, match="недопустимый адрес"):
            client.discover()
        assert len(requests) == 1
    finally:
        client.close()
