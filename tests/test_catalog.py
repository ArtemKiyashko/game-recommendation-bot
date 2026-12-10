import asyncio

import httpx

from gamebot.catalog import (
    IGDBCatalog,
    apply_hard_filters,
    game_screenshot_url,
    igdb_url,
    is_excluded_game,
    steam_url,
    supports_three_player_coop,
)


def test_requires_confirmed_coop_capacity_of_at_least_three() -> None:
    assert supports_three_player_coop(
        {"multiplayer_modes": [{"onlinecoop": True, "onlinecoopmax": 3}]}
    )
    assert not supports_three_player_coop(
        {"multiplayer_modes": [{"onlinecoop": True, "onlinecoopmax": 2}]}
    )
    assert supports_three_player_coop(
        {"multiplayer_modes": [{"onlinecoop": True, "onlinecoopmax": None}]}
    )
    assert not supports_three_player_coop(
        {"multiplayer_modes": [{"onlinecoop": False, "onlinecoopmax": None}]}
    )


def test_excludes_mmos_and_named_examples_of_unwanted_mainstream_games() -> None:
    assert is_excluded_game({"name": "Dota 2"})
    assert is_excluded_game({"name": "CS2"})
    assert is_excluded_game({"name": "Example", "game_modes": [{"name": "Massively Multiplayer Online (MMO)"}]})
    assert not is_excluded_game({"name": "Deep Rock Galactic", "game_modes": [{"name": "Co-operative"}]})


def test_steam_link_requires_the_exact_https_host() -> None:
    assert steam_url({"websites": [{"url": "https://store.steampowered.com/app/1"}]})
    assert steam_url({"websites": [{"url": "https://store.steampowered.com.example.org/app/1"}]}) is None
    assert steam_url({"websites": [{"url": "http://store.steampowered.com/app/1"}]}) is None


def test_igdb_link_is_used_only_for_igdb_hosts() -> None:
    assert igdb_url({"url": "https://www.igdb.com/games/example"})
    assert igdb_url({"url": "https://igdb.com.evil.example/game"}) is None


def test_hard_filters_drop_excluded_genres_and_require_platforms() -> None:
    games = [
        {"id": 1, "genres": [{"name": "Shooter"}], "platforms": [{"name": "Xbox Series X|S"}]},
        {"id": 2, "genres": [{"name": "Simulator"}], "platforms": [{"name": "Xbox Series X|S"}]},
        {"id": 3, "genres": [{"name": "Shooter"}], "platforms": [{"name": "PC (Microsoft Windows)"}]},
    ]
    assert [g["id"] for g in apply_hard_filters(games, ["simulator"], ["Xbox"])] == [1]
    assert [g["id"] for g in apply_hard_filters(games, [], ["Xbox", "PC"])] == [1, 2, 3]


def test_screenshot_url_accepts_igdb_images_and_rejects_other_hosts() -> None:
    assert game_screenshot_url({"screenshots": [{"url": "//images.igdb.com/igdb/image/upload/t_thumb/abc.jpg"}]}) == (
        "https://images.igdb.com/igdb/image/upload/t_screenshot_big/abc.jpg"
    )
    assert game_screenshot_url({"screenshots": [{"url": "https://example.com/image.jpg"}]}) is None


def test_candidates_by_titles_deduplicates_games_found_by_several_titles() -> None:
    async def scenario() -> None:
        catalog = IGDBCatalog("id", "secret")
        queries: list[str] = []

        async def fake_eligible(search_clause: str, limit: int) -> list[dict]:
            queries.append(search_clause)
            return [{"id": 320140, "name": "Subnautica 2"}] if "Subnautica" in search_clause else []

        catalog._eligible_games = fake_eligible
        try:
            games = await catalog.candidates_by_titles(["Subnautica 2", "subnautica 2", ""])
            assert [game["id"] for game in games] == [320140]
            assert len(queries) == 2
        finally:
            await catalog.close()

    asyncio.run(scenario())


def test_steam_deck_status_maps_verified_and_unknown_categories() -> None:
    async def scenario() -> None:
        categories = {"123": 3, "456": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            category = categories[request.url.params["nAppID"]]
            return httpx.Response(200, json={"success": 1, "results": {"resolved_category": category}})

        catalog = IGDBCatalog("id", "secret")
        await catalog.client.aclose()
        catalog.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            verified = {"websites": [{"url": "https://store.steampowered.com/app/123/game"}]}
            unknown = {"websites": [{"url": "https://store.steampowered.com/app/456/game"}]}
            assert await catalog.steam_deck_status(verified) == "проверено (Verified)"
            assert await catalog.steam_deck_status(unknown) is None
            assert await catalog.steam_deck_status({"websites": []}) is None
        finally:
            await catalog.close()

    asyncio.run(scenario())
