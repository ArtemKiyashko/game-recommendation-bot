import asyncio
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import Message
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from gamebot.ai import AIService, AIServiceError
from gamebot.catalog import CatalogError, IGDBCatalog, game_platforms, igdb_url, steam_url
from gamebot.config import Settings
from gamebot.store import Store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)


class DailyLimitReached(RuntimeError):
    pass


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
        await message.answer("Ща, гляну, что интересного есть для вашей компании 🎮")
        await self.recommend(message, command.args)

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
        games = await self.catalog.candidates()
        recent_ids = {entry["game_id"] for entry in await self.store.recent_games(chat_id)}
        available = [game for game in games if game.get("id") not in recent_ids]
        if not available:
            available = games
        if not available:
            text = "Пока не нашёл в каталоге подходящих игр с подтверждённым кооперативом на 3+ игроков."
            if reply_to:
                await reply_to.answer(text)
            else:
                await self.bot.send_message(chat_id, text)
            return

        await self._check_limit(chat_id)
        choice_id, reason, description_ru = await self.ai.choose_game(
            available,
            await self.store.preferences_with_signals(chat_id),
            request,
        )
        if choice_id is None:
            if reply_to:
                await reply_to.answer(reason)
            else:
                await self.bot.send_message(chat_id, reason)
            return
        game = next(game for game in available if game.get("id") == choice_id)
        platforms = game_platforms(game)
        xbox = [name for name in platforms if "xbox" in name.casefold()]
        store_link = steam_url(game)
        details = [
            f"🎮 {game.get('name', 'Неизвестная игра')}",
            "",
            reason,
        ]
        if description_ru:
            details.extend(["", description_ru])
        rating = game.get("rating")
        count = game.get("rating_count")
        if isinstance(rating, (int, float)) and isinstance(count, int) and count > 0:
            details.extend(["", f"IGDB: {rating:.0f}/100, оценок: {count}."])
        critic_rating = game.get("aggregated_rating")
        critic_count = game.get("aggregated_rating_count")
        if isinstance(critic_rating, (int, float)) and isinstance(critic_count, int) and critic_count > 0:
            details.append(f"Оценки критиков по IGDB: {critic_rating:.0f}/100, оценок: {critic_count}.")
        steam_failed = False
        try:
            steam = await self.catalog.steam_reviews(game)
        except CatalogError as exc:
            logger.warning("Steam reviews unavailable: %s", type(exc).__name__)
            steam = None
            steam_failed = True
            details.extend(["", "Не удалось получить отзывы Steam."])
        if steam is not None:
            total = steam.get("total_reviews")
            positive = steam.get("total_positive")
            if isinstance(total, int) and isinstance(positive, int) and total > 0:
                details.extend(["", f"Steam: {positive}/{total} положительных отзывов (все типы покупок)."])
            else:
                details.extend(["", "Для игры нет доступной статистики отзывов Steam."])
            if steam["reviews"]:
                try:
                    await self._check_limit(chat_id)
                    summary = await self.ai.review_summary(game, steam)
                    details.append(f"Что пишут игроки (небольшая выборка): {summary}")
                except DailyLimitReached:
                    details.append("Не удалось составить краткий обзор отзывов: достигнут лимит ИИ-запросов.")
                except AIServiceError as exc:
                    logger.warning("Steam review summary failed: %s", type(exc).__name__)
                    details.append("Не удалось составить краткий обзор отзывов.")
        elif not store_link and not steam_failed:
            details.extend(["", "Отзывы Steam недоступны: ссылка на игру в Steam не указана в IGDB."])
        elif not steam_failed:
            details.extend(["", "Отзывы Steam недоступны для этой ссылки на магазин."])
        release_date = game.get("first_release_date")
        if isinstance(release_date, int) and not isinstance(release_date, bool):
            try:
                release_year = datetime.fromtimestamp(release_date, timezone.utc).year
                details.extend(["", f"Первый релиз по IGDB: {release_year}."])
            except (OverflowError, OSError, ValueError):
                logger.warning("IGDB provided an invalid release date")
        details.extend(["", "Кооператив на 3+ игроков указан в данных IGDB."])
        if platforms:
            details.extend(["", "Платформы по IGDB: " + ", ".join(platforms[:8])])
        else:
            details.extend(["", "Платформы в каталоге не указаны."])
        if xbox:
            details.append("Xbox указан среди платформ.")
        elif store_link:
            details.append("Steam Deck: совместимость не подтверждена источником, проверьте перед покупкой.")
        else:
            details.append("Наличие в Xbox и совместимость со Steam Deck по этому источнику не подтверждены.")
        if store_link:
            details.append(store_link)
        else:
            info_link = igdb_url(game)
            if info_link:
                details.append(info_link)
        details.extend(["", "Источник данных: IGDB."])

        if reply_to:
            sent = await reply_to.answer("\n".join(details), disable_web_page_preview=True)
        else:
            sent = await self.bot.send_message(chat_id, "\n".join(details), disable_web_page_preview=True)
        await self.store.save_recommendation(chat_id, choice_id, str(game.get("name", "Unknown")), sent.message_id)
        try:
            image_url = await self.catalog.screenshot_for_game(choice_id)
        except CatalogError as exc:
            logger.warning("Could not retrieve IGDB screenshot: %s", type(exc).__name__)
            return
        if image_url:
            try:
                await self.bot.send_photo(
                    chat_id=chat_id,
                    photo=image_url,
                    caption="Скриншот из IGDB",
                    reply_to_message_id=sent.message_id,
                )
            except TelegramAPIError as exc:
                logger.warning("Could not attach IGDB screenshot: %s", type(exc).__name__)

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
            await message.answer("Ща, гляну, что интересного есть для вашей компании 🎮")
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
            or sentiment not in {"positive", "negative", "interest"}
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
