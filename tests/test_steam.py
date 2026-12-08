import asyncio
import json

import httpx

from gamebot.catalog import IGDBCatalog


def test_steam_reviews_are_retrieved_for_linked_app_only() -> None:
    async def scenario() -> None:
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            params = json.loads(request.url.params["input_json"])
            assert params["appid"] == 123
            assert params["languages"] == ["all"]
            assert params["purchase_type"] == 1
            kind = params["review_type"]
            return httpx.Response(200, json={"response": {
                "query_summary": {"total_reviews": 10, "total_positive": 7, "total_negative": 3},
                "reviews": [{"review": f"{kind} review", "author": {"steamid": "not-for-model"}}] if kind else [],
            }})

        catalog = IGDBCatalog("id", "secret")
        await catalog.client.aclose()
        catalog.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            result = await catalog.steam_reviews({"websites": [{"url": "https://store.steampowered.com/app/123/game"}]})
            assert result is not None
            assert result["total_reviews"] == 10
            assert result["total_positive"] == 7
            assert result["reviews"] == [
                {"positive": True, "text": "1 review"},
                {"positive": False, "text": "2 review"},
            ]
            assert len(calls) == 3
            assert all(request.url.host == "api.steampowered.com" for request in calls)
            assert all(request.url.path == "/IUserReviewsService/GetAppReviews/v1/" for request in calls)
            assert await catalog.steam_reviews({"websites": [{"url": "https://store.steampowered.com/bundle/123"}]}) is None
            assert len(calls) == 3
        finally:
            await catalog.close()

    asyncio.run(scenario())
