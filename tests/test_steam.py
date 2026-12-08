import asyncio

import httpx

from gamebot.catalog import IGDBCatalog


def test_steam_reviews_are_retrieved_for_linked_app_only() -> None:
    async def scenario() -> None:
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            kind = request.url.params["review_type"]
            return httpx.Response(200, json={
                "success": 1,
                "query_summary": {"total_reviews": 10, "total_positive": 7, "total_negative": 3},
                "reviews": [{"review": f"{kind} review", "author": {"steamid": "not-for-model"}}] if kind != "all" else [],
            })

        catalog = IGDBCatalog("id", "secret")
        await catalog.client.aclose()
        catalog.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            result = await catalog.steam_reviews({"websites": [{"url": "https://store.steampowered.com/app/123/game"}]})
            assert result is not None
            assert result["total_reviews"] == 10
            assert result["total_positive"] == 7
            assert result["reviews"] == [
                {"positive": True, "text": "positive review"},
                {"positive": False, "text": "negative review"},
            ]
            assert len(calls) == 3
            assert all(request.url.path == "/appreviews/123" for request in calls)
            assert await catalog.steam_reviews({"websites": [{"url": "https://store.steampowered.com/bundle/123"}]}) is None
            assert len(calls) == 3
        finally:
            await catalog.close()

    asyncio.run(scenario())
