from datetime import UTC, date, datetime, time
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from openpyxl import Workbook
from openpyxl.utils.datetime import CALENDAR_MAC_1904

from studybot.models import localize
from studybot.parsers import ParseError, academic_year, check_file, parse

ZONE = ZoneInfo("Asia/Yekaterinburg")
EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@pytest.mark.parametrize(
    "encoding, delimiter", [("utf-8-sig", ";"), ("utf-8", ","), ("cp1251", "\t")]
)
def test_csv(encoding, delimiter):
    rows = [
        ["Расписание"],
        ["Преподаватель", "Дисциплина", "Начало", "Дата", "Окончание", "Группа"],
        ["Иванова А.А.", '"Монтаж, практика"', "08:30", "2026-12-07", "10:00", "82553"],
        ["", "Кино", "08:30", "2026-12-07", "10:00", "82552"],
        ["", "Акустика", "08:30", "7/12", "10:00", "82553"],
        ["", "Акустика", "10:00", "07.12.2026", "08:30", "82553"],
        ["", "Акустика", "08:30", "07.12.2026", "10:00", ""],
        ["", "Акустика", "08:30", "07.12.2026", "10:00", "82553", "лишнее"],
    ]
    result = parse("\n".join(delimiter.join(row) for row in rows).encode(encoding), ".csv", ZONE)
    (x,) = result.lessons
    assert (x.subject, x.day, x.teacher, x.start) == (
        "Монтаж, практика",
        date(2026, 12, 7),
        "Иванова А.А.",
        time(8, 30),
    )
    assert len(result.issues) == 4
    assert result.issues[0].source == "CSV, строка 5"
    assert "7/12" in result.issues[0].raw


def test_csv_bad_delimiter_and_malformed_tail():
    with pytest.raises(ParseError, match="разделитель"):
        parse("Дата|Предмет|Время".encode(), ".csv", ZONE)
    r = parse(
        'Дата;Предмет;Время\n2026-12-07;Монтаж;9:30–10:00\n"незакрытые'.encode(), ".csv", ZONE
    )
    assert len(r.lessons) == 1
    assert "строки 3" in r.issues[0].source


def test_xlsx_multiple_sheets_excel_date_epoch_and_time():
    book = Workbook()
    book.epoch = CALENDAR_MAC_1904
    sheet = book.active
    sheet.title = "Понедельник"
    sheet.append(["Дисциплина", "Ауд.", "Дата занятия", "Время начала", "Время окончания"])
    sheet.append(["Монтаж", 42, date(2026, 12, 7), time(8, 30), time(10)])
    sheet.append(["=2+2", 42, date(2026, 12, 7), time(10, 10), time(11, 40)])
    sheet = book.create_sheet("Вторник")
    sheet.append(["Время", "Дата", "Преподаватель", "Предмет"])
    sheet.append(["10.10-11.40", "08.12.2026", "Иванов", "Акустика"])
    book.create_sheet("Пустой")
    buffer = BytesIO()
    book.save(buffer)
    r = parse(buffer.getvalue(), ".xlsx", ZONE)
    assert [x.day for x in r.lessons] == [date(2026, 12, 7), date(2026, 12, 8)]
    assert r.lessons[0].room == "42"
    assert r.lessons[0].start == time(8, 30)
    assert r.lessons[1].source == "Вторник, строка 2"
    assert "формула" in r.issues[0].reason


@pytest.mark.parametrize(
    "suffix, count, first",
    [
        ("15 нед", 12, date(2020, 12, 7)),
        ("17-18 нед", 10, date(2020, 12, 21)),
        ("экз", 3, date(2021, 1, 16)),
    ],
)
def test_xls_examples(suffix, count, first):
    data = (EXAMPLES / f"8-ки {suffix}.xls").read_bytes()
    now = datetime(2026, 12, 31, 21, tzinfo=UTC)  # 1 January in Moscow
    r = parse(data, ".xls", ZONE, now=now)
    assert r.academic_year == 2026
    assert len(r.lessons) == count
    assert r.lessons[0].day == first.replace(year=first.year + 6)
    assert not r.issues

    archive = parse(data, ".xls", ZONE, "2020/2021", now=now)
    assert archive.academic_year == 2020
    assert archive.lessons[0].day == first
    assert not archive.issues

    mismatch = parse(data, ".xls", ZONE, now=datetime(2026, 8, 31, 20, 59, tzinfo=UTC))
    assert not mismatch.lessons
    assert len(mismatch.issues) == count
    assert "2025/2026" in mismatch.issues[0].reason


def test_academic_year_uses_moscow_midnight():
    assert academic_year(now=datetime(2026, 8, 31, 20, 59, tzinfo=UTC)) == 2025
    assert academic_year(now=datetime(2026, 8, 31, 21, 0, tzinfo=UTC)) == 2026
    assert academic_year(now=datetime(2027, 8, 31, 20, 59, tzinfo=UTC)) == 2026
    with pytest.raises(ParseError, match="последовательных"):
        academic_year("2025/2027")


def test_deduplicate_and_conflicting_rows():
    r = parse(
        (
            "Дата;Время;Предмет;Аудитория\n"
            "2026-12-07;08:30-10:00;Монтаж;42\n"
            "2026-12-07;08:30-10:00;МОНТАЖ;42\n"
            "2026-12-07;10:10-11:40;М О;61\n"
            "2026-12-07;10:10-11:40;м  о;62\n"
        ).encode(),
        ".csv",
        ZONE,
    )
    assert [x.subject for x in r.lessons] == ["Монтаж"]
    assert len(r.issues) == 3


def test_timezone_day_shift_and_dst():
    assert localize(date(2026, 1, 2), time(1, 30), ZONE) == datetime(2026, 1, 1, 20, 30, tzinfo=UTC)
    berlin = ZoneInfo("Europe/Berlin")
    for day in (date(2026, 3, 29), date(2026, 10, 25)):
        with pytest.raises(ValueError, match="неоднозначно"):
            localize(day, time(2, 30), berlin)
    assert localize(date(2026, 6, 1), time(9), berlin).hour == 7


@pytest.mark.parametrize(
    "ext,mime,size",
    [
        (".pdf", "application/pdf", 1),
        (".xlsx", "image/png", 1),
        (".csv", "text/csv", 5 * 1024 * 1024 + 1),
    ],
)
def test_file_validation(ext, mime, size):
    with pytest.raises(ParseError):
        check_file(ext, mime, size)


@pytest.mark.parametrize(
    "extension,mime",
    [
        (".xls", "application/CDFV2"),
        (".xls", "application/vnd.ms-office"),
        (".xls", "application/x-msexcel"),
        (".xls", "text/plain"),
        (".xlsx", "application/x-zip-compressed"),
        (".xlsx", "application/vnd.ms-excel"),
        (".csv", "text/x-csv; charset=windows-1251"),
        (".csv", "text/tab-separated-values"),
        (".csv", "binary/octet-stream"),
    ],
)
def test_telegram_mime_aliases(extension, mime):
    check_file(extension, mime, 100)


def test_generic_mime_does_not_override_file_contents():
    data = (EXAMPLES / "8-ки экз.xls").read_bytes()
    check_file(".xls", "application/cdfv2", len(data))
    assert len(parse(data, ".xls", ZONE, "2020/2021").lessons) == 3
    check_file(".xlsx", "application/octet-stream", len(data))
    with pytest.raises(ParseError, match=r"Содержимое не соответствует формату \.xlsx"):
        parse(data, ".xlsx", ZONE)
    with pytest.raises(ParseError, match=r"image/png.*\.xls"):
        check_file(".xls", "image/png", 100)
