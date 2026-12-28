import logging
import threading
from collections import Counter

from .icloud import CalendarError, Conflict, ICloud, Plan
from .models import Lesson
from .store import Store

log = logging.getLogger(__name__)


class Importer:
    def __init__(self, store: Store, calendar: ICloud):
        self.store = store
        self.calendar = calendar
        self.write_lock = threading.Lock()

    @property
    def scope(self):
        return f"{self.calendar.url}\n{self.calendar.zone.key}"

    def confirm(self, token, owner, chat, action):
        with self.write_lock:
            state, mode = self.store.claim(token, owner, chat, self.scope, action)
            if state == "cancelled":
                return "Импорт отменён. Календарь не изменён.", None
            if state == "running":
                try:
                    self.process(token, mode)
                finally:
                    self.store.finish(token)
            batch, rows = self.store.report(token)
        counts = Counter(row["outcome"] for row in rows)
        skipped = counts["skipped"] + counts["conflict"] + batch["rejected"]
        result = [
            f"Добавлено: {counts['added']} · Обновлено: {counts['updated']} · Пропущено: {skipped} · Ошибки: {counts['error'] + counts[None]}",
        ]
        if batch["rejected"]:
            result.append(f"Не включено по предпросмотру: {batch['rejected']}.")
        if counts["conflict"]:
            result.append(f"Конфликтов среди пропущенных: {counts['conflict']}.")
        if counts[None]:
            result.append(
                f"Осталось обработать: {counts[None]}. Если срок кнопок истёк, пришлите файл повторно."
            )
        for row in rows:
            if row["detail"]:
                x = Lesson.load(row["lesson"])
                result.append(
                    f"{x.day:%d.%m.%Y} {x.start:%H:%M} {x.subject} ({x.source}): {row['detail']}"
                )
        return "\n".join(result), mode if batch["state"] == "partial" else None

    def process(self, token, mode):
        for row in self.store.pending(token):
            seq = row["seq"]
            lesson = Lesson.load(row["lesson"])
            operation = f"{token}:{seq}"
            try:
                if row["kind"] is None:
                    plan = self.calendar.prepare(lesson, mode, operation)
                    if plan is None:
                        self.store.record(token, seq, "skipped")
                        continue
                    self.store.save_plan(token, seq, plan)
                    self.calendar.apply(plan, operation)
                else:
                    plan = Plan(row["kind"], row["href"], row["uid"], row["etag"], row["ics"])
                    self.calendar.resume(lesson, plan, operation)
                self.store.record(token, seq, plan.kind, lesson=lesson, plan=plan)
            except Conflict as exc:
                self.store.record(token, seq, "conflict", str(exc))
            except CalendarError as exc:
                log.warning("Ошибка CalDAV: %s", exc)
                if exc.retryable:
                    self.store.record(token, seq, None, str(exc))
                    # Avoid trying every remaining row during an outage/rate limit.
                    break
                self.store.record(token, seq, "error", str(exc))
