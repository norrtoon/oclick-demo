"""Background loop: check the subscriptions, give new vacancies a quick score and store them.

Reading the promising ones in full and writing to the chat is the rater's job (app/rater.py).
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from html import escape

import httpx
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardMarkup, WebAppInfo
from aiogram.utils.keyboard import InlineKeyboardBuilder

from app import finder, sources
from app.channels import channel_name_from_feed, fetch_channel, looks_like_post_worth_ranking
from app.db import Database, Search
from app.feeds import FeedError, FeedItem, fetch_feed, is_remote_search, prefilter, rank_items
from app.llm import LLMChain, LLMError

log = logging.getLogger(__name__)

FAILURES_BEFORE_WARNING = 3
PAUSE_BETWEEN_FEEDS = 3.0


class FeedCB(CallbackData, prefix="fd"):
    action: str
    fid: int


class AppLink:
    """The Mini App's current public address: a quick tunnel gives a new one after each restart."""

    url: str | None = None


app_link = AppLink()


def feed_keyboard(item_id: int, url: str, app_url: str | None = None) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if app_url:
        builder.button(text="📱 Открыть карточку", web_app=WebAppInfo(url=f"{app_url}?card={item_id}"))
    builder.button(text="✍️ Письмо", callback_data=FeedCB(action="letter", fid=item_id))
    builder.button(text="🔗 Открыть", url=url)
    builder.button(text="🙈 Не подходит", callback_data=FeedCB(action="skip", fid=item_id))
    builder.adjust(*([1] if app_url else []), 2, 1)
    return builder.as_markup()


class FeedPoller:
    def __init__(self, bot: Bot, db: Database, llm: LLMChain, http: httpx.AsyncClient, allowed: set[int],
                 interval_minutes: int, min_score: int, hh_interval_minutes: int = 10) -> None:
        self.bot, self.db, self.llm, self.http = bot, db, llm, http
        self.allowed = allowed
        # hh shows only the 20 newest vacancies per search, so on busy mornings it has to be asked more often.
        self.intervals = {"finder": 15 * 60.0, "tg": max(10, interval_minutes) * 60.0,
                          "hh": max(5, hh_interval_minutes) * 60.0}
        self._due = dict.fromkeys(self.intervals, 0.0)
        self.min_score = min_score
        self._lock = asyncio.Lock()

    async def run(self) -> None:
        await asyncio.sleep(30)
        while True:
            now = time.monotonic()
            kinds = {k for k, due in self._due.items() if due <= now}
            for kind in kinds:
                self._due[kind] = now + self.intervals[kind] + random.uniform(-30, 30)
            try:
                await self.check_all(kinds)
            except Exception:
                log.exception("feed check failed")
            await asyncio.sleep(max(5.0, min(self._due.values()) - time.monotonic()))

    async def check_all(self, kinds: set[str]) -> None:
        for search in await self.db.list_searches():
            if search.user_id not in self.allowed or search.kind not in kinds:
                continue
            await self.check_search(search)
            await asyncio.sleep(PAUSE_BETWEEN_FEEDS)

    async def check_search(self, search: Search, *, initial: bool = False, notify: bool = True) -> int:
        """Check one feed; returns how many new vacancies look suitable (notify=False: no chat messages)."""
        async with self._lock:
            return await self._check(search, initial, notify)

    async def _fetch(self, search: Search) -> list[FeedItem]:
        if search.kind == "finder":
            profile = (await self.db.get_profile(search.user_id)).data
            return await finder.search(self.http, search.label, profile)
        if search.kind == "tg":
            name = channel_name_from_feed(search.rss_url)
            title, items = await fetch_channel(self.http, name)
            label = f"{title} (@{name})" if title else f"@{name}"
            if label[:80] != search.label:
                await self.db.rename_search(search.id, label[:80])
                search.label = label[:80]
            return items
        items = await fetch_feed(self.http, search.rss_url)
        for item in items:
            item.remote = is_remote_search(search.rss_url)
        return items

    async def _check(self, search: Search, initial: bool, notify_user: bool = True) -> int:
        try:
            items = await self._fetch(search)
        except FeedError as exc:
            errors = await self.db.mark_search_checked(search.id, ok=False)
            log.warning("feed %s failed (%s in a row): %s", search.id, errors, exc)
            if errors == FAILURES_BEFORE_WARNING:
                await self._send(search.user_id, (
                    f"⚠️ Лента поиска «{escape(search.label)}» не отвечает уже {errors} раза подряд. "
                    "Проверю ещё, а пока вакансии можно присылать ссылками."
                ))
            if initial:
                raise
            return 0
        await self.db.mark_search_checked(search.id, ok=True)

        profile = await self.db.get_profile(search.user_id)
        known = await self.db.known_urls(search.user_id, [i.url for i in items])
        fresh = [i for i in items if i.url not in known]
        if not fresh or not profile.onboarded:
            return 0

        # Channel posts that are old or too short to be a vacancy are only marked as seen.
        candidates = [i for i in fresh if i.text is None or looks_like_post_worth_ranking(i)]
        kept = prefilter(candidates, profile.data)
        if search.kind != "tg":
            unique = await sources.unseen(self.db, search.user_id, profile.data, kept)
            fresh = [i for i in fresh if i not in kept or i in unique]
            kept = unique
        scores: dict[str, tuple[int | None, str | None]] = {}
        try:
            ranked = await rank_items(self.llm, profile.data, kept) if kept else []
            scores = {item.url: (score, reason) for item, score, reason in ranked}
        except LLMError as exc:
            log.warning("ranking failed, the rater will score these later: %s", str(exc)[:200])

        # The model extracts company and role from channel posts, so check those after ranking.
        if search.kind == "tg" and scores:
            unique = await sources.unseen(self.db, search.user_id, profile.data, kept)
            fresh = [i for i in fresh if i not in kept or i in unique]
        good = 0
        for item in fresh:
            score, reason = scores.get(item.url, (None, None))
            if item not in kept:
                reason = "отсеяно фильтром" if item in candidates else "старый или короткий пост"
            await self.db.add_feed_item(
                search.user_id, search.id, url=item.url, title=item.title, company=item.company,
                region=item.region, salary=item.salary, score=score, reason=reason, notified=not notify_user,
                text=item.text, remote=item.remote, alternate=item.alternate,
                query=item.query or (search.label if search.kind == "hh" else None),
            )
            good += score is not None and score >= self.min_score
        log.info("feed %s: %s new, %s kept, %s suitable", search.id, len(fresh), len(kept), good)
        return good

    async def _send(self, user_id: int, text: str) -> None:
        try:
            await self.bot.send_message(user_id, text)
        except TelegramAPIError as exc:
            log.warning("cannot send to %s: %s", user_id, exc)
