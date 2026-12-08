import asyncio

from gamebot.store import Store


def test_ai_call_limit_is_per_chat_and_persists(tmp_path) -> None:
    async def scenario() -> None:
        store = Store(str(tmp_path / "bot.sqlite3"))
        await store.open()
        assert await store.consume_ai_call(10, 1)
        assert not await store.consume_ai_call(10, 1)
        assert await store.consume_ai_call(20, 1)
        await store.close()

        reopened = Store(str(tmp_path / "bot.sqlite3"))
        await reopened.open()
        assert not await reopened.consume_ai_call(10, 1)
        await reopened.close()

    asyncio.run(scenario())
