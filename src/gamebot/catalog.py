from datetime import datetime, timedelta, timezone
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


def game_platforms(game: dict) -> list[str]:
    return [str(platform["name"]) for platform in game.get("platforms") or [] if platform.get("name")]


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
            return url
    return None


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

    async def candidates(self) -> list[dict]:
        token = await self._token()
        query = """
fields id,name,summary,url,platforms.name,game_modes.name,genres.name,
       first_release_date,rating,rating_count,aggregated_rating,aggregated_rating_count,
       multiplayer_modes.onlinecoop,multiplayer_modes.onlinecoopmax,
       multiplayer_modes.offlinecoop,multiplayer_modes.offlinecoopmax,
       websites.url;
where multiplayer_modes != null;
limit 500;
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
        eligible = [
            game
            for game in games
            if isinstance(game, dict)
            and supports_three_player_coop(game)
            and not is_excluded_game(game)
        ]
        random.SystemRandom().shuffle(eligible)
        return eligible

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

    async def steam_reviews(self, game: dict) -> dict | None:
        link = steam_url(game)
        match = re.match(r"^/app/([0-9]+)(?:/|$)", urlparse(link).path) if link else None
        if not match:
            return None
        app_id = match.group(1)
        reviews: list[dict] = []
        try:
            for review_type in ("positive", "negative"):
                response = await self.client.get(
                    f"https://store.steampowered.com/appreviews/{app_id}",
                    params={
                        "json": 1,
                        "language": "all",
                        "purchase_type": "all",
                        "review_type": review_type,
                        "filter": "all",
                        "num_per_page": 2,
                    },
                )
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict) or payload.get("success") != 1:
                    raise CatalogError("Steam returned an invalid reviews response")
                samples = payload.get("reviews")
                if not isinstance(samples, list):
                    raise CatalogError("Steam returned invalid review samples")
                for review in samples:
                    if isinstance(review, dict) and isinstance(review.get("review"), str):
                        reviews.append({
                            "positive": review_type == "positive",
                            "text": review["review"][:500],
                        })
        except (httpx.HTTPError, ValueError) as exc:
            raise CatalogError("Could not retrieve Steam reviews") from exc
        try:
            response = await self.client.get(
                f"https://store.steampowered.com/appreviews/{app_id}",
                params={"json": 1, "language": "all", "purchase_type": "all", "review_type": "all", "num_per_page": 0},
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise CatalogError("Could not retrieve Steam review totals") from exc
        if not isinstance(payload, dict) or payload.get("success") != 1 or not isinstance(payload.get("query_summary"), dict):
            raise CatalogError("Steam returned invalid review totals")
        summary = payload["query_summary"]
        return {
            "total_reviews": summary.get("total_reviews"),
            "total_positive": summary.get("total_positive"),
            "total_negative": summary.get("total_negative"),
            "reviews": reviews,
            "url": link,
        }
