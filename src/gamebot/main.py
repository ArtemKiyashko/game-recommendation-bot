import asyncio
import logging
import re
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram import Bot, Dispatcher, F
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

    async def start(self, message: Message) -> None:
        await self.store.ensure_chat(message.chat.id)
        await message.answer(
            "Привет! Буду подбирать кооперативные игры для компании. "
            "Напишите /recommend для рекомендации или /help для справки."
        )

    async def help(self, message: Message) -> None:
        await message.answer(
            "/recommend [пожелание] — предложить игру\n"
            "/preferences — показать текущие предпочтения\n"
            "Чтобы оценить игру, ответьте на сообщение с рекомендацией. "
            "Обычные сообщения обрабатываются только при MESSAGE_SCOPE=all."
        )

    async def preferences(self, message: Message) -> None:
        preferences = await self.store.preferences_with_signals(message.chat.id)
        await message.answer("Сейчас учитываю:\n" + "\n".join(f"• {item}" for item in preferences))

    async def recommend_command(self, message: Message, command: CommandObject) -> None:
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
        if not message.text or (message.from_user and message.from_user.is_bot):
            return
        if await self._is_bot_reply(message):
            await self.handle_feedback(message, message.reply_to_message.message_id)
            return
        if self._mentions_bot(message):
            prompt = re.sub(
                rf"@{re.escape(self.bot_username or '')}\b",
                "",
                message.text,
                flags=re.IGNORECASE,
            ).strip()
            await self.recommend(message, prompt or None)
            return
        if self.settings.message_scope == "all":
            await self.infer_group_feedback(message)
            return
        if self.settings.message_scope == "addressed":
            return

    async def recommend(self, message: Message, request: str | None) -> None:
        try:
            await self._recommend_to_chat(message.chat.id, request, message)
        except DailyLimitReached:
            await message.answer("Достигнут дневной лимит ИИ-запросов для этой группы.")
        except (AIServiceError, CatalogError) as exc:
            logger.warning("Recommendation failed: %s", type(exc).__name__)
            await message.answer("Не удалось подготовить рекомендацию. Попробуйте позже.")

    async def _recommend_to_chat(self, chat_id: int, request: str | None, reply_to: Message | None = None) -> None:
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
        choice_id, reason = await self.ai.choose_game(
            available,
            await self.store.preferences_with_signals(chat_id),
            request,
        )
        game = next(game for game in available if game.get("id") == choice_id)
        platforms = game_platforms(game)
        xbox = [name for name in platforms if "xbox" in name.casefold()]
        store_link = steam_url(game)
        details = [
            f"🎮 {game.get('name', 'Неизвестная игра')}",
            "",
            reason,
            "",
            "Кооператив на 3+ игроков указан в данных IGDB.",
        ]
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

    async def _check_limit(self, chat_id: int) -> None:
        if not await self.store.consume_ai_call(chat_id, self.settings.max_ai_calls_per_chat_per_day):
            raise DailyLimitReached

    async def handle_feedback(self, message: Message, replied_message_id: int) -> None:
        recommendation = await self.store.recommendation_for_message(message.chat.id, replied_message_id)
        if not recommendation:
            await message.answer("Не нашёл эту рекомендацию в истории. Ответьте на сообщение бота с игрой.")
            return
        await self._interpret_and_store(message, [recommendation])

    async def infer_group_feedback(self, message: Message) -> None:
        recent = await self.store.recent_games(message.chat.id, limit=5)
        if not recent:
            return
        await self._interpret_and_store(message, recent, send_acknowledgement=False)

    async def _interpret_and_store(
        self,
        message: Message,
        recommendations: list[dict],
        ask_on_ambiguity: bool = True,
        send_acknowledgement: bool = True,
    ) -> None:
        try:
            await self._check_limit(message.chat.id)
            result = await self.ai.interpret_feedback(
                message.text or "",
                [{"id": item["game_id"], "name": item["game_name"]} for item in recommendations],
            )
        except DailyLimitReached:
            if send_acknowledgement:
                await message.answer("Достигнут дневной лимит ИИ-запросов для этой группы.")
            return
        except AIServiceError as exc:
            logger.warning("Feedback analysis failed: %s", type(exc).__name__)
            if send_acknowledgement:
                await message.answer("Не удалось разобрать отзыв. Ответьте на рекомендацию ещё раз позже.")
            return

        if not result.get("is_relevant"):
            return
        game_id = result.get("game_id")
        sentiment = result.get("sentiment")
        signal = result.get("signal")
        matching = [item for item in recommendations if item["game_id"] == game_id]
        if (
            result.get("clear") is not True
            or len(matching) != 1
            or sentiment not in {"positive", "negative", "interest"}
            or not isinstance(signal, str)
            or not signal.strip()
        ):
            if ask_on_ambiguity:
                await message.answer("Не уверен, о какой игре или пожелании речь. Ответьте на конкретную рекомендацию.")
            return

        await self.store.save_signal(message.chat.id, sentiment, signal.strip())
        if send_acknowledgement:
            await message.answer(f"Запомнил отзыв об игре «{matching[0]['game_name']}».")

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
