import json
import unicodedata
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

GROUP = "82553"


def normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def localize(day: date, clock: time, zone: ZoneInfo) -> datetime:
    naive = datetime.combine(day, clock)
    instants = {
        instant
        for fold in (0, 1)
        if (instant := naive.replace(tzinfo=zone, fold=fold).astimezone(UTC))
        .astimezone(zone)
        .replace(tzinfo=None)
        == naive
    }
    if len(instants) != 1:
        raise ValueError("Локальное время неоднозначно или не существует в этом часовом поясе")
    return instants.pop()


@dataclass(frozen=True)
class Lesson:
    day: date
    start: time
    end: time
    subject: str
    teacher: str
    room: str
    source: str
    raw: str

    @property
    def key(self) -> str:
        return json.dumps([self.day.isoformat(), self.start.isoformat(), normalize(self.subject)])

    def interval(self, zone: ZoneInfo) -> tuple[datetime, datetime]:
        if self.start >= self.end:
            raise ValueError("Начало должно быть раньше окончания в пределах одного дня")
        start, end = localize(self.day, self.start, zone), localize(self.day, self.end, zone)
        if start >= end:
            raise ValueError("Некорректный интервал в выбранном часовом поясе")
        return start, end

    def dump(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, default=lambda v: v.isoformat())

    @classmethod
    def load(cls, data: str) -> "Lesson":
        payload = json.loads(data)
        payload["day"] = date.fromisoformat(payload["day"])
        for name in ("start", "end"):
            payload[name] = time.fromisoformat(payload[name])
        return cls(**payload)


@dataclass(frozen=True)
class Issue:
    source: str
    raw: str
    reason: str


@dataclass
class Schedule:
    lessons: list[Lesson]
    issues: list[Issue]
    academic_year: int | None = None

    def add(self, lesson: Lesson, zone: ZoneInfo) -> None:
        lesson.interval(zone)
        self.lessons.append(lesson)

    def deduplicate(self) -> None:
        groups: dict[str, list[Lesson]] = {}
        for lesson in self.lessons:
            groups.setdefault(lesson.key, []).append(lesson)
        self.lessons = []
        for candidates in groups.values():
            if len({(x.end, normalize(x.teacher), normalize(x.room)) for x in candidates}) > 1:
                for x in candidates:
                    self.issues.append(
                        Issue(x.source, x.raw, "Конфликт строк: совпадают дата, начало и предмет")
                    )
            else:
                self.lessons.append(candidates[0])
                for x in candidates[1:]:
                    self.issues.append(
                        Issue(x.source, x.raw, "Повтор строки; оставлен один экземпляр")
                    )
        self.lessons.sort(key=lambda x: (x.day, x.start, x.subject))
