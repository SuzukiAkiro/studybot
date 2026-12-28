import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    token: str = field(repr=False)
    username: str = field(repr=False)
    password: str = field(repr=False)
    zone: ZoneInfo
    database: Path
    allowed_users: frozenset[int]

    @classmethod
    def from_env(cls):
        def required(name):
            value = os.getenv(name, "").strip()
            if not value:
                raise ConfigError(f"Задайте {name} в окружении (см. .env.example).")
            return value

        token, username, password = map(
            required,
            (
                "TELEGRAM_BOT_TOKEN",
                "CALDAV_USERNAME",
                "CALDAV_APP_PASSWORD",
            ),
        )
        if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
            raise ConfigError("Неверный формат TELEGRAM_BOT_TOKEN.")
        if "@" not in username or any(c.isspace() for c in username):
            raise ConfigError("CALDAV_USERNAME должен быть email Apple Account.")
        if not re.fullmatch(r"[A-Za-z]{4}(?:-[A-Za-z]{4}){3}", password):
            raise ConfigError(
                "CALDAV_APP_PASSWORD: нужен пароль приложения Apple из четырёх групп по четыре буквы."
            )
        allowed = os.getenv("TELEGRAM_ALLOWED_USER_IDS", "").strip()
        if allowed and not re.fullmatch(r"[1-9][0-9]*(\s*,\s*[1-9][0-9]*)*", allowed):
            raise ConfigError(
                "TELEGRAM_ALLOWED_USER_IDS: перечислите числовые Telegram ID через запятую."
            )
        users = frozenset(int(x) for x in allowed.split(",")) if allowed else frozenset()
        if any(user >= 2**63 for user in users):
            raise ConfigError("Слишком большой числовой Telegram ID.")
        try:
            zone = ZoneInfo(os.getenv("TIMEZONE", "Asia/Yekaterinburg"))
        except (ValueError, ZoneInfoNotFoundError):
            raise ConfigError(
                "TIMEZONE должен быть именем из базы IANA, например Asia/Yekaterinburg."
            ) from None
        value = os.getenv("DATABASE_URL", "").strip() or os.getenv(
            "SQLITE_PATH", "data/studybot.sqlite3"
        )
        if value.startswith("sqlite:///"):
            value = value.removeprefix("sqlite:///")
        elif "://" in value:
            raise ConfigError("Поддерживается только SQLite: путь или sqlite:///путь.")
        if not value or value == ":memory:":
            raise ConfigError("Укажите постоянный путь к файлу SQLite.")
        return cls(token, username, password, zone, Path(value).expanduser().resolve(), users)
