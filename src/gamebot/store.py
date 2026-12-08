from datetime import datetime, timezone
import asyncio
import json

import aiosqlite


DEFAULT_PREFERENCES = [
    "кооперативные игры для компании от 3 человек",
    "не MMO; избегать сверхпопулярных соревновательных игр и корейских гача-игр",
    "предпочитать Xbox; если игра только в Steam, желательна совместимость со Steam Deck",
]


class Store:
    def __init__(self, path: str) -> None:
        self.path = path
        self.db: aiosqlite.Connection | None = None
        self._ai_limit_lock = asyncio.Lock()

    async def open(self) -> None:
        self.db = await aiosqlite.connect(self.path)
        self.db.row_factory = aiosqlite.Row
        await self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS chats (
                chat_id INTEGER PRIMARY KEY,
                preferences TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS recommendations (
                id INTEGER PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                game_id INTEGER NOT NULL,
                game_name TEXT NOT NULL,
                telegram_message_id INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS recommendations_chat_date
                ON recommendations(chat_id, created_at);
            CREATE TABLE IF NOT EXISTS preference_signals (
                id INTEGER PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                sentiment TEXT NOT NULL,
                signal TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS chat_preferences (
                id INTEGER PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                preference TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS ai_calls (
                chat_id INTEGER NOT NULL,
                called_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS ai_calls_chat_date ON ai_calls(chat_id, called_at);
            """
        )
        await self.db.commit()

    async def close(self) -> None:
        if self.db:
            await self.db.close()

    def _connection(self) -> aiosqlite.Connection:
        if self.db is None:
            raise RuntimeError("Store is not open")
        return self.db

    async def ensure_chat(self, chat_id: int) -> None:
        await self._connection().execute(
            "INSERT OR IGNORE INTO chats(chat_id, preferences) VALUES (?, ?)",
            (chat_id, json.dumps(DEFAULT_PREFERENCES, ensure_ascii=False)),
        )
        await self._connection().commit()

    async def preferences(self, chat_id: int) -> list[str]:
        await self.ensure_chat(chat_id)
        cursor = await self._connection().execute(
            "SELECT preferences FROM chats WHERE chat_id = ?", (chat_id,)
        )
        row = await cursor.fetchone()
        return json.loads(row["preferences"])

    async def recent_games(self, chat_id: int, limit: int = 20) -> list[dict]:
        cursor = await self._connection().execute(
            "SELECT id, game_id, game_name, telegram_message_id FROM recommendations "
            "WHERE chat_id = ? ORDER BY created_at DESC LIMIT ?",
            (chat_id, limit),
        )
        return [dict(row) for row in await cursor.fetchall()]

    async def recommendation_for_message(self, chat_id: int, message_id: int) -> dict | None:
        cursor = await self._connection().execute(
            "SELECT id, game_id, game_name FROM recommendations "
            "WHERE chat_id = ? AND telegram_message_id = ?",
            (chat_id, message_id),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def save_recommendation(
        self, chat_id: int, game_id: int, game_name: str, telegram_message_id: int
    ) -> None:
        await self._connection().execute(
            "INSERT INTO recommendations(chat_id, game_id, game_name, telegram_message_id, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (chat_id, game_id, game_name, telegram_message_id, datetime.now(timezone.utc).isoformat()),
        )
        await self._connection().commit()

    async def save_signal(self, chat_id: int, sentiment: str, signal: str) -> None:
        await self._connection().execute(
            "INSERT INTO preference_signals(chat_id, sentiment, signal, created_at) VALUES (?, ?, ?, ?)",
            (chat_id, sentiment, signal[:250], datetime.now(timezone.utc).isoformat()),
        )
        await self._connection().commit()

    async def save_preference(self, chat_id: int, preference: str) -> None:
        await self.ensure_chat(chat_id)
        await self._connection().execute(
            "INSERT INTO chat_preferences(chat_id, preference, created_at) VALUES (?, ?, ?)",
            (chat_id, preference[:250], datetime.now(timezone.utc).isoformat()),
        )
        await self._connection().commit()

    async def preferences_with_signals(self, chat_id: int) -> list[str]:
        base = await self.preferences(chat_id)
        cursor = await self._connection().execute(
            "SELECT preference FROM chat_preferences WHERE chat_id = ? ORDER BY id",
            (chat_id,),
        )
        preferences = [f"Пожелание: {row['preference']}" for row in await cursor.fetchall()]
        cursor = await self._connection().execute(
            "SELECT sentiment, signal FROM preference_signals WHERE chat_id = ? "
            "ORDER BY created_at DESC LIMIT 20",
            (chat_id,),
        )
        signals = [
            f"{row['sentiment']}: {row['signal']}"
            for row in await cursor.fetchall()
        ]
        return base + preferences + list(reversed(signals))

    async def consume_ai_call(self, chat_id: int, daily_limit: int) -> bool:
        db = self._connection()
        async with self._ai_limit_lock:
            now = datetime.now(timezone.utc)
            day_start = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
            await db.execute("DELETE FROM ai_calls WHERE called_at < ?", (day_start,))
            cursor = await db.execute(
                "SELECT COUNT(*) AS total FROM ai_calls WHERE chat_id = ? AND called_at >= ?",
                (chat_id, day_start),
            )
            row = await cursor.fetchone()
            if row["total"] >= daily_limit:
                await db.commit()
                return False
            await db.execute(
                "INSERT INTO ai_calls(chat_id, called_at) VALUES (?, ?)",
                (chat_id, now.isoformat()),
            )
            await db.commit()
            return True

    async def chat_ids(self) -> list[int]:
        cursor = await self._connection().execute("SELECT chat_id FROM chats")
        return [row["chat_id"] for row in await cursor.fetchall()]
