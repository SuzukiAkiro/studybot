import asyncio
from dataclasses import replace
from datetime import date, time
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

from studybot.bot import buttons, send_report
from studybot.importer import ImportDetail, ImportReport
from studybot.models import Issue, Lesson, Schedule
from studybot.presentation import MessageReport, plain_text, preview, result

ZONE = ZoneInfo("Europe/Moscow")
LESSON = Lesson(
    date(2026, 12, 7),
    time(9),
    time(10, 30),
    "Монтаж",
    "Иванова А.А.",
    "39/1",
    "Лист 1, строка 2",
    "",
)


def test_preview_groups_by_day_and_escapes_excel_values():
    schedule = Schedule(
        [replace(LESSON, day=date(2026, 12, 8), subject="Звук <b> & свет"), LESSON],
        [Issue("Лист 2, строка 3", "<i>ячейка</i>", "Некорректное время")],
        academic_year=2026,
    )
    view = preview(schedule, ZONE)
    assert view.attachment is None
    assert "Время: МСК · Учебный год: 2026/2027" in view.html
    assert "<code>09:00–10:30</code>  <b>Монтаж</b>\n↳ Иванова А.А. · ауд. 39/1" in view.html
    assert view.html.index("Понедельник, 07.12.2026") < view.html.index("Вторник, 08.12.2026")
    assert "Звук &lt;b&gt; &amp; свет" in view.html
    assert "Не будут импортированы: 1" in view.html and "&lt;i&gt;ячейка&lt;/i&gt;" in view.html


def test_long_preview_has_bounded_chat_and_full_attachment():
    long = "🎬" * 250
    schedule = Schedule(
        [replace(LESSON, subject=f"{i:02} {long}", teacher=long, room=long) for i in range(12)],
        [Issue(long, f"Исходные данные {i}", long) for i in range(5)],
    )
    view = preview(schedule, ZONE)
    assert len(plain_text(view.html).encode("utf-16-le")) <= 8192
    assert "Ещё занятий в файле" in view.html and "Ещё строк в файле" in view.html
    assert view.attachment is not None
    assert "11 " + long in view.attachment and "Исходные данные 4" in view.attachment


def test_result_separates_errors_pending_and_conflicts():
    report = ImportReport(
        added=1,
        updated=2,
        skipped=3,
        conflicts=1,
        rejected=1,
        errors=1,
        pending=2,
        details=tuple(ImportDetail(LESSON, f"Строка & {i}") for i in range(6)),
    )
    view = result(report)
    assert "Импорт приостановлен" in view.html
    assert "Добавлено: <b>1</b>\n🔄 Обновлено: <b>2</b>" in view.html
    assert "Ошибки: <b>1</b>" in view.html and "Осталось обработать: <b>2</b>" in view.html
    assert "Из пропущенных — конфликтов: <b>1</b>" in view.html
    assert "Строка &amp; 0" in view.html and "Строка & 5" in view.attachment
    assert "Импорт отменён" in result(ImportReport(cancelled=True)).html


def test_result_edits_progress_and_keeps_retry_callback():
    message = Mock(edit_text=AsyncMock(), reply_text=AsyncMock(), reply_document=AsyncMock())
    keyboard = buttons("token", "update")
    asyncio.run(
        send_report(
            message,
            MessageReport("<b>Результат</b>", "подробности"),
            "результат.txt",
            keyboard,
            replace=True,
        )
    )
    message.reply_text.assert_not_called()
    message.edit_text.assert_awaited_once()
    assert message.edit_text.call_args.kwargs["parse_mode"] == "HTML"
    assert (
        message.edit_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        == "schedule:token:update"
    )
    assert message.reply_document.call_args.args[0].getvalue().decode() == "подробности"
