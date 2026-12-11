import asyncio
from types import SimpleNamespace

import pytest

from gamebot.ai import AIService, AIServiceError


def test_web_discovery_requires_citations_and_planner_grounds_evidence(monkeypatch) -> None:
    async def scenario() -> None:
        service = AIService("test-key", "test-model")
        url = "https://example.com/games"
        citation = SimpleNamespace(type="url_citation", url=url)
        content = SimpleNamespace(annotations=[citation])
        response = SimpleNamespace(
            status="completed", output_text="Game One is trending in 2026.",
            output=[SimpleNamespace(type="message", content=[content])],
        )

        async def fake_create(**kwargs):
            assert kwargs["tools"] == [{"type": "web_search"}]
            assert kwargs["store"] is False
            return response

        async def fake_completion(system: str, user: str) -> dict:
            return {
                "search": "", "titles": [], "exclude_genres": [], "require_platforms": [],
                "web_titles": [
                    {"title": "Game One", "evidence": "trending in 2026", "source": url},
                    {"title": "Game Two", "evidence": "trending in 2026", "source": url},
                    {"title": "Game One", "evidence": "made up", "source": url},
                    {"title": "Game One", "evidence": "trending in 2026", "source": "https://fake.example"},
                ],
            }

        monkeypatch.setattr(service.client.responses, "create", fake_create)
        monkeypatch.setattr(service, "_json_completion", fake_completion)
        try:
            web_results = await service.discover_games("новинки", ["кооператив"])
            plan = await service.plan_search("новинки", [], web_results)
            assert plan["web_titles"] == [{"title": "Game One", "evidence": "trending in 2026", "source": url}]
            content.annotations = []
            with pytest.raises(AIServiceError, match="no cited sources"):
                await service.discover_games(None, [])
        finally:
            await service.close()

    asyncio.run(scenario())


def test_plan_search_keeps_only_items_grounded_in_user_text(monkeypatch) -> None:
    async def scenario() -> None:
        service = AIService("test-key", "test-model")

        async def fake_completion(system: str, user: str) -> dict:
            return {
                "search": "Warhammer 40,000",
                "exclude_genres": [
                    {"genre": "Simulator", "evidence": "без симов и стройки"},
                    {"genre": "Shooter", "evidence": "шутеры"},
                    {"genre": "Role-playing (RPG)", "evidence": "without quote"},
                ],
                "require_platforms": [{"platform": "Xbox", "evidence": "желательно на хбокс"}],
            }

        monkeypatch.setattr(service, "_json_completion", fake_completion)
        try:
            plan = await service.plan_search("ваха", ["Без симов и стройки", "желательно на хбокс"])
            assert plan["exclude_genres"] == ["Simulator"]
            assert plan["require_platforms"] == ["Xbox"]
        finally:
            await service.close()

    asyncio.run(scenario())


def test_plan_search_cleans_title_suggestions(monkeypatch) -> None:
    async def scenario() -> None:
        service = AIService("test-key", "test-model")

        async def fake_completion(system: str, user: str) -> dict:
            return {
                "search": "",
                "titles": ["  Subnautica 2  ", "", 42, "Subnautica 2", *[f"Game {i}" for i in range(20)]],
                "exclude_genres": [],
                "require_platforms": [],
            }

        monkeypatch.setattr(service, "_json_completion", fake_completion)
        try:
            plan = await service.plan_search("подводные исследования", [])
            assert plan["titles"][:2] == ["Subnautica 2", "Subnautica 2"]
            assert len(plan["titles"]) == 12
        finally:
            await service.close()

    asyncio.run(scenario())


def test_score_games_keeps_only_valid_ids_and_scores(monkeypatch) -> None:
    async def scenario() -> None:
        service = AIService("test-key", "test-model")

        async def fake_completion(system: str, user: str) -> dict:
            return {
                "scores": [
                    {"game_id": 1, "score": 85},
                    {"game_id": 2, "score": 150},
                    {"game_id": 3, "score": 40},
                    {"game_id": 99, "score": 90},
                    {"game_id": 1, "score": "70"},
                ]
            }

        monkeypatch.setattr(service, "_json_completion", fake_completion)
        try:
            games = [{"id": 1}, {"id": 2}, {"id": 3}]
            assert await service.score_games(games, [], None) == {1: 85, 3: 40}
        finally:
            await service.close()

    asyncio.run(scenario())


def test_explain_game_returns_russian_reason_and_translation(monkeypatch) -> None:
    async def scenario() -> None:
        service = AIService("test-key", "test-model")

        async def fake_completion(system: str, user: str) -> dict:
            return {"reason": "Подходит для совместной игры.", "description_ru": "Команда исследует станцию."}

        monkeypatch.setattr(service, "_json_completion", fake_completion)
        try:
            game = {"id": 1, "name": "Example", "summary": "A team explores an abandoned station."}
            assert await service.explain_game(game, [], None) == (
                "Подходит для совместной игры.",
                "Команда исследует станцию.",
            )
            assert await service.explain_game({"id": 2, "name": "Another"}, [], None) == (
                "Подходит для совместной игры.",
                "",
            )
        finally:
            await service.close()

    asyncio.run(scenario())


def test_web_reviews_uses_web_search_and_treats_empty_answer_as_none() -> None:
    async def scenario() -> None:
        service = AIService("test-key", "test-model")
        calls = []

        async def fake_create(**kwargs):
            calls.append(kwargs)
            return SimpleNamespace(output_text="  Оценки\n  нормальные.  ")

        service.client.responses.create = fake_create
        try:
            assert await service.web_reviews("Example") == "Оценки нормальные."
            assert calls[0]["tools"] == [{"type": "web_search"}]
            assert calls[0]["input"] == "Игра: Example"

            async def empty_create(**kwargs):
                return SimpleNamespace(output_text="")

            service.client.responses.create = empty_create
            assert await service.web_reviews("Example") is None
        finally:
            await service.close()

    asyncio.run(scenario())
