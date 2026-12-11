import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendPhoto

from gamebot.ai import AIServiceError
from gamebot.catalog import CatalogError
from gamebot.main import GameBot, _pick_weighted, _recommendation_caption
from gamebot.store import Store

PLAN = {"search": "", "titles": [], "exclude_genres": [], "require_platforms": []}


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


def test_neutral_replies_are_saved_for_the_referenced_game(tmp_path) -> None:
    async def scenario() -> None:
        store = Store(str(tmp_path / "bot.sqlite3"))
        await store.open()
        try:
            await store.save_recommendation(1, 123, "Sea of Thieves", 50)
            bot = GameBot.__new__(GameBot)
            bot.settings = SimpleNamespace(allowed_chat_ids=frozenset({1}), message_scope="addressed", max_ai_calls_per_chat_per_day=30)
            bot.store = store
            bot.bot_id = 99
            bot.bot_username = "game_bot"
            bot.ai = SimpleNamespace(interpret_feedback=AsyncMock())
            reply = SimpleNamespace(message_id=50, from_user=SimpleNamespace(id=99, is_bot=True))
            message = SimpleNamespace(chat=SimpleNamespace(id=1, type="group"), text="",
                                      from_user=SimpleNamespace(is_bot=False), reply_to_message=reply, answer=AsyncMock())
            for text in ("Уже играли", "Норм но уже играли", "Норм"):
                message.text = text
                bot.ai.interpret_feedback.return_value = {
                    "kind": "feedback", "signal": text, "game_id": 123, "sentiment": "neutral",
                }
                await bot.on_text(message)
                assert message.answer.await_args.args[0] == "Понял, учту ваш отзыв об игре «Sea of Thieves»."
                assert f"neutral: Sea of Thieves: {text}" in await store.preferences_with_signals(1)
            assert bot.ai.interpret_feedback.await_args.args[2] == 123

            bot.ai.interpret_feedback.return_value = {
                "kind": "feedback", "signal": "Норм", "game_id": None, "sentiment": "neutral",
            }
            before = await store.preferences_with_signals(1)
            await bot.on_text(message)
            assert await store.preferences_with_signals(1) == before
            assert "Уточните" in message.answer.await_args.args[0]
        finally:
            await store.close()

    asyncio.run(scenario())


def test_recommend_command_acknowledges_before_search() -> None:
    async def scenario() -> None:
        bot = GameBot.__new__(GameBot)
        bot.settings = SimpleNamespace(allowed_chat_ids=frozenset({1}), max_ai_calls_per_chat_per_day=30)
        bot.bot = SimpleNamespace(send_chat_action=AsyncMock())
        bot.store = SimpleNamespace(consume_ai_call=AsyncMock(return_value=True))
        bot._recent_statuses = {}
        bot.ai = SimpleNamespace(search_status=AsyncMock(return_value="Гляну, какие ужасы завезли!"))
        message = SimpleNamespace(chat=SimpleNamespace(id=1), answer=AsyncMock())

        async def recommend(message_arg, request) -> None:
            message.answer.assert_awaited_once()
            assert request == "страшилки"

        bot.recommend = recommend
        await bot.recommend_command(message, SimpleNamespace(args="страшилки"))
        bot.bot.send_chat_action.assert_awaited_once_with(1, "typing")
        bot.ai.search_status.assert_awaited_once_with("страшилки", [])
        assert message.answer.await_args.args[0] == "Гляну, какие ужасы завезли!"

    asyncio.run(scenario())


def test_recommendation_uses_preferences_and_reports_review_sources(tmp_path) -> None:
    async def scenario() -> None:
        store = Store(str(tmp_path / "bot.sqlite3"))
        await store.open()
        await store.save_preference(1, "Исключить симуляторы")
        bot = GameBot.__new__(GameBot)
        bot.settings = SimpleNamespace(
            allowed_chat_ids=frozenset({1}), max_ai_calls_per_chat_per_day=30, web_search_enabled=True
        )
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
            steam_deck_status=AsyncMock(return_value="проверено (Verified)"),
            screenshot_for_game=AsyncMock(return_value=None),
        )
        bot.ai = SimpleNamespace(
            discover_games=AsyncMock(side_effect=AIServiceError("unavailable")),
            plan_search=AsyncMock(return_value=PLAN),
            score_games=AsyncMock(return_value={123: 90}),
            explain_game=AsyncMock(return_value=("Для компании отлично.", "Команда исследует станцию.")),
            review_summary=AsyncMock(return_value="В одном отзыве хвалят кооператив."),
            web_reviews=AsyncMock(return_value="Критики ставят около 75, игроки ругают оптимизацию."),
        )
        message = SimpleNamespace(answer=AsyncMock(return_value=SimpleNamespace(message_id=55)))
        await bot._recommend_to_chat(1, None, message)
        preferences = bot.ai.score_games.await_args.args[1]
        assert "Пожелание: Исключить симуляторы" in preferences
        text = message.answer.await_args.args[0]
        assert "IGDB: 80/100 (8 оценок)" in text
        assert "Steam: 7/10 положительных отзывов" in text
        assert "В одном отзыве хвалят кооператив." in text
        assert "По нескольким отзывам Steam" not in text
        assert "Из сети" not in text
        bot.ai.review_summary.assert_awaited_once()
        assert bot.ai.review_summary.await_args.args[2] == "Критики ставят около 75, игроки ругают оптимизацию."
        bot.ai.web_reviews.assert_awaited_once_with("Example")
        bot.ai.discover_games.assert_awaited_once()
        assert (await store.recent_games(1))[0]["game_id"] == 123
        await store.close()

    asyncio.run(scenario())


def test_web_discovery_prioritizes_verified_titles_and_passes_evidence(tmp_path) -> None:
    async def scenario() -> None:
        store = Store(str(tmp_path / "bot.sqlite3"))
        await store.open()
        try:
            await store.save_preference(1, "предпочтение игр на хайпе")
            bot = GameBot.__new__(GameBot)
            bot.settings = SimpleNamespace(
                allowed_chat_ids=frozenset({1}), max_ai_calls_per_chat_per_day=30, web_search_enabled=True,
            )
            bot.store = store
            evidence = {"title": "Web Game", "evidence": "Web Game is popular", "source": "https://example.com/news"}
            game = {"id": 123, "name": "Web Game"}
            other_games = [{"id": i, "name": f"Other {i}"} for i in range(1, 41)]
            bot.catalog = SimpleNamespace(
                candidates_by_titles=AsyncMock(return_value=[game, {"id": 124, "name": "Web Game 2"}]),
                candidates=AsyncMock(return_value=other_games),
                steam_reviews=AsyncMock(return_value=None),
                screenshot_for_game=AsyncMock(return_value=None),
            )
            bot.ai = SimpleNamespace(
                discover_games=AsyncMock(return_value={"text": "Web Game is popular", "sources": [evidence["source"]]}),
                plan_search=AsyncMock(return_value={**PLAN, "web_titles": [evidence]}),
                score_games=AsyncMock(return_value={123: 90}),
                explain_game=AsyncMock(return_value=("Для компании.", "")),
                web_reviews=AsyncMock(return_value=None),
            )
            message = SimpleNamespace(answer=AsyncMock(return_value=SimpleNamespace(message_id=55)))
            await bot._recommend_to_chat(1, "новинки", message)
            assert "Пожелание: предпочтение игр на хайпе" in bot.ai.discover_games.await_args.args[1]
            bot.catalog.candidates_by_titles.assert_awaited_once_with(["Web Game"])
            scored, _, _, sources = bot.ai.score_games.await_args.args
            assert len(scored) == 30
            assert scored[0]["id"] == 123
            assert 124 not in {item["id"] for item in scored}
            assert sources == {123: evidence}
            assert "Источник подбора: https://example.com/news" in message.answer.await_args.args[0]
        finally:
            await store.close()

    asyncio.run(scenario())


def test_web_discovery_reserves_calls_for_recommendation() -> None:
    async def scenario() -> None:
        bot = GameBot.__new__(GameBot)
        bot.settings = SimpleNamespace(
            allowed_chat_ids=frozenset({1}), max_ai_calls_per_chat_per_day=4, web_search_enabled=True,
        )
        bot.store = SimpleNamespace(
            ensure_chat=AsyncMock(), preferences_with_signals=AsyncMock(return_value=[]),
            consume_ai_call=AsyncMock(side_effect=[False, True]), recent_games=AsyncMock(return_value=[]),
        )
        bot.ai = SimpleNamespace(discover_games=AsyncMock(), plan_search=AsyncMock(return_value=PLAN))
        bot.catalog = SimpleNamespace(candidates=AsyncMock(return_value=[]))
        message = SimpleNamespace(answer=AsyncMock())
        await bot._recommend_to_chat(1, None, message)
        bot.ai.discover_games.assert_not_awaited()
        bot.ai.plan_search.assert_awaited_once_with(None, [], None)
        assert bot.store.consume_ai_call.await_args_list[0].args == (1, 1)

    asyncio.run(scenario())


def test_status_falls_back_when_ai_unavailable() -> None:
    async def scenario() -> None:
        bot = GameBot.__new__(GameBot)
        bot.bot = SimpleNamespace(send_chat_action=AsyncMock())
        bot.settings = SimpleNamespace(max_ai_calls_per_chat_per_day=30)
        bot.store = SimpleNamespace(consume_ai_call=AsyncMock(return_value=True))
        bot._recent_statuses = {}
        bot.ai = SimpleNamespace(search_status=AsyncMock(side_effect=AIServiceError("unavailable")))
        message = SimpleNamespace(chat=SimpleNamespace(id=1), answer=AsyncMock())
        await bot._send_search_status(message, None)
        message.answer.assert_awaited_once()

    asyncio.run(scenario())


def test_status_avoids_repeating_previous_message_in_chat() -> None:
    async def scenario() -> None:
        bot = GameBot.__new__(GameBot)
        bot.bot = SimpleNamespace(send_chat_action=AsyncMock())
        bot.settings = SimpleNamespace(max_ai_calls_per_chat_per_day=30)
        bot.store = SimpleNamespace(consume_ai_call=AsyncMock(return_value=True))
        bot._recent_statuses = {1: ["Первый статус"]}
        bot.ai = SimpleNamespace(search_status=AsyncMock(side_effect=AIServiceError("unavailable")))
        message = SimpleNamespace(chat=SimpleNamespace(id=1), answer=AsyncMock())
        for _ in range(20):
            await bot._send_search_status(message, None)
        sent = [call.args[0] for call in message.answer.await_args_list]
        assert all(left != right for left, right in zip(sent, sent[1:]))
        assert bot.ai.search_status.await_args_list[0].args[1] == ["Первый статус"]

    asyncio.run(scenario())


def test_status_preserves_final_ai_call_for_recommendation() -> None:
    async def scenario() -> None:
        bot = GameBot.__new__(GameBot)
        bot.bot = SimpleNamespace(send_chat_action=AsyncMock())
        bot.settings = SimpleNamespace(max_ai_calls_per_chat_per_day=1)
        bot.store = SimpleNamespace(consume_ai_call=AsyncMock(return_value=False))
        bot._recent_statuses = {}
        bot.ai = SimpleNamespace(search_status=AsyncMock())
        message = SimpleNamespace(chat=SimpleNamespace(id=1), answer=AsyncMock())
        await bot._send_search_status(message, None)
        bot.store.consume_ai_call.assert_awaited_once_with(1, 0)
        bot.ai.search_status.assert_not_awaited()
        message.answer.assert_awaited_once()

    asyncio.run(scenario())


def test_recommendation_sends_photo_and_text_as_one_message(tmp_path) -> None:
    async def scenario() -> None:
        store = Store(str(tmp_path / "bot.sqlite3"))
        await store.open()
        bot = GameBot.__new__(GameBot)
        bot.settings = SimpleNamespace(allowed_chat_ids=frozenset({1}), max_ai_calls_per_chat_per_day=30, web_search_enabled=False)
        bot.store = store
        game = {"id": 123, "name": "Example", "websites": [{"url": "https://store.steampowered.com/app/123/"}]}
        bot.catalog = SimpleNamespace(
            candidates=AsyncMock(return_value=[game]),
            steam_reviews=AsyncMock(side_effect=CatalogError("unavailable")),
            steam_deck_status=AsyncMock(return_value=None),
            screenshot_for_game=AsyncMock(return_value="https://images.igdb.com/igdb/image/upload/t_screenshot_big/example.jpg"),
        )
        bot.ai = SimpleNamespace(
            plan_search=AsyncMock(return_value=PLAN),
            score_games=AsyncMock(return_value={123: 90}),
            explain_game=AsyncMock(return_value=("Для компании отлично.", "Команда исследует станцию.")),
            web_reviews=AsyncMock(return_value=None),
        )
        message = SimpleNamespace(
            answer=AsyncMock(),
            answer_photo=AsyncMock(return_value=SimpleNamespace(message_id=55)),
        )
        await bot._recommend_to_chat(1, None, message)
        message.answer.assert_not_awaited()
        message.answer_photo.assert_awaited_once()
        caption = message.answer_photo.await_args.kwargs["caption"]
        assert "Example" in caption and "Команда исследует станцию" in caption
        assert "Не удалось получить отзывы Steam" not in caption
        assert len(caption.encode("utf-16-le")) // 2 <= 1024
        assert (await store.recommendation_for_message(1, 55))["game_id"] == 123
        await store.close()

    asyncio.run(scenario())


def test_screenshot_send_failure_falls_back_to_one_text_message(tmp_path) -> None:
    async def scenario() -> None:
        store = Store(str(tmp_path / "bot.sqlite3"))
        await store.open()
        bot = GameBot.__new__(GameBot)
        bot.settings = SimpleNamespace(allowed_chat_ids=frozenset({1}), max_ai_calls_per_chat_per_day=30, web_search_enabled=False)
        bot.store = store
        bot.catalog = SimpleNamespace(
            candidates=AsyncMock(return_value=[{"id": 123, "name": "Example"}]),
            steam_reviews=AsyncMock(return_value=None),
            steam_deck_status=AsyncMock(return_value=None),
            screenshot_for_game=AsyncMock(return_value="https://images.igdb.com/image.jpg"),
        )
        bot.ai = SimpleNamespace(
            plan_search=AsyncMock(return_value=PLAN),
            score_games=AsyncMock(return_value={123: 90}),
            explain_game=AsyncMock(return_value=("Подойдёт для компании.", "")),
            web_reviews=AsyncMock(return_value=None),
        )
        error = TelegramBadRequest(method=SendPhoto(chat_id=1, photo="bad"), message="wrong file")
        message = SimpleNamespace(
            answer=AsyncMock(return_value=SimpleNamespace(message_id=55)),
            answer_photo=AsyncMock(side_effect=error),
        )
        await bot._recommend_to_chat(1, None, message)
        message.answer_photo.assert_awaited_once()
        message.answer.assert_awaited_once()
        assert (await store.recommendation_for_message(1, 55))["game_id"] == 123
        await store.close()

    asyncio.run(scenario())


def test_long_caption_keeps_facts_and_link_within_telegram_limit() -> None:
    caption = _recommendation_caption(
        "Example",
        ["🎮" * 800, "Длинное описание " * 100, "Отзывы " * 100],
        ["IGDB: 80/100 (8 оценок)", "https://store.steampowered.com/app/123/"],
    )
    assert len(caption.encode("utf-16-le")) // 2 <= 1024
    assert "IGDB: 80/100 (8 оценок)" in caption
    assert "https://store.steampowered.com/app/123/" in caption


def test_weighted_pick_favours_higher_scores_and_skips_zero_scores() -> None:
    import random

    rng = random.Random(1)
    picks = [_pick_weighted({1: 90, 2: 40, 3: 0}, rng) for _ in range(2000)]
    assert 3 not in picks
    assert picks.count(1) > picks.count(2) > 0
    assert _pick_weighted({1: 0}, rng) is None
