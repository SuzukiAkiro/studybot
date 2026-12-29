import csv
import io
import re
import stat
import zipfile
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import xlrd
from openpyxl import load_workbook

from .models import GROUP, Issue, Lesson, Schedule, normalize

MAX_FILE = 5 * 1024 * 1024
MAX_CELLS = 250_000
MAX_LESSONS = 300
MOSCOW = ZoneInfo("Europe/Moscow")

ALIASES = {
    "day": ("дата", "день", "дата занятия", "date"),
    "start": ("начало", "время начала", "начало занятия", "start"),
    "end": ("конец", "окончание", "время окончания", "время конца", "end"),
    "span": ("время", "часы", "время занятия", "time"),
    "subject": ("предмет", "дисциплина", "название предмета", "занятие", "subject"),
    "teacher": ("преподаватель", "педагог", "фио преподавателя", "teacher"),
    "room": ("аудитория", "ауд", "ауд.", "кабинет", "место", "room"),
    "group": ("группа", "номер группы", "учебная группа", "group"),
}
HEADERS = {alias: key for key, aliases in ALIASES.items() for alias in aliases}
# Telegram may use a generic MIME type or infer it from the sending client's OS.
# Treat these as hints only: parse() checks the actual container or CSV headers.
GENERIC = {
    "",
    "application/octet-stream",
    "binary/octet-stream",
    "application/force-download",
    "application/download",
    "application/x-download",
    "text/plain",
}
EXCEL = {
    "application/vnd.ms-excel",
    "application/vnd.ms-office",
    "application/excel",
    "application/msexcel",
    "application/x-excel",
    "application/x-msexcel",
    "application/xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/xlsx",
}
MIMES = {
    ".csv": {
        "text/csv",
        "text/x-csv",
        "application/csv",
        "application/x-csv",
        "text/comma-separated-values",
        "text/tab-separated-values",
        "application/vnd.ms-excel",
    },
    ".xlsx": EXCEL | {"application/zip", "application/x-zip-compressed"},
    ".xls": EXCEL
    | {"application/cdfv2", "application/x-cdf", "application/x-ole-storage", "application/x-cfb"},
}
OLE = bytes.fromhex("D0CF11E0A1B11AE1")
ZIP = b"PK\x03\x04"


class ParseError(ValueError):
    pass


def check_file(extension: str, mime: str, size: int | None) -> None:
    if extension not in MIMES:
        raise ParseError("Формат пока не поддерживается. Пришлите .xlsx, .xls или .csv как файл.")
    mime_type = mime.split(";", 1)[0].strip().lower()
    if mime_type not in MIMES[extension] | GENERIC:
        label = (
            mime_type
            if re.fullmatch(r"[a-z0-9.+_-]{1,24}/[a-z0-9.+_-]{1,100}", mime_type)
            else "неизвестный"
        )
        raise ParseError(
            f"MIME-тип ({label}) не соответствует расширению {extension}. "
            "Откройте таблицу и сохраните её заново в нужном формате, не просто меняя имя файла."
        )
    if size is not None and not 0 < size <= MAX_FILE:
        raise ParseError("Файл пуст или больше 5 МиБ.")


def text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def diagnostic(values) -> str:
    return " | ".join(text(x)[:180] for x in values)[:750]


def field(value, name: str) -> str:
    result = text(value)
    if result.startswith("=") or any(ord(c) < 32 and c not in "\n\r\t" for c in result):
        raise ValueError(f"{name}: ожидается обычное значение, не формула")
    if len(result) > 250:
        raise ValueError(f"{name}: значение длиннее 250 символов")
    return " ".join(result.split())


def parse_date(value) -> date:
    if isinstance(value, datetime) and value.time() == time():
        return value.date()
    if type(value) is date:
        return value
    s = text(value)
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
            return date.fromisoformat(s)
        if re.fullmatch(r"\d{1,2}\.\d{1,2}\.\d{4}", s):
            return datetime.strptime(s, "%d.%m.%Y").date()
    except ValueError:
        pass
    raise ValueError("Некорректная дата: нужна полная дата ДД.ММ.ГГГГ или ГГГГ-ММ-ДД")


def parse_time(value) -> time:
    if isinstance(value, time) and value.microsecond == 0 and value.tzinfo is None:
        return value
    m = re.fullmatch(r"(\d{1,2})[:.](\d{2})(?::(\d{2}))?", text(value))
    if m:
        try:
            h, minute, seconds = m.groups(default="0")
            return time(int(h), int(minute), int(seconds))
        except ValueError:
            pass
    raise ValueError("Некорректное время: ожидается ЧЧ:ММ (или ЧЧ.ММ)")


def span(value) -> tuple[time, time]:
    parts = re.split(r"[-–—]", text(value))
    if len(parts) != 2:
        raise ValueError("Ожидается интервал времени ЧЧ:ММ–ЧЧ:ММ")
    return parse_time(parts[0]), parse_time(parts[1])


def header(row) -> dict[str, int] | None:
    keys = [(HEADERS.get(normalize(text(v))), i) for i, v in enumerate(row)]
    found = {k: i for k, i in keys if k}
    if {"subject", "day"} <= found.keys() and ("span" in found or {"start", "end"} <= found.keys()):
        if len(found) != sum(k is not None for k, _ in keys):
            raise ParseError("Заголовки таблицы неоднозначны: есть повторяющиеся поля.")
        if "span" in found and ("start" in found or "end" in found):
            raise ParseError("Используйте либо колонку с интервалом, либо начало и окончание.")
        return found
    return None


def table(rows, title: str, result: Schedule, zone: ZoneInfo) -> bool:
    mapping = None
    width = 0
    for number, row in rows:
        if not any(text(x) for x in row):
            continue
        candidate = header(row)
        if candidate:
            mapping = candidate
            width = len(row)
            continue
        source = f"{title}, строка {number}"
        if mapping is None:
            continue

        def get(key):
            i = mapping.get(key, len(row))
            return row[i] if i < len(row) else None

        try:
            if title == "CSV" and len(row) != width:
                raise ValueError("Число полей не совпадает с заголовком CSV")
            if "group" in mapping:
                group = text(get("group"))
                if not re.fullmatch(r"\d{5}", group):
                    raise ValueError("Ожидается пятизначный номер группы")
                if group != GROUP:
                    continue
            subject = field(get("subject"), "Предмет")
            if not subject:
                raise ValueError("Не указан предмет")
            if "span" in mapping:
                start, end = span(get("span"))
            else:
                start, end = parse_time(get("start")), parse_time(get("end"))
            result.add(
                Lesson(
                    parse_date(get("day")),
                    start,
                    end,
                    subject,
                    field(get("teacher"), "Преподаватель"),
                    field(get("room"), "Аудитория"),
                    source,
                    diagnostic(row),
                ),
                zone,
            )
        except ValueError as exc:
            result.issues.append(Issue(source, diagnostic(row), str(exc)))
    return mapping is not None


def csv_rows(data: bytes):
    try:
        decoded = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            decoded = data.decode("cp1251")
        except UnicodeDecodeError:
            raise ParseError(
                "Не удалось прочитать CSV: сохраните его в UTF-8 или Windows-1251."
            ) from None
    if "\x00" in decoded:
        raise ParseError("Ожидался текстовый CSV в UTF-8 или Windows-1251.")
    matches = []
    for delimiter in (";", ",", "\t"):
        reader = csv.reader(io.StringIO(decoded, newline=""), delimiter=delimiter, strict=True)
        rows = []
        mapping_found = False
        error_line = None
        cells = 0
        try:
            while True:
                number = reader.line_num + 1
                row = next(reader)
                cells += max(1, len(row))
                if cells > MAX_CELLS:
                    raise ParseError("Слишком большая таблица.")
                if not mapping_found:
                    mapping_found = header(row) is not None
                rows.append((number, row))
        except StopIteration:
            pass
        except csv.Error:
            error_line = number
        if mapping_found:
            matches.append((rows, error_line))
    if len(matches) != 1:
        raise ParseError(
            "Не удалось однозначно определить разделитель CSV или найти заголовки. "
            "Используйте ;, запятую либо табуляцию и названия колонок из README."
        )
    return matches[0]


def xlsx(data, result, zone) -> bool:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        members = archive.infolist()
        if len(members) > 1000 or sum(x.file_size for x in members) > 25 * 1024 * 1024:
            raise ParseError("Распакованный Excel-файл слишком большой.")
        if any(stat.S_ISLNK(x.external_attr >> 16) or x.flag_bits & 1 for x in members):
            raise ParseError("Нестандартный или зашифрованный Excel-файл.")
        if "xl/workbook.xml" not in archive.namelist():
            raise ParseError("В архиве отсутствует книга .xlsx.")
    book = load_workbook(io.BytesIO(data), read_only=True, keep_links=False)
    seen = False
    cells = 0
    try:
        for sheet in book.worksheets:
            # Dimensions can be wrong in either direction; bound actual coordinates instead.
            sheet.reset_dimensions()

            def rows():
                nonlocal cells
                for idx, row in enumerate(sheet.iter_rows(values_only=True), 1):
                    cells += max(1, len(row))
                    if cells > MAX_CELLS or idx > 20_000 or len(row) > 1024:
                        raise ParseError("Слишком большая таблица Excel.")
                    yield idx, row

            seen |= table(rows(), sheet.title, result, zone)
    finally:
        book.close()
    return seen


WEEKDAYS = {name: n for n, name in enumerate(("пнд", "втр", "срд", "чтв", "птн", "сбт", "вск"))}


def academic_year(caption: str = "", *, now: datetime | None = None) -> int:
    override = re.fullmatch(r"(\d{4})\s*[/–-]\s*(\d{4})", caption.strip())
    if override:
        start, end = map(int, override.groups())
        if start < 1 or end != start + 1:
            raise ParseError(
                "Учебный год в подписи должен состоять из двух последовательных лет, например 2026/2027."
            )
        return start
    moscow = datetime.now(MOSCOW) if now is None else now.astimezone(MOSCOW)
    return moscow.year - (moscow.month < 9)


def grid_day(value, year: int) -> date:
    m = re.fullmatch(r"([А-Яа-яЁё]+)[\s,]+(\d{1,2})/(\d{1,2})", text(value))
    if not m:
        return parse_date(value)
    weekday, day, month = m.groups()
    result = date(year + (int(month) < 9), int(month), int(day))
    if WEEKDAYS.get(weekday.casefold()) != result.weekday():
        raise ValueError(
            f"Дата не совпадает с днём недели для {year}/{year + 1}. "
            "Для архивной сетки укажите учебный год в подписи к файлу"
        )
    return result


def grid(sheet, rows, result, zone, caption, now) -> bool:
    for index, row in enumerate(rows):
        if "дни" not in [normalize(text(x)) for x in row] or "часы" not in [
            normalize(text(x)) for x in row
        ]:
            continue
        columns = [i for i, x in enumerate(row) if text(x) == GROUP]
        if not columns:
            continue
        if len(columns) != 1:
            raise ParseError("В заголовке найдено несколько колонок группы 82553.")
        col = columns[0]
        names = [normalize(text(x)) for x in row]
        d, t = names.index("дни"), names.index("часы")
        merged = {(r, c): (end_r, end_c) for r, end_r, c, end_c in sheet.merged_cells}
        if merged.get((index, col)) != (index + 1, col + 3):
            raise ParseError("Не распознан блок группы 82553 в шаблоне .xls.")
        year = academic_year(caption, now=now)
        result.academic_year = year
        day_rows = {
            r: first
            for (first, c), (end, right) in merged.items()
            if c == d and right == d + 1 and first > index
            for r in range(first, end)
        }
        r = index + 1
        while r < len(rows):
            row = rows[r]
            pair = merged.get((r, t)) == (r + 2, t + 1) and r + 1 < len(rows)
            primary = row[col : col + 3]
            secondary = rows[r + 1][col : col + 3] if pair else [None] * 3
            if any(text(x) for x in (*primary, *secondary)):
                source = (
                    f"{sheet.name}, строки {r + 1}–{r + 2}"
                    if pair
                    else f"{sheet.name}, строка {r + 1}"
                )
                day = rows[day_rows.get(r, r)][d]
                raw = diagnostic([day, row[t], *primary, *secondary])
                try:
                    if not pair or text(primary[1]) or text(secondary[1]):
                        raise ValueError("Нестандартный блок занятия в сетке .xls")
                    subject = field(primary[0], "Предмет")
                    if not subject:
                        raise ValueError("Не указан предмет")
                    start, end = span(row[t])
                    rooms = list(
                        dict.fromkeys(
                            field(v, "Аудитория") for v in (primary[2], secondary[2]) if text(v)
                        )
                    )
                    result.add(
                        Lesson(
                            grid_day(day, year),
                            start,
                            end,
                            subject,
                            field(secondary[0], "Преподаватель"),
                            ", ".join(rooms),
                            source,
                            raw,
                        ),
                        zone,
                    )
                except ValueError as exc:
                    result.issues.append(Issue(source, raw, str(exc)))
            r += 2 if pair else 1
        return True
    return False


def xls(data, result, zone, caption, now) -> bool:
    book = xlrd.open_workbook(file_contents=data, formatting_info=True, on_demand=True)
    seen = False
    count = 0
    try:
        for sheet in book.sheets():
            count += sheet.nrows * max(1, sheet.ncols)
            if count > MAX_CELLS:
                raise ParseError("Слишком большая таблица Excel.")

            def value(cell):
                if cell.ctype != xlrd.XL_CELL_DATE:
                    return cell.value if cell.ctype != xlrd.XL_CELL_ERROR else "=ошибка Excel"
                dt = xlrd.xldate_as_datetime(cell.value, book.datemode)
                return dt.time() if 0 <= cell.value < 1 else dt

            rows = [[value(cell) for cell in sheet.row(r)] for r in range(sheet.nrows)]
            seen |= grid(sheet, rows, result, zone, caption, now) or table(
                enumerate(rows, 1), sheet.name, result, zone
            )
    finally:
        book.release_resources()
    return seen


def parse(
    data: bytes, extension: str, zone: ZoneInfo, caption: str = "", *, now: datetime | None = None
) -> Schedule:
    check_file(extension, "", len(data))
    result = Schedule([], [])
    try:
        if extension == ".csv":
            if data.startswith((OLE, ZIP, b"%PDF", b"\x89PNG")):
                raise ParseError("Содержимое не соответствует текстовому CSV.")
            rows, error_line = csv_rows(data)
            seen = table(rows, "CSV", result, zone)
            if error_line is not None:
                result.issues.append(
                    Issue(
                        f"CSV, начиная со строки {error_line}",
                        "",
                        "Некорректные кавычки или слишком длинное поле; остаток CSV не прочитан",
                    )
                )
        elif extension == ".xlsx":
            if not data.startswith(ZIP):
                raise ParseError(
                    "Содержимое не соответствует формату .xlsx. Сохраните файл как книгу Excel .xlsx."
                )
            seen = xlsx(data, result, zone)
        else:
            if not data.startswith(OLE):
                raise ParseError("Содержимое не соответствует формату .xls (Excel 97–2003).")
            seen = xls(data, result, zone, caption, datetime.now(MOSCOW) if now is None else now)
    except ParseError:
        raise
    except Exception:
        raise ParseError(
            "Не удалось прочитать файл. Проверьте формат и сохраните таблицу заново."
        ) from None
    if not seen:
        raise ParseError("Не найдены заголовки расписания или блок группы 82553.")
    result.deduplicate()
    if len(result.lessons) > MAX_LESSONS:
        raise ParseError("Более 300 занятий; разделите расписание на несколько файлов.")
    if len(result.issues) > 2000:
        raise ParseError(
            "Слишком много ошибок в таблице; исправьте файл или разбейте его на части."
        )
    return result
