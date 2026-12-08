from dataclasses import dataclass
import os

from dotenv import load_dotenv


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str
    openai_api_key: str
    igdb_client_id: str
    igdb_client_secret: str
    openai_model: str
    schedule_cron: str
    timezone: str
    message_scope: str
    max_ai_calls_per_chat_per_day: int
    database_path: str

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()
        required = {
            "TELEGRAM_BOT_TOKEN": os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            "OPENAI_API_KEY": os.getenv("OPENAI_API_KEY", "").strip(),
            "IGDB_CLIENT_ID": os.getenv("IGDB_CLIENT_ID", "").strip(),
            "IGDB_CLIENT_SECRET": os.getenv("IGDB_CLIENT_SECRET", "").strip(),
        }
        missing = [name for name, value in required.items() if not value]
        if missing:
            raise ValueError(f"Missing required environment variables: {', '.join(missing)}")

        scope = os.getenv("MESSAGE_SCOPE", "addressed").strip().lower()
        if scope not in {"addressed", "all"}:
            raise ValueError("MESSAGE_SCOPE must be 'addressed' or 'all'")

        try:
            max_calls = int(os.getenv("MAX_AI_CALLS_PER_CHAT_PER_DAY", "30"))
        except ValueError as exc:
            raise ValueError("MAX_AI_CALLS_PER_CHAT_PER_DAY must be an integer") from exc
        if max_calls < 1:
            raise ValueError("MAX_AI_CALLS_PER_CHAT_PER_DAY must be at least 1")

        return cls(
            telegram_bot_token=required["TELEGRAM_BOT_TOKEN"],
            openai_api_key=required["OPENAI_API_KEY"],
            igdb_client_id=required["IGDB_CLIENT_ID"],
            igdb_client_secret=required["IGDB_CLIENT_SECRET"],
            openai_model=os.getenv("OPENAI_MODEL", "gpt-4.1-mini").strip() or "gpt-4.1-mini",
            schedule_cron=os.getenv("SCHEDULE_CRON", "0 18 * * 5").strip(),
            timezone=os.getenv("TIMEZONE", "UTC").strip(),
            message_scope=scope,
            max_ai_calls_per_chat_per_day=max_calls,
            database_path=os.getenv("DATABASE_PATH", "data/gamebot.sqlite3").strip(),
        )
