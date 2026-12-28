import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urljoin, urlsplit
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

import httpx
from caldav.elements import cdav, dav
from defusedxml.ElementTree import fromstring
from icalendar import Calendar, Event

from .models import Lesson, normalize

ORIGIN = "https://caldav.icloud.com/"
NAME = "Учёба"
NS = {"d": "DAV:", "c": "urn:ietf:params:xml:ns:caldav"}
TRANSIENT = {408, 425, 429, 500, 502, 503, 504}
OP = "X-STUDYBOT-OPERATION"
TEACHER = "X-STUDYBOT-TEACHER"
MAX_RESPONSE = 12 * 1024 * 1024


class CalendarError(Exception):
    def __init__(self, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


class Conflict(CalendarError):
    pass


@dataclass(frozen=True)
class Plan:
    kind: str
    href: str
    uid: str
    etag: str | None
    ics: str


def apple_url(base: str, href: str) -> str:
    try:
        url = urljoin(base, href)
        parts = urlsplit(url)
        host = parts.hostname or ""
        if (
            parts.scheme == "https"
            and re.fullmatch(r"(?:p\d+-)?caldav\.icloud\.com", host)
            and parts.username is None
            and parts.password is None
            and parts.port in (None, 443)
            and not parts.query
            and not parts.fragment
            and not any(ord(c) < 33 or c == "\\" for c in url)
        ):
            return url
    except ValueError:
        pass
    raise CalendarError("iCloud вернул недопустимый адрес CalDAV")


def properties(data: bytes):
    try:
        root = fromstring(data)
        if root.tag != "{DAV:}multistatus":
            raise ValueError
        rows = []
        for item in root.findall("d:response", NS):
            href = item.findtext("d:href", namespaces=NS)
            if not href:
                raise ValueError
            status = item.findtext("d:status", namespaces=NS)
            if status and status.split()[1] != "200":
                raise ValueError
            props = {}
            for stat in item.findall("d:propstat", NS):
                code = stat.findtext("d:status", default="", namespaces=NS).split()[1]
                if code == "200":
                    props.update({el.tag: el for el in stat.find("d:prop", NS)})
                elif code != "404":
                    raise ValueError
            rows.append((href, props))
        return rows
    except Exception:
        raise CalendarError("Некорректный или неполный ответ CalDAV") from None


def ical(data: str | bytes) -> Calendar:
    try:
        cal = Calendar.from_ical(data)
        if any(event.errors for event in cal.walk("VEVENT")):
            raise ValueError
        return cal
    except Exception:
        raise CalendarError("В календаре получено некорректное событие iCalendar") from None


def event_matches(event, lesson: Lesson, zone: ZoneInfo) -> bool:
    first = getattr(event.get("DTSTART"), "dt", None)
    if first is None:
        raise CalendarError("В событии календаря отсутствует DTSTART")
    if not isinstance(first, datetime):
        return False  # all-day events do not match classes
    local = first if first.tzinfo is None else first.astimezone(zone)
    return (
        local.date() == lesson.day
        and local.time() == lesson.start
        and normalize(str(event.get("SUMMARY", ""))) == normalize(lesson.subject)
    )


def replace(event, name, value) -> None:
    event.pop(name, None)
    if value is not None:
        event.add(name, value)


def make_ics(lesson, zone, uid, operation, existing=None) -> str:
    if existing is None:
        cal = Calendar()
        cal.add("VERSION", "2.0")
        cal.add("PRODID", "-//Studybot//Schedule 82553//RU")
        event = Event()
        event.add("UID", uid)
        cal.add_component(event)
    else:
        cal = existing
        event = cal.walk("VEVENT")[0]
        try:
            replace(event, "SEQUENCE", int(event.get("SEQUENCE", 0)) + 1)
        except (ValueError, TypeError):
            raise Conflict("У совпавшего события некорректный SEQUENCE") from None
    start, end = lesson.interval(zone)
    old_note = str(event.get("DESCRIPTION", ""))
    old_teacher = str(event.get(TEACHER, ""))
    old_line = f"Преподаватель: {old_teacher}"
    if old_teacher and (old_note == old_line or old_note.endswith("\n" + old_line)):
        old_note = old_note[: -len(old_line)].removesuffix("\n")
    note = "\n".join(
        filter(None, (old_note, f"Преподаватель: {lesson.teacher}" if lesson.teacher else ""))
    )
    event.pop("DURATION", None)
    for key, value in {
        "DTSTAMP": datetime.now(UTC),
        "DTSTART": start,
        "DTEND": end,
        "SUMMARY": lesson.subject,
        "LOCATION": lesson.room or None,
        "DESCRIPTION": note or None,
        TEACHER: lesson.teacher or None,
        OP: operation,
    }.items():
        replace(event, key, value)
    return cal.to_ical().decode("utf-8")


class ICloud:
    def __init__(self, username: str, password: str, zone: ZoneInfo, *, transport=None):
        self.zone = zone
        self.http = httpx.Client(
            auth=(username, password),
            timeout=httpx.Timeout(12, connect=5),
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )
        self.url = ""

    def close(self):
        self.http.close()

    def request(self, method, url, *, body="", headers=None, accepted=(207,)):
        url = apple_url(ORIGIN, url)
        headers = headers or {}
        for redirect in range(5):
            for attempt in range(3):
                try:
                    with self.http.stream(
                        method, url, content=body.encode(), headers=headers
                    ) as res:
                        status = res.status_code
                        if status in accepted:
                            data = bytearray()
                            deadline = time.monotonic() + 20
                            for chunk in res.iter_bytes():
                                data.extend(chunk)
                                if len(data) > MAX_RESPONSE or time.monotonic() > deadline:
                                    raise CalendarError(
                                        "Ответ iCloud слишком большой или медленный"
                                    )
                            return status, res.headers, bytes(data), url
                        response_headers = res.headers
                except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
                    if attempt < 2:
                        time.sleep(0.35 * 2**attempt)
                        continue
                    raise CalendarError(
                        "Нет ответа от iCloud; можно повторить", retryable=True
                    ) from None
                except httpx.HTTPError:
                    raise CalendarError("Не удалось обработать HTTPS-ответ iCloud") from None
                if status in TRANSIENT:
                    retry = response_headers.get("Retry-After")
                    # Do not retry early when the server asks for a long/date-based delay.
                    if attempt < 2 and (retry is None or retry in {"0", "1", "2"}):
                        time.sleep(max(float(retry or 0), 0.35 * 2**attempt))
                        continue
                    raise CalendarError(
                        f"iCloud временно недоступен (HTTP {status}); можно повторить",
                        retryable=True,
                    )
                break
            if status in (301, 302, 307, 308) and method != "PUT" and redirect < 4:
                location = response_headers.get("Location")
                if location:
                    url = apple_url(url, location)
                    continue
            if status in (401, 403):
                raise CalendarError(
                    f"iCloud отклонил запрос (HTTP {status}); проверьте email, пароль приложения и права"
                )
            raise CalendarError(f"Неожиданный ответ iCloud (HTTP {status})")
        raise CalendarError("Слишком много перенаправлений iCloud")

    def propfind(self, url, depth, *props, accepted=(207,)):
        status, _, data, base = self.request(
            "PROPFIND",
            url,
            body=str(dav.Propfind() + (dav.Prop() + list(props))),
            headers={"Depth": str(depth), "Content-Type": "application/xml; charset=utf-8"},
            accepted=accepted,
        )
        return (properties(data) if status == 207 else []), base

    def discover(self) -> None:
        rows, base = self.propfind(ORIGIN, 0, dav.CurrentUserPrincipal(), accepted=(207, 404, 405))
        if not any(dav.CurrentUserPrincipal.tag in props for _, props in rows):
            rows, base = self.propfind(ORIGIN + ".well-known/caldav", 0, dav.CurrentUserPrincipal())
        principal = self.single_href(rows, dav.CurrentUserPrincipal.tag, "principal", base)
        rows, base = self.propfind(principal, 0, cdav.CalendarHomeSet())
        home = self.single_href(rows, cdav.CalendarHomeSet.tag, "calendar-home-set", base)
        rows, base = self.propfind(home, 1, dav.ResourceType(), dav.DisplayName())
        matches = set()
        for href, props in rows:
            types = props.get(dav.ResourceType.tag)
            name = props.get(dav.DisplayName.tag)
            if (
                types is not None
                and types.find("c:calendar", NS) is not None
                and name is not None
                and name.text == NAME
            ):
                matches.add(apple_url(base, href).rstrip("/") + "/")
        if len(matches) != 1:
            raise CalendarError(
                f"Ожидается ровно один календарь «{NAME}»; найдено: {len(matches)}. Проверьте календари iCloud."
            )
        self.url = matches.pop()

    @staticmethod
    def single_href(rows, tag, label, base):
        hrefs = {
            apple_url(base, href.text)
            for _, p in rows
            if tag in p
            for href in p[tag].findall("d:href", NS)
            if href.text
        }
        if len(hrefs) != 1:
            raise CalendarError(f"iCloud: discovery не вернул единственный {label}")
        return hrefs.pop()

    def resource(self, base, href) -> str:
        url = apple_url(base, href)
        if not url.startswith(self.url) or not re.fullmatch(
            r"[^/]+\.ics", url[len(self.url) :], re.I
        ):
            raise CalendarError(
                "Ресурс события находится вне выбранного календаря или имеет неподдерживаемый адрес"
            )
        if re.search(r"%2f|%5c|%2e", url[len(self.url) :], re.I):
            raise CalendarError("Недопустимый адрес ресурса события")
        return url

    def find(self, lesson):
        start, _ = lesson.interval(self.zone)
        lo, hi = start - timedelta(days=1), start + timedelta(days=1)
        query = cdav.CalendarQuery() + [
            dav.Prop() + (cdav.CalendarData() + cdav.Expand(lo, hi)),
            cdav.Filter()
            + (cdav.CompFilter("VCALENDAR") + (cdav.CompFilter("VEVENT") + cdav.TimeRange(lo, hi))),
        ]
        _, _, data, base = self.request(
            "REPORT",
            self.url,
            body=str(query),
            headers={"Depth": "1", "Content-Type": "application/xml; charset=utf-8"},
        )
        matches = []
        for href, p in properties(data):
            ics = p.get(cdav.CalendarData.tag)
            if ics is None or not ics.text:
                raise CalendarError("iCloud не вернул данные одного из событий; запись остановлена")
            for event in ical(ics.text).walk("VEVENT"):
                if "RRULE" in event or "RDATE" in event:
                    raise CalendarError(
                        "iCloud не развернул повторяющиеся события; запись остановлена"
                    )
                if event_matches(event, lesson, self.zone):
                    matches.append(self.resource(base, href))
        return matches

    def read(self, href):
        status, headers, data, final = self.request(
            "GET", self.resource(self.url, href), accepted=(200, 404)
        )
        if final != href:
            raise CalendarError("iCloud перенаправил запрос к событию; запись остановлена")
        return (ical(data), headers.get("ETag")) if status == 200 else (None, None)

    def prepare(self, lesson: Lesson, mode: str, operation: str) -> Plan | None:
        matches = self.find(lesson)
        if len(matches) > 1:
            raise Conflict("В календаре несколько совпадающих событий")
        if not matches:
            uid = f"{uuid5(NAMESPACE_URL, self.url + lesson.key)}@studybot"
            href = self.url + uid + ".ics"
            return Plan("added", href, uid, None, make_ics(lesson, self.zone, uid, operation))
        if mode == "add":
            return None
        href = matches[0]
        cal, etag = self.read(href)
        if cal is None:
            raise Conflict("Совпавшее событие изменилось или исчезло")
        events = cal.walk("VEVENT")
        if len(events) != 1 or any(
            k in events[0]
            for k in ("RRULE", "RDATE", "EXDATE", "RECURRENCE-ID", "ATTENDEE", "ORGANIZER")
        ):
            raise Conflict("Повторяющееся событие или встреча с участниками; измените вручную")
        event = events[0]
        uid = str(event.get("UID", ""))
        if (
            not uid
            or not etag
            or not re.fullmatch(r'"[^"\r\n]*"', etag)
            or not event_matches(event, lesson, self.zone)
        ):
            raise Conflict("Совпавшее событие изменилось или не поддерживает безопасное обновление")
        start, end = lesson.interval(self.zone)
        if (
            getattr(event.get("DTSTART"), "dt", None) == start
            and getattr(event.get("DTEND"), "dt", None) == end
            and str(event.get("SUMMARY", "")) == lesson.subject
            and str(event.get("LOCATION", "")) == lesson.room
            and str(event.get(TEACHER, "")) == lesson.teacher
        ):
            return None
        return Plan("updated", href, uid, etag, make_ics(lesson, self.zone, uid, operation, cal))

    @staticmethod
    def applied(cal, plan: Plan, operation: str) -> bool:
        return cal is not None and any(
            str(x.get("UID")) == plan.uid and str(x.get(OP)) == operation
            for x in cal.walk("VEVENT")
        )

    def resume(self, lesson: Lesson, plan: Plan, operation: str) -> None:
        cal, etag = self.read(plan.href)
        if self.applied(cal, plan, operation):
            return
        expected = [] if plan.etag is None else [plan.href]
        if (
            (plan.etag is None and cal is not None)
            or (plan.etag is not None and etag != plan.etag)
            or self.find(lesson) != expected
        ):
            raise Conflict("Календарь изменился с момента первой попытки; запись не перезаписана")
        self.apply(plan, operation)

    def apply(self, plan: Plan, operation: str) -> None:
        condition = {"If-None-Match": "*"} if plan.etag is None else {"If-Match": plan.etag}
        status, _, _, _ = self.request(
            "PUT",
            self.resource(self.url, plan.href),
            body=plan.ics,
            headers={"Content-Type": "text/calendar; charset=utf-8", **condition},
            accepted=(200, 201, 204, 404, 409, 412),
        )
        if status in (200, 201, 204):
            return
        cal, _ = self.read(plan.href)
        if self.applied(cal, plan, operation):
            return  # the previous PUT succeeded but its result was not recorded locally
        raise Conflict(
            "Событие уже существует или было изменено после проверки; запись не перезаписана"
        )
