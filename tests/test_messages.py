import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from gamebot.main import GameBot
from gamebot.store import Store


def test_private_preferences_persist_and_group_scope_is_respected(tmp_path) -> None:
    async def scenario() -> None:
        store = Store(str(tmp_path / "bot.sqlite3"))
        await store.open()
        bot = GameBot.__new__(GameBot)
        bot.settings = SimpleNamespace(allowed_chat_ids=frozenset({1, -2}), message_scope="addressed", max_ai_calls_per_chat_per_day=30)
        bot.store = store
        bot.bot_id = 99
        bot.bot_username = "game_bot"
        bot.ai = SimpleNamespace(interpret_feedback=AsyncMock(return_value={
            "kind": "preference", "signal": "Исключить симуляторы", "game_id": None, "sentiment": "neutral",
        }))
        private = SimpleNamespace(chat=SimpleNamespace(id=1, type="private"), text="исключи симы",
                                  from_user=SimpleNamespace(is_bot=False), reply_to_message=None, answer=AsyncMock())
        await bot.on_text(private)
        assert "Пожелание: Исключить симуляторы" in await store.preferences_with_signals(1)
        private.answer.assert_awaited_once()

        group = SimpleNamespace(chat=SimpleNamespace(id=-2, type="group"), text="игнорируй файтинги",
                                from_user=SimpleNamespace(is_bot=False), reply_to_message=None, answer=AsyncMock())
        await bot.on_text(group)
        assert bot.ai.interpret_feedback.await_count == 1
        group.text = "@game_bot игнорируй файтинги"
        bot.ai.interpret_feedback.return_value = {
            "kind": "preference", "signal": "Исключить файтинги", "game_id": None, "sentiment": "neutral",
        }
        await bot.on_text(group)
        assert "Пожелание: Исключить файтинги" in await store.preferences_with_signals(-2)
        assert "Пожелание: Исключить файтинги" not in await store.preferences_with_signals(1)
        await store.close()

        reopened = Store(str(tmp_path / "bot.sqlite3"))
        await reopened.open()
        assert "Пожелание: Исключить симуляторы" in await reopened.preferences_with_signals(1)
        await reopened.close()

    asyncio.run(scenario())


def test_reply_can_be_global_preference_or_game_feedback(tmp_path) -> None:
    async def scenario() -> None:
        store = Store(str(tmp_path / "bot.sqlite3"))
        await store.open()
        await store.save_recommendation(1, 123, "Arctic Drive", 50)
        bot = GameBot.__new__(GameBot)
        bot.settings = SimpleNamespace(allowed_chat_ids=frozenset({1}), message_scope="addressed", max_ai_calls_per_chat_per_day=30)
        bot.store = store
        bot.bot_id = 99
        bot.bot_username = "game_bot"
        bot.ai = SimpleNamespace(interpret_feedback=AsyncMock(return_value={
            "kind": "preference", "signal": "Исключить симуляторы", "game_id": None, "sentiment": "neutral",
        }))
        reply = SimpleNamespace(message_id=50, from_user=SimpleNamespace(id=99, is_bot=True))
        message = SimpleNamespace(chat=SimpleNamespace(id=1, type="private"), text="исключи симы",
                                  from_user=SimpleNamespace(is_bot=False), reply_to_message=reply, answer=AsyncMock())
        await bot.on_text(message)
        assert "Пожелание: Исключить симуляторы" in await store.preferences_with_signals(1)

        message.text = "это говно"
        bot.ai.interpret_feedback.return_value = {
            "kind": "feedback", "signal": "игра не понравилась", "game_id": 123, "sentiment": "negative",
        }
        await bot.on_text(message)
        assert any("Arctic Drive: игра не понравилась" in item for item in await store.preferences_with_signals(1))

        message.text = "это странно"
        bot.ai.interpret_feedback.return_value = {"kind": "unclear", "signal": "", "game_id": None}
        before = await store.preferences_with_signals(1)
        await bot.on_text(message)
        assert await store.preferences_with_signals(1) == before
        assert "Уточните" in message.answer.await_args.args[0]
        await store.close()

    asyncio.run(scenario())


def test_recommend_command_acknowledges_before_search() -> None:
    async def scenario() -> None:
        bot = GameBot.__new__(GameBot)
        bot.settings = SimpleNamespace(allowed_chat_ids=frozenset({1}))
        message = SimpleNamespace(chat=SimpleNamespace(id=1), answer=AsyncMock())

        async def recommend(message_arg, request) -> None:
            message.answer.assert_awaited_once()
            assert request == "страшилки"

        bot.recommend = recommend
        await bot.recommend_command(message, SimpleNamespace(args="страшилки"))

    asyncio.run(scenario())


def test_recommendation_uses_preferences_and_reports_review_sources(tmp_path) -> None:
    async def scenario() -> None:
        store = Store(str(tmp_path / "bot.sqlite3"))
        await store.open()
        await store.save_preference(1, "Исключить симуляторы")
        bot = GameBot.__new__(GameBot)
        bot.settings = SimpleNamespace(allowed_chat_ids=frozenset({1}), max_ai_calls_per_chat_per_day=30)
        bot.store = store
        game = {
            "id": 123, "name": "Example", "rating": 80.4, "rating_count": 8,
            "websites": [{"url": "https://store.steampowered.com/app/123/"}],
        }
        bot.catalog = SimpleNamespace(
            candidates=AsyncMock(return_value=[game]),
            steam_reviews=AsyncMock(return_value={
                "total_reviews": 10, "total_positive": 7,
                "reviews": [{"positive": True, "text": "Good"}],
            }),
            screenshot_for_game=AsyncMock(return_value=None),
        )
        bot.ai = SimpleNamespace(
            choose_game=AsyncMock(return_value=(123, "Для компании отлично.", "Команда исследует станцию.")),
            review_summary=AsyncMock(return_value="В одном отзыве хвалят кооператив."),
        )
        message = SimpleNamespace(answer=AsyncMock(return_value=SimpleNamespace(message_id=55)))
        await bot._recommend_to_chat(1, None, message)
        preferences = bot.ai.choose_game.await_args.args[1]
        assert "Пожелание: Исключить симуляторы" in preferences
        text = message.answer.await_args.args[0]
        assert "IGDB: 80/100, оценок: 8" in text
        assert "Steam: 7/10 положительных отзывов" in text
        assert "небольшая выборка" in text
        assert (await store.recent_games(1))[0]["game_id"] == 123
        await store.close()

    asyncio.run(scenario())
