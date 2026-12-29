import asyncio
import fcntl
import io
import logging
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Update
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
)

from .icloud import CalendarError, ICloud
from .importer import Importer
from .parsers import MAX_FILE, ParseError, check_file, parse
from .presentation import MessageReport, preview, result, safe
from .settings import ConfigError, Settings
from .store import TTL, StateError, Store

log = logging.getLogger(__name__)
ACTIONS = {"add": "➕ Добавить новые", "update": "🔄 Обновить совпадающие", "cancel": "✖️ Отмена"}


def buttons(token, retry=None):
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "↻ Повторить импорт" if retry else ACTIONS[action],
                    callback_data=f"schedule:{token}:{action}",
                )
            ]
            for action in ([retry] if retry else ACTIONS)
        ]
    )


async def send_report(
    message, report: MessageReport, filename, reply_markup=None, *, replace=False
):
    send = message.edit_text if replace else message.reply_text
    await send(
        report.html,
        parse_mode="HTML",
        link_preview_options=LinkPreviewOptions(is_disabled=True),
        reply_markup=reply_markup,
    )
    if report.attachment is not None:
        await message.reply_document(
            io.BytesIO(report.attachment.encode("utf-8")), filename=filename
        )


async def download(context, document):
    for attempt in range(3):
        try:
            remote = await context.bot.get_file(document.file_id)
            if remote.file_size is not None and not 0 < remote.file_size <= MAX_FILE:
                raise ParseError("Файл пуст или больше 5 МиБ.")
            parts = urlsplit(remote.file_path or "")
            if parts.scheme != "https" or parts.netloc != "api.telegram.org":
                raise ParseError("Telegram не вернул безопасный адрес файла.")
            async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
                async with client.stream("GET", remote.file_path) as response:
                    response.raise_for_status()
                    data = bytearray()
                    deadline = time.monotonic() + 30
                    async for chunk in response.aiter_bytes():
                        data.extend(chunk)
                        if len(data) > MAX_FILE:
                            raise ParseError("Файл больше 5 МиБ.")
                        if time.monotonic() > deadline:
                            raise httpx.ReadTimeout("Download deadline")
                    return bytes(data)
        except BadRequest:
            break
        except RetryAfter as exc:
            delay = (
                exc.retry_after.total_seconds()
                if hasattr(exc.retry_after, "total_seconds")
                else exc.retry_after
            )
            if delay > 2 or attempt == 2:
                break
            await asyncio.sleep(delay)
        except httpx.HTTPStatusError as exc:
            if attempt == 2 or exc.response.status_code not in (408, 500, 502, 503, 504):
                break
            await asyncio.sleep(0.5 * (attempt + 1))
        except (NetworkError, httpx.TransportError):
            if attempt == 2:
                break
            await asyncio.sleep(0.5 * (attempt + 1))
        except TelegramError:
            break
    raise ParseError("Не удалось скачать файл из Telegram. Пришлите его повторно.")


class Bot:
    def __init__(self, settings, importer):
        self.settings = settings
        self.importer = importer
        self.confirm_lock = asyncio.Lock()

    def authorized(self, update):
        return (
            update.effective_chat is not None
            and update.effective_chat.type == "private"
            and update.effective_user is not None
            and update.effective_user.id in self.settings.allowed_users
            and not (update.effective_message and update.effective_message.business_connection_id)
        )

    async def start(self, update, context):
        if update.effective_chat.type != "private":
            return
        if not self.authorized(update):
            await update.effective_message.reply_text(
                "🔒 <b>Импорт пока недоступен</b>\n\n"
                f"Ваш Telegram ID: <code>{update.effective_user.id}</code>\n"
                "Администратор может добавить его в <code>TELEGRAM_ALLOWED_USER_IDS</code>.",
                parse_mode="HTML",
            )
            return
        await update.effective_message.reply_text(
            "📚 <b>Расписание группы 82553</b>\n\n"
            "1. Прикрепите <b>.xlsx, .xls или .csv</b> (до 5 МиБ).\n"
            "2. Проверьте даты и время в предпросмотре.\n"
            "3. Выберите, что перенести в календарь <b>«Учёба»</b>.\n\n"
            "<i>Для сетки .xls берётся текущий учебный год по Москве. "
            "Для архива укажите год в подписи, например 2020/2021.</i>",
            parse_mode="HTML",
        )

    async def upload(self, update, context):
        if not self.authorized(update):
            return await self.start(update, context)
        msg = update.effective_message
        doc = msg.document
        if not doc:
            await msg.reply_text(
                "⚠️ <b>Изображения пока не поддерживаются</b>\n"
                "Пришлите расписание как файл .xlsx, .xls или .csv.",
                parse_mode="HTML",
            )
            return
        ext = Path(doc.file_name or "").suffix.lower()
        try:
            check_file(ext, doc.mime_type or "", doc.file_size)
            data = await download(context, doc)
            schedule = await asyncio.to_thread(
                parse, data, ext, self.settings.zone, msg.caption or ""
            )
        except ParseError as exc:
            await msg.reply_text(
                f"⚠️ <b>Не удалось прочитать файл</b>\n\n{safe(str(exc))}", parse_mode="HTML"
            )
            return
        await send_report(msg, preview(schedule, self.settings.zone), "предпросмотр.txt")
        if not schedule.lessons:
            return
        token = await asyncio.to_thread(
            self.importer.store.stage,
            update.effective_user.id,
            msg.chat_id,
            self.importer.scope,
            schedule,
        )
        await msg.reply_text(
            "📥 <b>Что перенести в календарь «Учёба»?</b>\n\n"
            "➕ <b>Добавить новые</b> — не менять существующие.\n"
            "🔄 <b>Обновить совпадающие</b> — добавить новые и обновить совпавшие, "
            "в том числе созданные вручную.\n\n"
            f"<i>Кнопки действуют {TTL // 60} мин. События не удаляются.</i>",
            parse_mode="HTML",
            reply_markup=buttons(token),
        )

    async def callback(self, update, context):
        query = update.callback_query
        match = re.fullmatch(r"schedule:([A-Za-z0-9_-]{22}):(add|update|cancel)", query.data or "")
        if (
            not match
            or not self.authorized(update)
            or not query.message
            or not query.message.is_accessible
        ):
            await query.answer("Это подтверждение недоступно.", show_alert=True)
            return
        if self.confirm_lock.locked():
            await query.answer("Сейчас выполняется импорт. Попробуйте чуть позже.", show_alert=True)
            return
        await query.answer()
        token, action = match.groups()
        progress = None
        try:
            async with self.confirm_lock:
                if action != "cancel":
                    progress = await query.message.reply_text("⏳ Проверяю календарь…")
                report, retry = await asyncio.to_thread(
                    self.importer.confirm, token, query.from_user.id, query.message.chat_id, action
                )
        except StateError as exc:
            send = progress.edit_text if progress else query.message.reply_text
            await send(f"⚠️ <b>Импорт недоступен</b>\n\n{safe(str(exc))}", parse_mode="HTML")
            return
        await send_report(
            progress or query.message,
            result(report),
            "результат.txt",
            buttons(token, retry) if retry else None,
            replace=progress is not None,
        )
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            log.info("Не удалось изменить клавиатуру подтверждения")

    async def error(self, update, context):
        # Do not log exception objects or updates: these can include bot URLs or file data.
        log.error("Ошибка обработки Telegram-обновления (%s)", type(context.error).__name__)
        if isinstance(update, Update) and self.authorized(update) and update.effective_message:
            try:
                await update.effective_message.reply_text(
                    "Не удалось завершить операцию. Попробуйте повторить подтверждение или отправить файл заново."
                )
            except TelegramError:
                pass


def main():
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", force=True
    )
    for handler in logging.getLogger().handlers:
        handler.addFilter(lambda record: record.name.startswith("studybot."))
    os.umask(0o077)
    try:
        settings = Settings.from_env()
        settings.database.parent.mkdir(parents=True, exist_ok=True)
        lockpath = settings.database.with_name(settings.database.name + ".lock")
        with lockpath.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ConfigError("База уже используется другим экземпляром бота.") from None
            calendar = ICloud(settings.username, settings.password, settings.zone)
            try:
                calendar.discover()
                store = Store(settings.database)
                store.initialize()
                bot = Bot(settings, Importer(store, calendar))
                app = Application.builder().token(settings.token).concurrent_updates(4).build()
                app.add_handler(CommandHandler(["start", "help"], bot.start))
                app.add_handler(MessageHandler(filters.Document.ALL | filters.PHOTO, bot.upload))
                app.add_handler(CallbackQueryHandler(bot.callback, pattern=r"^schedule:"))
                app.add_error_handler(bot.error)
                log.info("Календарь «Учёба» найден; запускаю Telegram-бота")
                if not settings.allowed_users:
                    log.info(
                        "Список пользователей пуст: /start показывает Telegram ID, импорт отключён"
                    )
                app.run_polling(allowed_updates=["message", "callback_query"], bootstrap_retries=0)
            finally:
                calendar.close()
    except (ConfigError, CalendarError) as exc:
        log.error("Запуск остановлен: %s", exc)
        sys.exit(1)
    except Exception as exc:
        log.error(
            "Не удалось запустить бота (%s). Проверьте конфигурацию Telegram и доступ к SQLite.",
            type(exc).__name__,
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
