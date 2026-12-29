import re
from dataclasses import dataclass
from html import escape, unescape
from itertools import groupby
from zoneinfo import ZoneInfo

from .importer import ImportReport
from .models import GROUP, Issue, Lesson, Schedule

PREVIEW_LESSONS = 8
PREVIEW_ISSUES = 3
RESULT_DETAILS = 4
WEEKDAYS = ("Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье")


@dataclass(frozen=True)
class MessageReport:
    html: str
    attachment: str | None = None


def clean(text: str) -> str:
    return " ".join(re.sub(r"[\x00-\x08\x0e-\x1f\x7f]", "�", text).split())


def safe(text: str, limit: int | None = None) -> str:
    text = clean(text)
    if limit is not None and len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return escape(text, quote=False)


def plain_text(html: str) -> str:
    # Strip our formatting before decoding entities so literal tags from files survive.
    return unescape(re.sub(r"</?(?:b|i|code)>", "", html))


def fits_chat(body: str) -> bool:
    return len(plain_text(body).encode("utf-16-le")) <= 6600


def lesson_line(lesson: Lesson, compact: bool) -> str:
    fmt = "%H:%M:%S" if lesson.start.second or lesson.end.second else "%H:%M"
    subject = safe(lesson.subject, 92 if compact else None)
    line = f"<code>{lesson.start:{fmt}}–{lesson.end:{fmt}}</code>  <b>{subject}</b>"
    extras = []
    if lesson.teacher:
        extras.append(safe(lesson.teacher, 60 if compact else None))
    if lesson.room:
        extras.append(f"ауд. {safe(lesson.room, 45 if compact else None)}")
    if extras:
        line += "\n↳ " + " · ".join(extras)
    return line


def issue_line(issue: Issue, compact: bool) -> str:
    place = safe(issue.source, 80 if compact else None)
    reason = safe(issue.reason, 145 if compact else None)
    body = f"• <b>{place}</b>\n  {reason}"
    if issue.raw and not compact:
        body += f"\n  <i>{safe(issue.raw)}</i>"
    return body


def preview(schedule: Schedule, zone: ZoneInfo) -> MessageReport:
    lessons = sorted(schedule.lessons, key=lambda x: (x.day, x.start, x.subject))
    issues = schedule.issues
    heading = [f"📚 <b>Расписание группы {GROUP}</b>", f"Занятий к импорту: <b>{len(lessons)}</b>"]
    time_label = "МСК" if zone.key == "Europe/Moscow" else safe(zone.key)
    meta = [f"Время: {time_label}"]
    if schedule.academic_year is not None:
        year = schedule.academic_year
        meta.append(f"Учебный год: {year}/{year + 1}")
    heading.append(" · ".join(meta))

    def body(compact: bool, lesson_limit: int = PREVIEW_LESSONS) -> str:
        sections = ["\n".join(heading)]
        visible = lessons[:lesson_limit] if compact else lessons
        for day, entries in groupby(visible, key=lambda lesson: lesson.day):
            lines = [f"📅 <b>{WEEKDAYS[day.weekday()]}, {day:%d.%m.%Y}</b>"]
            lines.extend(lesson_line(lesson, compact) for lesson in entries)
            sections.append("\n".join(lines))
        if len(visible) < len(lessons):
            sections.append(f"<i>Ещё занятий в файле: {len(lessons) - len(visible)}.</i>")
        if issues:
            shown = issues[:PREVIEW_ISSUES] if compact else issues
            section = [f"⚠️ <b>Не будут импортированы: {len(issues)}</b>"]
            section.extend(issue_line(issue, compact) for issue in shown)
            if len(shown) < len(issues):
                section.append(f"<i>Ещё строк в файле: {len(issues) - len(shown)}.</i>")
            sections.append("\n".join(section))
        if not lessons:
            sections.append("<b>Нет занятий для импорта.</b> Календарь не изменён.")
        return "\n\n".join(sections)

    full = body(False)
    if len(lessons) <= PREVIEW_LESSONS and len(issues) <= PREVIEW_ISSUES and fits_chat(full):
        return MessageReport(full)
    short = body(True)
    if not fits_chat(short):
        short = body(True, lesson_limit=4)
    return MessageReport(
        short + "\n\n📎 Полный предпросмотр — в приложенном файле.", plain_text(full)
    )


def result(report: ImportReport) -> MessageReport:
    if report.cancelled:
        return MessageReport("✖️ <b>Импорт отменён</b>\nКалендарь не изменён.")
    if report.pending:
        title = "⏸ <b>Импорт приостановлен</b>"
    elif report.errors:
        title = "⚠️ <b>Импорт завершён с ошибками</b>"
    else:
        title = "✅ <b>Импорт завершён</b>"
    counts = [
        f"➕ Добавлено: <b>{report.added}</b>",
        f"🔄 Обновлено: <b>{report.updated}</b>",
        f"⏭ Пропущено: <b>{report.skipped}</b>",
        f"❗ Ошибки: <b>{report.errors}</b>",
    ]
    if report.conflicts:
        counts.append(f"   Из пропущенных — конфликтов: <b>{report.conflicts}</b>")
    if report.rejected:
        counts.append(f"   Исключено по предпросмотру: <b>{report.rejected}</b>")
    parts = [title, "\n".join(counts)]
    if report.pending:
        parts.append(
            f"⏳ Осталось обработать: <b>{report.pending}</b>\n"
            "Нажмите «Повторить импорт». Если срок кнопки истёк, отправьте файл заново."
        )
    intro = "\n\n".join(parts)
    if not report.details:
        return MessageReport(intro)

    def with_details(compact: bool) -> str:
        shown = report.details[:RESULT_DETAILS] if compact else report.details
        lines = ["<b>Подробности</b>"]
        for item in shown:
            x = item.lesson
            subject = safe(x.subject, 90 if compact else None)
            reason = safe(item.reason, 145 if compact else None)
            lines.append(f"• <b>{x.day:%d.%m.%Y} {x.start:%H:%M} · {subject}</b>\n  {reason}")
            if not compact:
                lines.append(f"  <i>{safe(x.source)}</i>")
        return intro + "\n\n" + "\n".join(lines)

    full = with_details(False)
    if len(report.details) <= RESULT_DETAILS and fits_chat(full):
        return MessageReport(full)
    return MessageReport(
        with_details(True) + "\n\n📎 Полный результат — в приложенном файле.", plain_text(full)
    )
