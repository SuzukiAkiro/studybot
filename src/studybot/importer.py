import logging
import threading
from collections import Counter
from dataclasses import dataclass

from .icloud import CalendarError, Conflict, ICloud, Plan
from .models import Lesson
from .store import Store

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ImportDetail:
    lesson: Lesson
    reason: str


@dataclass(frozen=True)
class ImportReport:
    added: int = 0
    updated: int = 0
    skipped: int = 0
    conflicts: int = 0
    rejected: int = 0
    errors: int = 0
    pending: int = 0
    cancelled: bool = False
    details: tuple[ImportDetail, ...] = ()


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
                return ImportReport(cancelled=True), None
            if state == "running":
                try:
                    self.process(token, mode)
                finally:
                    self.store.finish(token)
            batch, rows = self.store.report(token)
        counts = Counter(row["outcome"] for row in rows)
        result = ImportReport(
            added=counts["added"],
            updated=counts["updated"],
            skipped=counts["skipped"] + counts["conflict"] + batch["rejected"],
            conflicts=counts["conflict"],
            rejected=batch["rejected"],
            errors=counts["error"],
            pending=counts[None],
            details=tuple(
                ImportDetail(Lesson.load(row["lesson"]), row["detail"])
                for row in rows
                if row["detail"]
            ),
        )
        return result, mode if batch["state"] == "partial" else None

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
