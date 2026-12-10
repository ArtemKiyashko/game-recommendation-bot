from datetime import datetime, timedelta, timezone
import json
import random
from urllib.parse import urlparse
import re

import httpx


class CatalogError(RuntimeError):
    pass


def supports_three_player_coop(game: dict) -> bool:
    for mode in game.get("multiplayer_modes") or []:
        for coop_type in ("onlinecoop", "offlinecoop"):
            maximum = mode.get(f"{coop_type}max")
            if mode.get(coop_type) is True and (maximum is None or (isinstance(maximum, int) and maximum >= 3)):
                return True
    return False


def coop_capacity_confirmed(game: dict) -> bool:
    for mode in game.get("multiplayer_modes") or []:
        for coop_type in ("onlinecoop", "offlinecoop"):
            maximum = mode.get(f"{coop_type}max")
            if mode.get(coop_type) is True and isinstance(maximum, int) and maximum >= 3:
                return True
    return False


def is_excluded_game(game: dict) -> bool:
    name = str(game.get("name", "")).casefold()
    if any(term in name for term in ("counter-strike", "counter strike", "cs2", "dota", "league of legends")):
        return True
    return any(
        "massively multiplayer" in str(mode.get("name", "")).casefold()
        for mode in game.get("game_modes") or []
    )


def apply_hard_filters(games: list[dict], excluded_genres: list[str], required_platforms: list[str]) -> list[dict]:
    excluded = [genre.casefold() for genre in excluded_genres if genre]
    required = [platform.casefold() for platform in required_platforms if platform]
    result = []
    for game in games:
        genres = [str(genre.get("name", "")).casefold() for genre in game.get("genres") or [] if isinstance(genre, dict)]
        if any(any(term in genre for genre in genres) for term in excluded):
            continue
        platforms = [name.casefold() for name in game_platforms(game)]
        if required and not any(any(term in name for name in platforms) for term in required):
            continue
        result.append(game)
    return result


def game_platforms(game: dict) -> list[str]:
    return [str(platform["name"]) for platform in game.get("platforms") or [] if platform.get("name")]


STEAM_DECK_CATEGORIES = {1: "не поддерживается", 2: "работает с ограничениями", 3: "проверено (Verified)"}


def steam_url(game: dict) -> str | None:
    for website in game.get("websites") or []:
        url = str(website.get("url", ""))
        parsed = urlparse(url)
        if parsed.scheme == "https" and parsed.hostname == "store.steampowered.com":
            return url
    return None


def igdb_url(game: dict) -> str | None:
    url = str(game.get("url", ""))
    parsed = urlparse(url)
    if parsed.scheme == "https" and parsed.hostname and (
        parsed.hostname == "igdb.com" or parsed.hostname.endswith(".igdb.com")
    ):
        return url
    return None


def game_screenshot_url(game: dict) -> str | None:
    for screenshot in game.get("screenshots") or []:
        if not isinstance(screenshot, dict):
            continue
        url = screenshot.get("url")
        if not isinstance(url, str):
            continue
        if url.startswith("//"):
            url = f"https:{url}"
        parsed = urlparse(url)
        if parsed.scheme == "https" and parsed.hostname == "images.igdb.com":
            return url.replace("/t_thumb/", "/t_screenshot_big/")
    return None


def _clean_search(text: str) -> str:
    return text.replace('"', "").strip()


class IGDBCatalog:
    def __init__(self, client_id: str, client_secret: str) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.client = httpx.AsyncClient(timeout=20)
        self._access_token: str | None = None
        self._token_expires_at = datetime.min.replace(tzinfo=timezone.utc)

    async def close(self) -> None:
        await self.client.aclose()

    async def _token(self) -> str:
        if self._access_token and datetime.now(timezone.utc) < self._token_expires_at:
            return self._access_token
        try:
            response = await self.client.post(
                "https://id.twitch.tv/oauth2/token",
                params={
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "grant_type": "client_credentials",
                },
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise CatalogError("Could not authenticate with IGDB") from exc

        if not isinstance(payload, dict):
            raise CatalogError("IGDB returned an invalid access token response")
        token = payload.get("access_token")
        expires_in = payload.get("expires_in")
        if not isinstance(token, str) or not isinstance(expires_in, int):
            raise CatalogError("IGDB returned an invalid access token response")
        self._access_token = token
        self._token_expires_at = datetime.now(timezone.utc) + timedelta(seconds=max(0, expires_in - 60))
        return token

    async def candidates(self, search_text: str | None = None) -> list[dict]:
        search_clause = ""
        limit = 500
        if search_text:
            search_clause = f'search "{_clean_search(search_text)[:100]}";\n'
            limit = 100
        eligible = await self._eligible_games(search_clause, limit)
        if not search_text:
            random.SystemRandom().shuffle(eligible)
        return eligible

    async def candidates_by_titles(self, titles: list[str]) -> list[dict]:
        found: dict[int, dict] = {}
        for title in titles:
            cleaned = _clean_search(title)[:100]
            if not cleaned:
                continue
            for game in await self._eligible_games(f'search "{cleaned}";\n', 3):
                found.setdefault(game["id"], game)
        return list(found.values())

    async def _eligible_games(self, search_clause: str, limit: int) -> list[dict]:
        token = await self._token()
        query = f"""
{search_clause}fields id,name,summary,url,platforms.name,game_modes.name,genres.name,
       first_release_date,rating,rating_count,aggregated_rating,aggregated_rating_count,
       multiplayer_modes.onlinecoop,multiplayer_modes.onlinecoopmax,
       multiplayer_modes.offlinecoop,multiplayer_modes.offlinecoopmax,
       websites.url;
where multiplayer_modes != null;
limit {limit};
"""
        try:
            response = await self.client.post(
                "https://api.igdb.com/v4/games",
                content=query,
                headers={
                    "Client-ID": self.client_id,
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                },
            )
            response.raise_for_status()
            games = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise CatalogError("Could not retrieve games from IGDB") from exc

        if not isinstance(games, list):
            raise CatalogError("IGDB returned an invalid games response")
        return [
            game
            for game in games
            if isinstance(game, dict)
            and isinstance(game.get("id"), int)
            and supports_three_player_coop(game)
            and not is_excluded_game(game)
        ]

    async def screenshot_for_game(self, game_id: int) -> str | None:
        token = await self._token()
        query = f"fields screenshots.url; where id = {game_id}; limit 1;"
        try:
            response = await self.client.post(
                "https://api.igdb.com/v4/games",
                content=query,
                headers={
                    "Client-ID": self.client_id,
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                },
            )
            response.raise_for_status()
            games = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise CatalogError("Could not retrieve screenshot from IGDB") from exc

        if not isinstance(games, list):
            raise CatalogError("IGDB returned an invalid screenshot response")
        return game_screenshot_url(games[0]) if games and isinstance(games[0], dict) else None

    async def steam_deck_status(self, game: dict) -> str | None:
        link = steam_url(game)
        match = re.match(r"^/app/([0-9]+)(?:/|$)", urlparse(link).path) if link else None
        if not match:
            return None
        try:
            response = await self.client.get(
                "https://store.steampowered.com/saleaction/ajaxgetdeckappcompatibilityreport",
                params={"nAppID": match.group(1)},
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise CatalogError("Could not retrieve Steam Deck compatibility") from exc
        results = payload.get("results") if isinstance(payload, dict) else None
        category = results.get("resolved_category") if isinstance(results, dict) else None
        return STEAM_DECK_CATEGORIES.get(category)

    async def steam_reviews(self, game: dict) -> dict | None:
        link = steam_url(game)
        match = re.match(r"^/app/([0-9]+)(?:/|$)", urlparse(link).path) if link else None
        if not match:
            return None
        app_id = match.group(1)
        reviews: list[dict] = []
        summary = None
        try:
            for review_type in (0, 1, 2):
                response = await self.client.get(
                    "https://api.steampowered.com/IUserReviewsService/GetAppReviews/v1/",
                    params={"input_json": json.dumps({
                        "appid": int(app_id),
                        "languages": ["all"],
                        "purchase_type": 1,
                        "review_type": review_type,
                        "num_per_page": 1 if review_type == 0 else 2,
                    })},
                )
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict) or not isinstance(payload.get("response"), dict):
                    raise CatalogError("Steam returned an invalid reviews response")
                data = payload["response"]
                if review_type == 0:
                    summary = data.get("query_summary")
                    continue
                samples = data.get("reviews", [])
                if not isinstance(samples, list):
                    raise CatalogError("Steam returned invalid review samples")
                for review in samples:
                    if isinstance(review, dict) and isinstance(review.get("review"), str):
                        reviews.append({
                            "positive": review_type == 1,
                            "text": review["review"][:500],
                        })
        except (httpx.HTTPError, ValueError) as exc:
            raise CatalogError("Could not retrieve Steam reviews") from exc
        if not isinstance(summary, dict):
            raise CatalogError("Steam returned invalid review totals")
        return {
            "total_reviews": summary.get("total_reviews"),
            "total_positive": summary.get("total_positive"),
            "total_negative": summary.get("total_negative"),
            "reviews": reviews,
            "url": link,
        }
