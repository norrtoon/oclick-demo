"""Subscriptions from the Mini App: list, ready-made sets, own hh search or channel, query suggestions.

Adding works like the bot's "🔎 Поиски", with two differences: the first check runs in the background (a set
of several searches takes minutes, longer than a request may last), and it sends no Telegram messages —
what it finds shows up in the app's feed. Later checks are the poller's usual ones, with messages.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.bot.search_handlers import MAX_SEARCHES
from app.channels import channel_feed_url, channel_name_from_feed, parse_channel_ref
from app.db import Database, Search
from app.feeds import (
    FeedError,
    is_hh_search_url,
    search_label,
    search_page_url,
    suggest_queries,
    to_rss_url,
)
from app.finder import clean_query
from app.letters import has_resume
from app.llm import LLMChain
from app.poller import FeedPoller
from app.presets import PRESETS, Preset, find_area, get_preset, preset_search_url
from app.profile import get_field, parse_text_answer
from app.vacancy import VacancyError, find_url

log = logging.getLogger(__name__)

WHERE_FIELDS = ("location", "work_format", "salary_min")


class SearchError(VacancyError):
    """A refusal worth showing to the user as is."""


@dataclass
class Checks:
    """First checks running in the background, per user, and what they found or failed on."""

    running: dict[int, set[int]] = field(default_factory=dict)
    found: dict[int, int] = field(default_factory=dict)
    failed: dict[int, list[str]] = field(default_factory=dict)
    tasks: set[asyncio.Task] = field(default_factory=set)


class Searches:
    def __init__(self, db: Database, llm: LLMChain, http: httpx.AsyncClient, poller: FeedPoller | None) -> None:
        self.db, self.llm, self.http, self.poller = db, llm, http, poller
        self.checks = Checks()
        self._areas: dict[str, tuple[str, str] | None] = {}

    # --- where to search (city, format, salary) ------------------------------------------

    async def _area(self, profile: dict[str, Any]) -> tuple[str, str] | None:
        if profile.get("work_format") == "Удалёнка":
            return None
        city = (profile.get("location") or "").strip()
        if city.lower() not in self._areas:
            self._areas[city.lower()] = await find_area(self.http, city)
        return self._areas[city.lower()]

    async def where(self, profile: dict[str, Any]) -> dict[str, Any]:
        area = await self._area(profile)
        return {
            "location": profile.get("location") or "",
            "work_format": profile.get("work_format") or "",
            "salary_min": profile.get("salary_min") or None,
            "area": area[1] if area else None,
            "formats": list(get_field("work_format").options),
        }

    async def set_where(self, user_id: int, values: dict[str, Any]) -> None:
        for key in WHERE_FIELDS:
            if key not in values:
                continue
            raw = values[key]
            if raw in (None, ""):
                await self.db.set_profile_field(user_id, key, "")
                continue
            try:
                value = parse_text_answer(get_field(key), str(raw))
            except ValueError as exc:
                raise SearchError(str(exc)) from exc
            await self.db.set_profile_field(user_id, key, value)

    # --- reading ---------------------------------------------------------------------------

    @staticmethod
    def _page(search: Search) -> str:
        if search.kind == "finder":
            return "https://finder.work/"
        if search.kind == "tg":
            return f"https://t.me/{channel_name_from_feed(search.rss_url)}"
        return search_page_url(search.rss_url)

    async def _preset_feeds(self, preset: Preset, profile: dict[str, Any]) -> list[str]:
        url, _ = preset_search_url(preset, profile, await self._area(profile))
        return [to_rss_url(url), *(channel_feed_url(c) for c in preset.channels)]

    async def overview(self, user_id: int) -> dict[str, Any]:
        profile = (await self.db.get_profile(user_id)).data
        searches = await self.db.list_searches(user_id)
        mine = {s.rss_url for s in searches}
        running = self.checks.running.get(user_id, set())
        presets = []
        for preset in PRESETS:
            feeds = await self._preset_feeds(preset, profile)
            presets.append({
                "key": preset.key, "title": preset.title, "channels": list(preset.channels),
                "remote_only": preset.remote_only, "added": all(f in mine for f in feeds),
            })
        result = {
            "searches": [
                {"id": s.id, "kind": s.kind, "label": s.label, "url": self._page(s), "broken": s.errors >= 3,
                 "checking": s.id in running}
                for s in searches
            ],
            "presets": presets,
            "where": await self.where(profile),
            "limit": MAX_SEARCHES,
            "can_suggest": has_resume(profile) or bool((profile.get("roles") or "").strip()),
            "checking": bool(running),
            "found": self.checks.found.get(user_id, 0),
            "failed": self.checks.failed.pop(user_id, []),
        }
        return result

    # --- adding ----------------------------------------------------------------------------

    async def _insert(self, user_id: int, feed_url: str, label: str, kind: str) -> int | None:
        """New search id; None when it is already there. Raises SearchError when the limit is reached."""
        if len(await self.db.list_searches(user_id)) >= MAX_SEARCHES:
            raise SearchError(f"Уже {MAX_SEARCHES} подписок — удали лишние, чтобы добавить новые.")
        return await self.db.add_search(user_id, feed_url, label, kind)

    async def add(self, user_id: int, text: str) -> int:
        """An hh search page link or a channel (@name, t.me/name). Returns how many were added (0 or 1)."""
        text = text.strip()
        url = find_url(text)
        if url and is_hh_search_url(url):
            new = await self._insert(user_id, to_rss_url(url), search_label(url), "hh")
        else:
            name = parse_channel_ref(text, url)
            if not name:
                raise SearchError(
                    "Это не похоже на поиск hh или Telegram-канал. Нужна ссылка на страницу результатов поиска "
                    "(hh.ru/search/vacancy?…) или канал: @имя или t.me/имя."
                )
            new = await self._insert(user_id, channel_feed_url(name), f"@{name}", "tg")
        if new is None:
            raise SearchError("Это уже есть в подписках 👌")
        self._start_checks(user_id, [new])
        return 1

    async def add_finder(self, user_id: int, title: str) -> int:
        title = clean_query(title)
        if not title:
            raise SearchError("Введи должность до 80 символов без ссылок и контактов.")
        new = await self._insert(user_id, "finder:" + title.casefold(), title, "finder")
        if new is None:
            raise SearchError("Этот поиск уже подключён.")
        self._start_checks(user_id, [new])
        return 1

    async def add_query(self, user_id: int, query: str) -> int:
        """A suggested query, with the person's city, format and salary like the ready-made sets."""
        query = query.strip()[:500]
        if not query:
            raise ValueError("query")
        profile = (await self.db.get_profile(user_id)).data
        url, _ = preset_search_url(Preset("q", "🔎 Запрос", query, ()), profile, await self._area(profile))
        new = await self._insert(user_id, to_rss_url(url), query[:80], "hh")
        if new is None:
            raise SearchError("Это уже есть в подписках 👌")
        self._start_checks(user_id, [new])
        return 1

    async def add_presets(self, user_id: int, keys: list[str]) -> int:
        presets = list(PRESETS) if keys == ["all"] else [p for p in (get_preset(k) for k in keys) if p]
        if not presets:
            raise ValueError("preset")
        profile = (await self.db.get_profile(user_id)).data
        area = await self._area(profile)
        new: list[int] = []
        full = False
        wanted = [(*preset_search_url(p, profile, area), "hh") for p in presets]
        wanted += [(channel_feed_url(c), f"@{c}", "tg") for c in dict.fromkeys(c for p in presets for c in p.channels)]
        for url, label, kind in wanted:
            feed_url = to_rss_url(url) if kind == "hh" else url
            try:
                search_id = await self._insert(user_id, feed_url, label, kind)
            except SearchError:
                full = True
                break
            if search_id is not None:
                new.append(search_id)
        if not new and full:
            raise SearchError(f"Уже {MAX_SEARCHES} подписок — удали лишние, чтобы добавить подборку.")
        self._start_checks(user_id, new)
        return len(new)

    async def delete(self, user_id: int, search_id: int) -> None:
        await self.db.delete_search(user_id, search_id)

    async def suggest(self, user_id: int) -> list[dict[str, str]]:
        profile = (await self.db.get_profile(user_id)).data
        if not has_resume(profile) and not (profile.get("roles") or "").strip():
            raise SearchError("Чтобы подсказать запросы, добавь резюме — по нему я пойму, что тебе искать.")
        return [{"query": q, "why": why} for q, why in await suggest_queries(self.llm, profile)]

    # --- first checks in the background ----------------------------------------------------

    def _start_checks(self, user_id: int, search_ids: list[int]) -> None:
        if not search_ids or self.poller is None:
            return
        if not self.checks.running.get(user_id):
            self.checks.found[user_id] = 0  # "found" is the total of the latest round of first checks
        self.checks.running.setdefault(user_id, set()).update(search_ids)
        task = asyncio.create_task(self._run_checks(user_id, search_ids))
        self.checks.tasks.add(task)
        task.add_done_callback(self.checks.tasks.discard)

    async def _run_checks(self, user_id: int, search_ids: list[int]) -> None:
        running = self.checks.running.setdefault(user_id, set())
        # hh searches first: they are the person's own city and salary, channels are broader.
        searches = sorted((s for s in await self.db.list_searches(user_id) if s.id in search_ids),
                          key=lambda s: s.kind != "hh")
        for search in searches:
            try:
                found = await self.poller.check_search(search, initial=True, notify=False)
                self.checks.found[user_id] = self.checks.found.get(user_id, 0) + found
            except FeedError as exc:
                log.info("first check of search %s failed: %s", search.id, exc)
                await self.db.delete_search(user_id, search.id)
                self.checks.failed.setdefault(user_id, []).append(search.label)
            except Exception:
                log.exception("first check of search %s crashed", search.id)
            finally:
                running.discard(search.id)
