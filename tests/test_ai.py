import asyncio

from gamebot.ai import AIService


def test_choose_game_returns_russian_reason_and_translation(monkeypatch) -> None:
    async def scenario() -> None:
        service = AIService("test-key", "test-model")

        async def fake_completion(system: str, user: str) -> dict:
            return {
                "game_id": 1,
                "reason": "Подходит для совместной игры.",
                "description_ru": "Команда исследует заброшенную станцию.",
            }

        monkeypatch.setattr(service, "_json_completion", fake_completion)
        try:
            result = await service.choose_game(
                [{"id": 1, "name": "Example", "summary": "A team explores an abandoned station."}],
                [],
                None,
            )
            assert result == (
                1,
                "Подходит для совместной игры.",
                "Команда исследует заброшенную станцию.",
            )

            async def missing_summary_completion(system: str, user: str) -> dict:
                return {
                    "game_id": 2,
                    "reason": "Хорошо подходит компании.",
                    "description_ru": "Описание, которого нет в источнике.",
                }

            monkeypatch.setattr(service, "_json_completion", missing_summary_completion)
            result = await service.choose_game([{"id": 2, "name": "Another example"}], [], None)
            assert result == (2, "Хорошо подходит компании.", "")

            async def no_match_completion(system: str, user: str) -> dict:
                return {"game_id": None, "reason": "Пока нет подходящего варианта.", "description_ru": ""}

            monkeypatch.setattr(service, "_json_completion", no_match_completion)
            assert await service.choose_game([{"id": 2, "name": "Another example"}], [], None) == (
                None, "Пока нет подходящего варианта.", ""
            )
        finally:
            await service.close()

    asyncio.run(scenario())
