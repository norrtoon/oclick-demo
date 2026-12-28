"""Entry point: python -m app.main"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

import httpx
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand

from app.bot import profile_handlers, search_handlers, vacancy_handlers
from app.bot.access import AccessMiddleware
from app.config import Settings
from app.db import Database
from app.deep_search import DeepSearch
from app.letter_queue import LetterQueue
from app.llm import GeminiProvider, LLMChain, OpenRouterProvider, Provider
from app.poller import FeedPoller
from app.rater import Rater
from app.web import server as web_server
from app.web.tunnel import keep_menu_button

log = logging.getLogger("oclick")

COMMANDS = [
    BotCommand(command="start", description="Начать / профиль"),
    BotCommand(command="poiski", description="Подписки на поиски hh"),
    BotCommand(command="otkliki", description="Мои отклики"),
    BotCommand(command="profile", description="Профиль и настройки"),
    BotCommand(command="help", description="Как пользоваться"),
    BotCommand(command="cancel", description="Отменить ввод"),
]


async def heartbeat(path: str) -> None:
    """Touch a file every 30 s; the Docker healthcheck looks at its age."""
    file = Path(path)
    file.parent.mkdir(parents=True, exist_ok=True)
    while True:
        file.write_text(str(int(time.time())))
        await asyncio.sleep(30)


def build_dispatcher(db: Database, llm: LLMChain, http: httpx.AsyncClient, allowed: set[int],
                     poller: FeedPoller | None = None) -> Dispatcher:
    dp = Dispatcher(storage=MemoryStorage(), db=db, llm=llm, http=http, poller=poller)
    access = AccessMiddleware(allowed)
    dp.message.outer_middleware(access)
    dp.callback_query.outer_middleware(access)
    # Menu buttons and commands first, then the questionnaire, then "any text is a vacancy".
    dp.include_router(profile_handlers.router)
    dp.include_router(search_handlers.router)
    dp.include_router(vacancy_handlers.router)
    return dp


async def main() -> None:
    settings = Settings()
    logging.basicConfig(
        level=settings.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    allowed = settings.allowed_ids
    if not allowed:
        log.warning("ALLOWED_USER_IDS is empty: the bot will only tell people their Telegram ID")

    db = Database(settings.db_path)
    await db.connect()
    http = httpx.AsyncClient()

    providers: list[Provider] = []
    if settings.gemini_api_key:
        providers.append(GeminiProvider(http, settings.gemini_api_key, settings.gemini_model))
    if settings.openrouter_api_key:
        providers.append(OpenRouterProvider(http, settings.openrouter_api_key, settings.openrouter_model))
    if not providers:
        log.warning("no language model key set: letters will fail until GEMINI_API_KEY or OPENROUTER_API_KEY is set")
    llm = LLMChain(providers)

    bot = Bot(settings.telegram_bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    poller = FeedPoller(bot, db, llm, http, allowed, settings.poll_interval_minutes, settings.feed_min_score,
                        settings.hh_poll_interval_minutes)
    rater = Rater(bot, db, llm, http, allowed)
    dp = build_dispatcher(db, llm, http, allowed, poller)
    tasks: list[asyncio.Task] = []
    web_runner = None
    try:
        if settings.web_port:
            web_app = web_server.build_app(db, llm, http, settings.telegram_bot_token, allowed,
                                           settings.feed_min_score, poller,
                                           DeepSearch(bot, db, llm, http, rater, settings.feed_min_score))
            web_runner = await web_server.start(web_app, settings.web_port)
            tasks.append(asyncio.create_task(
                keep_menu_button(bot, http, settings.webapp_url, settings.tunnel_metrics_url)
            ))
        me = await bot.get_me()
        log.info("started as @%s, providers: %s", me.username, ", ".join(p.name for p in providers) or "none")
        await bot.set_my_commands(COMMANDS)
        tasks.append(asyncio.create_task(heartbeat(settings.heartbeat_path)))
        tasks.append(asyncio.create_task(poller.run()))
        tasks.append(asyncio.create_task(LetterQueue(db, llm, http).run()))
        tasks.append(asyncio.create_task(rater.run()))
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        for task in tasks:
            task.cancel()
        if web_runner is not None:
            await web_runner.cleanup()
        await http.aclose()
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
