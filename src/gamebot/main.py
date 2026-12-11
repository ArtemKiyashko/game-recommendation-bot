import asyncio
import logging
import math
import random
import re
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import Message
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from gamebot.ai import AIService, AIServiceError
from gamebot.catalog import CatalogError, IGDBCatalog, apply_hard_filters, coop_capacity_confirmed, game_platforms, igdb_url, steam_url
from gamebot.config import Settings
from gamebot.store import Store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
# httpx logs full request URLs, including the Twitch client_secret query parameter.
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)
FALLBACK_STATUSES = (
    "Ща гляну, что по пацанским меркам зайдёт 🎮",
    "Так, листаю каталог, не уходите 🕹️",
    "Сейчас найду то, от чего вы не отвертитесь 🎲",
    "Минутку, перебираю игры под ваш тюн 🔍",
    "Окей, роюсь в IGDB, держитесь 🧭",
)
STATUS_HISTORY_SIZE = 5
CANDIDATE_POOL_SIZE = 100
CHOICE_SAMPLE_SIZE = 30
# Lower values make the best-scored games win more often; higher values give more surprises.
SCORE_TEMPERATURE = 15


def _pick_weighted(scores: dict[int, int], rng: random.Random) -> int | None:
    candidates = [(game_id, score) for game_id, score in scores.items() if score > 0]
    if not candidates:
        return None
    weights = [math.exp(score / SCORE_TEMPERATURE) for _, score in candidates]
    return rng.choices([game_id for game_id, _ in candidates], weights=weights, k=1)[0]


class DailyLimitReached(RuntimeError):
    pass


def _clip_text(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text.encode("utf-16-le")) // 2 <= limit:
        return text
    result = ""
    for char in text:
        if len((result + char).encode("utf-16-le")) // 2 > limit - 1:
            break
        result += char
    return result.rstrip() + "…"


def _recommendation_caption(title: str, paragraphs: list[str], facts: list[str]) -> str:
    header = f"🎮 {_clip_text(title, 100)}"
    footer = "\n".join(facts)
    fixed = f"{header}\n\n{footer}"
    remaining = max(0, 1024 - len(fixed.encode("utf-16-le")) // 2)
    visible = [text for text in paragraphs if text]
    parts = []
    for index, text in enumerate(visible):
        allowance = max(0, (remaining - 2 * (len(visible) - index)) // (len(visible) - index))
        part = _clip_text(text, allowance)
        if part:
            parts.append(part)
            remaining -= len(part.encode("utf-16-le")) // 2 + 2
    return "\n\n".join([header, *parts, footer])


class GameBot:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.bot = Bot(settings.telegram_bot_token)
        self.dispatcher = Dispatcher()
        self.store = Store(settings.database_path)
        self.catalog = IGDBCatalog(settings.igdb_client_id, settings.igdb_client_secret)
        self.ai = AIService(settings.openai_api_key, settings.openai_model)
        self.bot_id: int | None = None
        self.bot_username: str | None = None
        self._recent_statuses: dict[int, list[str]] = {}
        self._register_handlers()

    def _register_handlers(self) -> None:
        self.dispatcher.message.register(self.start, Command("start"))
        self.dispatcher.message.register(self.help, Command("help"))
        self.dispatcher.message.register(self.preferences, Command("preferences"))
        self.dispatcher.message.register(self.recommend_command, Command("recommend"))
        self.dispatcher.message.register(self.on_text, F.text)

    def _chat_is_allowed(self, chat_id: int) -> bool:
        return chat_id in self.settings.allowed_chat_ids

    async def start(self, message: Message) -> None:
        if not self._chat_is_allowed(message.chat.id):
            await message.answer(
                f"Этот чат пока не разрешён. Его chat ID: {message.chat.id}. "
                "Добавьте ID в ALLOWED_CHAT_IDS в .env и перезапустите бота."
            )
            return
        await self.store.ensure_chat(message.chat.id)
        await message.answer(
            "Привет! Буду подбирать кооперативные игры для компании. "
            "Напишите /recommend для рекомендации или /help для справки."
        )

    async def help(self, message: Message) -> None:
        if not self._chat_is_allowed(message.chat.id):
            return
        await message.answer(
            "/recommend [пожелание] — предложить игру\n"
            "/preferences — показать текущие предпочтения\n"
            "Напишите пожелание или отзыв обычными словами. В группе обратитесь ко мне через @упоминание "
            "или ответьте на рекомендацию; в личном чате упоминание не нужно."
        )

    async def preferences(self, message: Message) -> None:
        if not self._chat_is_allowed(message.chat.id):
            return
        preferences = await self.store.preferences_with_signals(message.chat.id)
        await message.answer("Сейчас учитываю:\n" + "\n".join(f"• {item}" for item in preferences))

    async def recommend_command(self, message: Message, command: CommandObject) -> None:
        if not self._chat_is_allowed(message.chat.id):
            return
        await self._send_search_status(message, command.args)
        await self.recommend(message, command.args)

    async def _send_search_status(self, message: Message, request: str | None) -> None:
        try:
            await self.bot.send_chat_action(message.chat.id, "typing")
        except TelegramAPIError as exc:
            logger.warning("Could not send typing indicator: %s", type(exc).__name__)
        try:
            if not await self.store.consume_ai_call(
                message.chat.id, self.settings.max_ai_calls_per_chat_per_day - 1
            ):
                raise DailyLimitReached
            status = await asyncio.wait_for(
                self.ai.search_status(request, list(self._recent_statuses.get(message.chat.id, []))), timeout=4
            )
        except DailyLimitReached:
            logger.info("AI status skipped to reserve a request for recommendation")
            status = self._fallback_status(message.chat.id)
        except (AIServiceError, TimeoutError) as exc:
            logger.warning("Could not generate search status: %s", type(exc).__name__)
            status = self._fallback_status(message.chat.id)
        history = self._recent_statuses.setdefault(message.chat.id, [])
        history.append(status)
        del history[:-STATUS_HISTORY_SIZE]
        await message.answer(status)

    def _fallback_status(self, chat_id: int) -> str:
        last = self._recent_statuses.get(chat_id, [])[-1:]
        choices = [status for status in FALLBACK_STATUSES if status not in last]
        return random.choice(choices)

    async def _is_bot_reply(self, message: Message) -> bool:
        reply = message.reply_to_message
        return bool(
            reply
            and reply.from_user
            and reply.from_user.is_bot
            and self.bot_id == reply.from_user.id
        )

    def _mentions_bot(self, message: Message) -> bool:
        if not self.bot_username or not message.text:
            return False
        return f"@{self.bot_username}".casefold() in message.text.casefold()

    async def on_text(self, message: Message) -> None:
        if (
            not self._chat_is_allowed(message.chat.id)
            or not message.text
            or (message.from_user and message.from_user.is_bot)
        ):
            return
        addressed = message.chat.type == "private" or await self._is_bot_reply(message) or self._mentions_bot(message)
        if addressed or self.settings.message_scope == "all":
            prompt = re.sub(
                rf"@{re.escape(self.bot_username or '')}\b",
                "",
                message.text,
                flags=re.IGNORECASE,
            ).strip() if self.bot_username else message.text
            reply_game = None
            if await self._is_bot_reply(message) and message.reply_to_message:
                replied = message.reply_to_message
                reply_game = await self.store.recommendation_for_message(message.chat.id, replied.message_id)
                if not reply_game and replied.reply_to_message:
                    reply_game = await self.store.recommendation_for_message(
                        message.chat.id, replied.reply_to_message.message_id
                    )
            await self._interpret_message(message, prompt, reply_game, addressed)

    async def recommend(self, message: Message, request: str | None) -> None:
        if not self._chat_is_allowed(message.chat.id):
            return
        try:
            await self._recommend_to_chat(message.chat.id, request, message)
        except DailyLimitReached:
            await message.answer("Достигнут дневной лимит ИИ-запросов для этой группы.")
        except (AIServiceError, CatalogError) as exc:
            logger.warning("Recommendation failed: %s", type(exc).__name__)
            await message.answer("Не удалось подготовить рекомендацию. Попробуйте позже.")

    async def _recommend_to_chat(self, chat_id: int, request: str | None, reply_to: Message | None = None) -> None:
        if not self._chat_is_allowed(chat_id):
            return
        await self.store.ensure_chat(chat_id)
        preferences = await self.store.preferences_with_signals(chat_id)
        web_results = None
        if self.settings.web_search_enabled:
            if await self.store.consume_ai_call(chat_id, self.settings.max_ai_calls_per_chat_per_day - 3):
                try:
                    web_results = await self.ai.discover_games(request, preferences)
                except AIServiceError as exc:
                    logger.warning("Game discovery web search failed: %s (%s)", exc, type(exc.__cause__).__name__)
            else:
                logger.info("Game discovery web search skipped to reserve calls for recommendation")
        await self._check_limit(chat_id)
        plan = await self.ai.plan_search(request, preferences, web_results)
        logger.info(
            "Search plan: search=%s exclude_genres=%s require_platforms=%s",
            plan["search"], plan["exclude_genres"], plan["require_platforms"],
        )
        web_titles = plan.get("web_titles", [])
        web_by_name = {entry["title"].casefold(): entry for entry in web_titles}
        web_games = await self.catalog.candidates_by_titles([entry["title"] for entry in web_by_name.values()]) if web_by_name else []
        web_games = [game for game in web_games if str(game.get("name", "")).strip().casefold() in web_by_name]
        web_evidence = {
            game["id"]: web_by_name[game["name"].strip().casefold()]
            for game in web_games
        }
        model_titles = list(dict.fromkeys(
            title for title in plan["titles"] if title.casefold() not in web_by_name
        ))[:max(0, 12 - len(web_by_name))]
        title_games = await self.catalog.candidates_by_titles(model_titles) if model_titles else []
        candidates = await self.catalog.candidates(plan["search"] or None)
        merged = {game["id"]: game for game in [*web_games, *title_games, *candidates]}
        candidates = list(merged.values())
        games = apply_hard_filters(candidates, plan["exclude_genres"], plan["require_platforms"])
        recent_ids = {entry["game_id"] for entry in await self.store.recent_games(chat_id)}
        available = [game for game in games if game.get("id") not in recent_ids]
        logger.info(
            "Recommendation candidates: web_titles=%d web_matched=%d titles=%d matched=%d search=%s igdb=%d after_filters=%d available=%d",
            len(web_titles), len(web_games), len(plan["titles"]), len(title_games), bool(plan["search"]), len(candidates), len(games), len(available),
        )
        if not available:
            available = games
        if not available:
            text = "Пока не нашёл в каталоге подходящих игр с подтверждённым кооперативом на 3+ игроков."
            if reply_to:
                await reply_to.answer(text)
            else:
                await self.bot.send_message(chat_id, text)
            return

        pool = available[:CANDIDATE_POOL_SIZE]
        priority_ids = {game["id"] for game in [*web_games, *title_games]}
        priority = [game for game in pool if game["id"] in priority_ids][:CHOICE_SAMPLE_SIZE]
        others = [game for game in pool if game["id"] not in priority_ids]
        sample = priority + random.SystemRandom().sample(others, min(CHOICE_SAMPLE_SIZE - len(priority), len(others)))
        await self._check_limit(chat_id)
        scores = await self.ai.score_games(sample, preferences, request, web_evidence)
        choice_id = _pick_weighted(scores, random.SystemRandom())
        if choice_id is None:
            text = "Пока не нашёл игру, которая реально подходит под запрос. Попробуйте уточнить пожелания."
            if reply_to:
                await reply_to.answer(text)
            else:
                await self.bot.send_message(chat_id, text)
            return
        game = next(game for game in available if game.get("id") == choice_id)
        await self._check_limit(chat_id)
        reason, description_ru = await self.ai.explain_game(game, preferences, request)
        platforms = game_platforms(game)
        xbox = [name for name in platforms if "xbox" in name.casefold()]
        store_link = steam_url(game)
        paragraphs = [reason, description_ru]
        facts = []
        if choice_id in web_evidence:
            facts.append(f"Источник подбора: {web_evidence[choice_id]['source']}")
        rating = game.get("rating")
        count = game.get("rating_count")
        if isinstance(rating, (int, float)) and isinstance(count, int) and count > 0:
            facts.append(f"IGDB: {rating:.0f}/100 ({count} оценок)")
        critic_rating = game.get("aggregated_rating")
        critic_count = game.get("aggregated_rating_count")
        if isinstance(critic_rating, (int, float)) and isinstance(critic_count, int) and critic_count > 0:
            facts.append(f"Критики по IGDB: {critic_rating:.0f}/100 ({critic_count} оценок)")
        try:
            steam = await self.catalog.steam_reviews(game)
        except CatalogError as exc:
            logger.warning("Steam reviews unavailable: %s (cause: %s)", exc, type(exc.__cause__).__name__)
            steam = None
        deck_status = None
        if store_link:
            try:
                deck_status = await self.catalog.steam_deck_status(game)
            except CatalogError as exc:
                logger.warning("Steam Deck status unavailable: %s (cause: %s)", exc, type(exc.__cause__).__name__)
        if deck_status:
            facts.append(f"Steam Deck: {deck_status}")
        elif store_link:
            facts.append("Steam Deck: в Steam статуса нет")
        if steam is not None:
            total = steam.get("total_reviews")
            positive = steam.get("total_positive")
            if isinstance(total, int) and isinstance(positive, int) and total > 0:
                facts.append(f"Steam: {positive}/{total} положительных отзывов (все типы покупок)")
        web_notes = None
        if self.settings.web_search_enabled:
            try:
                await self._check_limit(chat_id)
                web_notes = await self.ai.web_reviews(str(game.get("name") or ""))
            except DailyLimitReached:
                logger.warning("Web review search skipped because daily limit is reached")
            except AIServiceError as exc:
                logger.warning("Web review search failed: %s (%s)", exc, type(exc.__cause__).__name__)
        steam_reviews = steam["reviews"] if steam is not None else []
        if steam_reviews or web_notes:
            try:
                await self._check_limit(chat_id)
                paragraphs.append(await self.ai.review_summary(game, steam_reviews, web_notes))
            except DailyLimitReached:
                logger.warning("Review summary skipped because daily limit is reached")
            except AIServiceError as exc:
                logger.warning("Review summary failed: %s", type(exc).__name__)
        release_date = game.get("first_release_date")
        if isinstance(release_date, int) and not isinstance(release_date, bool):
            try:
                release_year = datetime.fromtimestamp(release_date, timezone.utc).year
                facts.append(f"Релиз по IGDB: {release_year}")
            except (OverflowError, OSError, ValueError):
                logger.warning("IGDB provided an invalid release date")
        if coop_capacity_confirmed(game):
            facts.append("Кооператив на 3+ игроков по IGDB")
        else:
            facts.append("Кооператив по IGDB есть, число игроков не указано")
        if platforms:
            facts.append("Платформы по IGDB: " + _clip_text(", ".join(platforms[:8]), 100))
        else:
            facts.append("Платформы в IGDB не указаны")
        if not xbox:
            facts.append("Xbox: наличие не подтверждено по IGDB")
        link = store_link or igdb_url(game)
        if link and len(link) <= 200:
            facts.append(link)
        caption = _recommendation_caption(str(game.get("name", "Неизвестная игра")), paragraphs, facts)

        try:
            image_url = await self.catalog.screenshot_for_game(choice_id)
        except CatalogError as exc:
            logger.warning("Could not retrieve IGDB screenshot: %s", type(exc).__name__)
            image_url = None

        sent = None
        if image_url:
            try:
                if reply_to:
                    sent = await reply_to.answer_photo(photo=image_url, caption=caption)
                else:
                    sent = await self.bot.send_photo(chat_id=chat_id, photo=image_url, caption=caption)
            except TelegramBadRequest as exc:
                logger.warning("Could not attach IGDB screenshot: %s", type(exc).__name__)
        if sent is None:
            if reply_to:
                sent = await reply_to.answer(caption, disable_web_page_preview=True)
            else:
                sent = await self.bot.send_message(chat_id, caption, disable_web_page_preview=True)
        await self.store.save_recommendation(chat_id, choice_id, str(game.get("name", "Unknown")), sent.message_id)

    async def _check_limit(self, chat_id: int) -> None:
        if not await self.store.consume_ai_call(chat_id, self.settings.max_ai_calls_per_chat_per_day):
            raise DailyLimitReached

    async def _interpret_message(
        self,
        message: Message,
        text: str,
        reply_game: dict | None,
        addressed: bool,
    ) -> None:
        recommendations = await self.store.recent_games(message.chat.id, limit=20)
        if reply_game and not any(item["game_id"] == reply_game["game_id"] for item in recommendations):
            recommendations.append(reply_game)
        try:
            await self._check_limit(message.chat.id)
            result = await self.ai.interpret_feedback(
                text,
                [{"id": item["game_id"], "name": item["game_name"]} for item in recommendations],
                reply_game["game_id"] if reply_game else None,
            )
        except DailyLimitReached:
            if addressed:
                await message.answer("Достигнут дневной лимит ИИ-запросов для этой группы.")
            return
        except AIServiceError as exc:
            logger.warning("Message analysis failed: %s", type(exc).__name__)
            if addressed:
                await message.answer("Не получилось разобрать сообщение. Попробуйте ещё раз позже.")
            return

        kind = result.get("kind")
        signal = result.get("signal")
        if kind == "preference" and isinstance(signal, str) and signal.strip():
            await self.store.save_preference(message.chat.id, signal.strip())
            await message.answer(f"Принял, буду учитывать: {signal.strip()[:250]}")
            return
        if kind == "recommend":
            await self._send_search_status(message, text)
            await self.recommend(message, text)
            return
        if kind == "chat" and addressed:
            try:
                await self._check_limit(message.chat.id)
                answer = await self.ai.chat_reply(
                    text,
                    [{"id": item["game_id"], "name": item["game_name"]} for item in recommendations],
                    await self.store.preferences_with_signals(message.chat.id),
                )
                await message.answer(answer)
            except DailyLimitReached:
                await message.answer("Достигнут дневной лимит ИИ-запросов для этой группы.")
            except AIServiceError as exc:
                logger.warning("Chat response failed: %s", type(exc).__name__)
                await message.answer("Не получилось ответить. Попробуйте ещё раз позже.")
            return
        if kind == "irrelevant" and not addressed:
            return
        game_id = result.get("game_id")
        sentiment = result.get("sentiment")
        matching = next((item for item in recommendations if item["game_id"] == game_id), None)
        if (
            kind != "feedback"
            or matching is None
            or sentiment not in {"positive", "negative", "interest", "neutral"}
            or not isinstance(signal, str)
            or not signal.strip()
        ):
            if addressed or kind == "unclear":
                await message.answer("Не совсем понял. Уточните, что изменить в подборках или какую игру вы оцениваете.")
            return

        await self.store.save_signal(message.chat.id, sentiment, f"{matching['game_name']}: {signal.strip()}")
        if addressed:
            await message.answer(f"Понял, учту ваш отзыв об игре «{matching['game_name']}».")

    async def scheduled_recommendations(self) -> None:
        for chat_id in await self.store.chat_ids():
            try:
                await self._recommend_to_chat(chat_id, None)
            except DailyLimitReached:
                logger.warning("Daily AI call limit reached for a scheduled recommendation")
            except (AIServiceError, CatalogError) as exc:
                logger.warning("Scheduled recommendation failed: %s", type(exc).__name__)
            except Exception:
                logger.exception("Unexpected scheduled recommendation failure")

    async def run(self) -> None:
        Path(self.settings.database_path).parent.mkdir(parents=True, exist_ok=True)
        scheduler: AsyncIOScheduler | None = None
        try:
            await self.store.open()
            identity = await self.bot.get_me()
            self.bot_id = identity.id
            self.bot_username = identity.username
            scheduler = AsyncIOScheduler(timezone=ZoneInfo(self.settings.timezone))
            scheduler.add_job(
                self.scheduled_recommendations,
                CronTrigger.from_crontab(self.settings.schedule_cron, timezone=ZoneInfo(self.settings.timezone)),
                id="weekly-recommendations",
                replace_existing=True,
            )
            scheduler.start()
            await self.dispatcher.start_polling(self.bot)
        finally:
            if scheduler and scheduler.running:
                scheduler.shutdown(wait=False)
            await self.store.close()
            await self.catalog.close()
            await self.ai.close()
            await self.bot.session.close()


async def run_bot() -> None:
    settings = Settings.from_env()
    try:
        ZoneInfo(settings.timezone)
        CronTrigger.from_crontab(settings.schedule_cron, timezone=ZoneInfo(settings.timezone))
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("TIMEZONE or SCHEDULE_CRON is invalid") from exc
    await GameBot(settings).run()


def main() -> None:
    try:
        asyncio.run(run_bot())
    except (ValueError, KeyboardInterrupt) as exc:
        if isinstance(exc, ValueError):
            logger.error("%s", exc)
            raise SystemExit(2) from exc


if __name__ == "__main__":
    main()
