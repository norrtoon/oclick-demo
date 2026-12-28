"""Point the bot's menu button at the Mini App.

With a fixed WEBAPP_URL the button is set once. Otherwise the address comes from a cloudflared
"quick tunnel" (https://<random>.trycloudflare.com), which changes whenever cloudflared restarts:
its metrics server reports the current hostname at /quicktunnel, and the button follows it.
"""

from __future__ import annotations

import asyncio
import logging

import httpx
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import MenuButtonWebApp, WebAppInfo

from app.poller import app_link

log = logging.getLogger(__name__)

BUTTON_TEXT = "Приложение"
CHECK_EVERY = 30


async def set_menu_button(bot: Bot, url: str) -> None:
    await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text=BUTTON_TEXT, web_app=WebAppInfo(url=url)))
    app_link.url = url
    log.info("menu button -> %s", url)


async def quick_tunnel_url(http: httpx.AsyncClient, metrics_url: str) -> str | None:
    try:
        response = await http.get(metrics_url.rstrip("/") + "/quicktunnel", timeout=5)
        hostname = response.json().get("hostname") if response.status_code == 200 else None
    except (httpx.HTTPError, ValueError, AttributeError):
        return None
    return f"https://{hostname}/" if isinstance(hostname, str) and hostname else None


async def keep_menu_button(bot: Bot, http: httpx.AsyncClient, fixed_url: str, metrics_url: str) -> None:
    if fixed_url:
        try:
            await set_menu_button(bot, fixed_url)
        except TelegramAPIError as exc:
            log.warning("cannot set menu button: %s", exc)
        return
    if not metrics_url:
        return
    current: str | None = None
    while True:
        url = await quick_tunnel_url(http, metrics_url)
        if url and url != current:
            try:
                await set_menu_button(bot, url)
                current = url
            except TelegramAPIError as exc:
                log.warning("cannot set menu button: %s", exc)
        await asyncio.sleep(CHECK_EVERY)
