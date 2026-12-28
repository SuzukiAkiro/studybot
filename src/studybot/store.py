import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .icloud import Plan
from .models import Lesson

TTL = 30 * 60
SCHEMA = """
CREATE TABLE IF NOT EXISTS imports (
    id TEXT PRIMARY KEY, owner INTEGER NOT NULL, chat INTEGER NOT NULL,
    scope TEXT NOT NULL, expires REAL NOT NULL, mode TEXT,
    state TEXT NOT NULL DEFAULT 'pending', rejected INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS rows (
    import_id TEXT NOT NULL REFERENCES imports(id), seq INTEGER NOT NULL,
    lesson TEXT NOT NULL, kind TEXT, href TEXT, uid TEXT, etag TEXT, ics TEXT,
    outcome TEXT, detail TEXT NOT NULL DEFAULT '', PRIMARY KEY(import_id, seq)
);
CREATE TABLE IF NOT EXISTS links (
    scope TEXT NOT NULL, lesson_key TEXT NOT NULL, uid TEXT NOT NULL, href TEXT NOT NULL,
    PRIMARY KEY (scope, lesson_key)
);
"""


class StateError(ValueError):
    pass


class Store:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def initialize(self):
        with self.connect() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(SCHEMA)
            # Called only after obtaining the exclusive instance lock.
            db.execute("UPDATE imports SET state = 'partial' WHERE state = 'running'")

    def stage(self, owner, chat, scope, schedule) -> str:
        token = secrets.token_urlsafe(16)
        with self.connect() as db:
            db.execute(
                "INSERT INTO imports (id, owner, chat, scope, expires, rejected) VALUES (?,?,?,?,?,?)",
                (token, owner, chat, scope, time.time() + TTL, len(schedule.issues)),
            )
            db.executemany(
                "INSERT INTO rows (import_id, seq, lesson) VALUES (?,?,?)",
                ((token, n, lesson.dump()) for n, lesson in enumerate(schedule.lessons)),
            )
        return token

    def claim(self, token, owner, chat, scope, action):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            batch = db.execute(
                "SELECT * FROM imports WHERE id=? AND owner=? AND chat=?", (token, owner, chat)
            ).fetchone()
            if batch is None:
                raise StateError("Это подтверждение недоступно для этого пользователя или чата.")
            if time.time() >= batch["expires"]:
                raise StateError("Срок подтверждения истёк. Пришлите файл повторно.")
            if batch["scope"] != scope:
                raise StateError("Календарь или часовой пояс изменился. Пришлите файл повторно.")
            match batch["state"]:
                case "done":
                    return "done", batch["mode"]
                case "cancelled":
                    return "cancelled", None
                case "running":
                    raise StateError("Импорт уже выполняется.")
            mode = batch["mode"]
            if action == "cancel" and not mode:
                db.execute("UPDATE imports SET state='cancelled' WHERE id=?", (token,))
                return "cancelled", None
            if mode and mode != action:
                raise StateError("Режим уже выбран. Для повтора нажмите кнопку выбранного режима.")
            db.execute("UPDATE imports SET state='running', mode=? WHERE id=?", (action, token))
            return "running", action

    def pending(self, token):
        with self.connect() as db:
            return db.execute(
                "SELECT * FROM rows WHERE import_id=? AND outcome IS NULL ORDER BY seq", (token,)
            ).fetchall()

    def save_plan(self, token, seq, plan: Plan):
        with self.connect() as db:
            db.execute(
                "UPDATE rows SET kind=?, href=?, uid=?, etag=?, ics=? WHERE import_id=? AND seq=?",
                (plan.kind, plan.href, plan.uid, plan.etag, plan.ics, token, seq),
            )

    def record(
        self,
        token,
        seq,
        outcome,
        detail="",
        *,
        lesson: Lesson | None = None,
        plan: Plan | None = None,
    ):
        with self.connect() as db:
            db.execute(
                "UPDATE rows SET outcome=?, detail=?, ics=CASE WHEN ? IS NULL THEN ics END WHERE import_id=? AND seq=?",
                (outcome, detail, outcome, token, seq),
            )
            if lesson is not None and plan is not None:
                scope = db.execute("SELECT scope FROM imports WHERE id=?", (token,)).fetchone()[0]
                db.execute(
                    """INSERT INTO links VALUES (?,?,?,?) ON CONFLICT(scope, lesson_key)
                              DO UPDATE SET uid=excluded.uid, href=excluded.href""",
                    (scope, lesson.key, plan.uid, plan.href),
                )

    def finish(self, token):
        with self.connect() as db:
            db.execute(
                """UPDATE imports SET state=CASE WHEN EXISTS (
                            SELECT 1 FROM rows WHERE import_id=? AND outcome IS NULL
                          ) THEN 'partial' ELSE 'done' END WHERE id=? AND state='running'""",
                (token, token),
            )

    def report(self, token):
        with self.connect() as db:
            batch = db.execute(
                "SELECT rejected, state FROM imports WHERE id=?", (token,)
            ).fetchone()
            return batch, db.execute(
                "SELECT lesson, outcome, detail FROM rows WHERE import_id=? ORDER BY seq", (token,)
            ).fetchall()
