"""Background scoring: read the promising vacancies in full, give the careful score, tell about the best.

The poller only stores what the feeds bring, with a quick score by the title. This worker picks the promising
ones from the database, so nothing is lost when the model is down, a page does not open or the bot restarts.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from html import escape
from typing import Any

import httpx
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

from app.db import Database
from app.feeds import FeedItem, rank_items
from app.letters import has_resume
from app.llm import LLMChain, LLMError
from app.poller import app_link, feed_keyboard
from app.profile import directions
from app.scoring import score_vacancy
from app.sources import FINDER
from app.vacancy import Vacancy, VacancyError, fetch_vacancy, vacancy_from_text

log = logging.getLogger(__name__)

MOSCOW = timezone(timedelta(hours=3))
QUICK_PASS = 5  # a quick score worth opening the vacancy for
BEST = 8  # worth a message in the chat
PAGES_PER_DAY = 40  # hh pages opened per person per day
MAX_TRIES = 2
MAX_AGE_DAYS = 3  # don't spend the limits on what has waited longer
RANK_AT_ONCE = 30
PER_ROUND = 5
PAGE_PAUSE = 3.0
ROUND_PAUSE = 20.0
MODEL_REST = 300.0
SITE_REST = 6 * 3600.0
REFUSED = (403, 429)
# The poller's reasons for items never worth showing: dropped by its prefilter (salary, stop words),
# or channel posts too old or too short to be a vacancy.
SKIPPED_REASONS = ("отсеяно фильтром", "старый или короткий пост")

# In every query: only this person's items since their feed was restarted, not hidden, not taken, not dropped.
OPEN_ITEMS = """f.user_id = ? AND f.created_at >= ? AND COALESCE(f.reason, '') NOT IN (?, ?)
  AND NOT EXISTS (SELECT 1 FROM feed_hidden h WHERE h.user_id = f.user_id AND h.item_id = f.id)
  AND NOT EXISTS (SELECT 1 FROM feed_decisions x WHERE x.user_id = f.user_id AND x.item_id = f.id)
  AND NOT EXISTS (SELECT 1 FROM vacancies v WHERE v.user_id = f.user_id AND v.url = f.url)"""


def open_args(user_id: int, profile: dict[str, Any]) -> tuple[Any, ...]:
    return (user_id, profile.get("feed_since") or "", *SKIPPED_REASONS)


def to_item(row: Any) -> FeedItem:
    return FeedItem(url=row["url"], title=row["title"], company=row["company"], region=row["region"],
                    salary=row["salary"], text=row["text"], remote=bool(row["remote"]))


async def _all(db: Database, query: str, args: tuple[Any, ...]) -> list[Any]:
    async with db.conn.execute(query, args) as cur:
        return list(await cur.fetchall())


async def read_details(db: Database, http: httpx.AsyncClient, user_id: int, row: Any) -> Vacancy:
    """The full vacancy behind a feed item: the post itself, a cached copy, or its page fetched once."""
    if row["text"]:
        return vacancy_from_text(row["text"], row["url"])
    cached = await _all(db, "SELECT * FROM feed_details WHERE item_id = ?", (row["id"],))
    if cached:
        c = cached[0]
        return Vacancy(description=c["description"], url=row["url"], source=c["source"], title=c["title"],
                       company=c["company"], salary=c["salary"])
    vacancy = await fetch_vacancy(http, row["url"])
    await db.conn.execute(
        """INSERT OR REPLACE INTO feed_details (item_id, user_id, source, title, company, salary, description)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (row["id"], user_id, vacancy.source, vacancy.title, vacancy.company, vacancy.salary, vacancy.description),
    )
    await db.conn.commit()
    return vacancy


async def pages_left(db: Database, user_id: int) -> int:
    rows = await _all(db, "SELECT COUNT(*) AS n FROM feed_details WHERE user_id = ? "
                          "AND coalesce(source, '') != 'finder' AND fetched_at > datetime('now', '-1 day')", (user_id,))
    return max(0, PAGES_PER_DAY - rows[0]["n"])


async def rank_unscored(db: Database, llm: LLMChain, user_id: int) -> int:
    """Quick scores for items the model missed earlier (it was down or out of quota). Returns how many got one."""
    profile = (await db.get_profile(user_id)).data
    rows = await _all(db, f"SELECT f.* FROM feed_items f WHERE {OPEN_ITEMS} AND f.score IS NULL AND f.tries < ? "
                          f"ORDER BY f.id DESC LIMIT {RANK_AT_ONCE}", (*open_args(user_id, profile), MAX_TRIES))
    if not rows:
        return 0
    ranked = await rank_items(llm, profile, [to_item(r) for r in rows])
    scored = 0
    for row, (item, score, reason) in zip(rows, ranked, strict=True):
        if score is None:  # the model answered but skipped this one
            await db.conn.execute("UPDATE feed_items SET tries = tries + 1 WHERE id = ?", (row["id"],))
            continue
        scored += 1
        await db.conn.execute(
            "UPDATE feed_items SET score = ?, reason = ?, title = ?, company = ?, tries = 0 WHERE id = ?",
            (score, reason, item.title, item.company, row["id"]),
        )
    await db.conn.commit()
    return scored


REASONS = {"pay": "зарплата", "calls": "звонки", "schedule": "график", "other": "не моё"}


async def disliked(db: Database, user_id: int) -> str:
    """Why cards were turned down lately, for the scoring prompt."""
    rows = await _all(db, """SELECT x.reason, f.title FROM feed_decisions x JOIN feed_items f ON f.id = x.item_id
        WHERE x.user_id = ? AND x.reason IS NOT NULL AND x.created_at > datetime('now', '-30 days')
        ORDER BY x.id DESC LIMIT 20""", (user_id,))
    if not rows:
        return ""
    parts = []
    for key, word in REASONS.items():
        titles = [r["title"][:60] for r in rows if r["reason"] == key]
        if titles:
            parts.append(f"{word} — {'; '.join(titles[:4])}")
    return "Недавно отказался от вакансий, причина и примеры: " + " | ".join(parts)


async def score_again(db: Database, user_id: int) -> None:
    """The profile changed: recent undecided items get new scores. Pages read earlier are not opened again."""
    profile = (await db.get_profile(user_id)).data
    await db.conn.execute(f"""UPDATE feed_items SET score = NULL, rating = 'quick', criteria = NULL, reason = NULL,
        tries = 0 WHERE id IN (SELECT f.id FROM feed_items f WHERE {OPEN_ITEMS}
        AND f.created_at > datetime('now', '-{MAX_AGE_DAYS} days'))""", open_args(user_id, profile))
    await db.conn.commit()


def feed_text(row: Any, label: str | None) -> str:
    lines = [f"⭐ <b>{row['score']}/10 · {escape(row['title'])}</b>"]
    where = " · ".join(escape(x) for x in (row["company"], "удалённо" if row["remote"] else row["region"]) if x)
    if where:
        lines.append(f"🏢 {where}")
    if row["salary"] and "не указ" not in row["salary"].lower():
        lines.append(f"💰 {escape(row['salary'])}")
    if row["reason"]:
        lines.append(f"\n{escape(row['reason'])}")
    for c in json.loads(row["criteria"]) if row["criteria"] else []:
        if c["note"] and c["score"] is not None:
            lines.append(f"{'＋' if c['score'] >= 6 else '－'} {c['title']}: {escape(c['note'])}")
    if row["rating"] != "full":
        lines.append("<i>Оценка предварительная: страница вакансии не открылась.</i>")
    if label:
        lines.append(f"\n<i>{escape(label)}</i>")
    return "\n".join(lines)


def is_quiet_hours(now: datetime | None = None) -> bool:
    hour = (now or datetime.now(MOSCOW)).astimezone(MOSCOW).hour
    return hour >= 23 or hour < 8


class Rater:
    def __init__(self, bot: Bot, db: Database, llm: LLMChain, http: httpx.AsyncClient, allowed: set[int]) -> None:
        self.bot, self.db, self.llm, self.http, self.allowed = bot, db, llm, http, allowed
        self._page_lock = asyncio.Lock()
        self._site_until = 0.0
        self._model_until = 0.0

    @property
    def site_open(self) -> bool:
        return time.monotonic() >= self._site_until

    async def run(self) -> None:
        while True:
            await asyncio.sleep(ROUND_PAUSE)
            for user_id in self.allowed:
                try:
                    await self.work(user_id)
                except Exception:
                    log.exception("scoring failed")

    async def work(self, user_id: int) -> None:
        profile = await self.db.get_profile(user_id)
        if not profile.onboarded:
            return
        if time.monotonic() >= self._model_until:
            try:
                await rank_unscored(self.db, self.llm, user_id)
                # Without a resume or a wish there is nothing to compare a full text with.
                if has_resume(profile.data) or directions(profile.data) or (profile.data.get("roles") or "").strip():
                    await self._score_round(user_id, profile.data)
            except LLMError as exc:
                self._model_until = time.monotonic() + MODEL_REST
                log.warning("scoring waits %.0f min: %s", MODEL_REST / 60, str(exc)[:200])
        await self._tell(user_id, profile.data)

    async def _score_round(self, user_id: int, profile: dict[str, Any]) -> None:
        pages = await pages_left(self.db, user_id) if time.monotonic() >= self._site_until else 0
        rows = await _all(self.db, f"""
            SELECT f.*, d.item_id IS NOT NULL OR f.text IS NOT NULL AS at_hand
            FROM feed_items f LEFT JOIN feed_details d ON d.item_id = f.id
            WHERE {OPEN_ITEMS} AND f.rating = 'quick' AND f.score >= {QUICK_PASS} AND f.tries < {MAX_TRIES}
              AND f.created_at > datetime('now', '-{MAX_AGE_DAYS} days')
              AND (at_hand OR f.url LIKE '{FINDER}%' OR ? > 0)
            ORDER BY f.score DESC, f.id DESC LIMIT {PER_ROUND}""", (*open_args(user_id, profile), pages))
        for row in rows:
            if not row["at_hand"] and not row["url"].startswith(FINDER):
                if pages <= 0 or time.monotonic() < self._site_until:
                    continue
                pages -= 1
                await asyncio.sleep(PAGE_PAUSE)
            await self.score_one(user_id, profile, row)

    async def _read_page(self, user_id: int, row: Any) -> Vacancy | None:
        async with self._page_lock:
            cached = row["text"] or await _all(
                self.db, "SELECT 1 FROM feed_details WHERE item_id = ?", (row["id"],)
            )
            if not cached and (not self.site_open or not await pages_left(self.db, user_id)):
                return None
            return await read_details(self.db, self.http, user_id, row)

    async def score_one(self, user_id: int, profile: dict[str, Any], row: Any) -> None:
        try:
            # The regular worker and manual searches share the same rolling daily allowance.
            if row["url"].startswith(FINDER):
                vacancy = await read_details(self.db, self.http, user_id, row)
            else:
                vacancy = await self._read_page(user_id, row)
                if vacancy is None:
                    return
        except VacancyError as exc:
            if exc.status == 410:
                await self.db.hide_feed_item(user_id, row["id"])
                return

            log.info("vacancy %s not read: %s", row["url"], exc)
            if exc.status in REFUSED:
                await self._site_refused(user_id, exc.status)
                return
            await self.db.conn.execute("UPDATE feed_items SET tries = tries + 1 WHERE id = ?", (row["id"],))
            await self.db.conn.commit()
            return
        item = to_item(row)
        if not item.salary or "не указ" in item.salary.lower():
            item.salary = vacancy.salary
        result = await score_vacancy(self.llm, profile, item, vacancy.description, await disliked(self.db, user_id))
        await self.db.conn.execute(
            """UPDATE feed_items SET rating = 'full', score = ?, reason = ?, criteria = ?, salary = ?, company = ?
               WHERE id = ?""",
            (result["score"], result["summary"], json.dumps(result["criteria"], ensure_ascii=False),
             item.salary, item.company or vacancy.company, row["id"]),
        )
        await self.db.conn.commit()
        log.info("scored %s: %s -> %s%s", row["url"], row["score"], result["score"],
                 f" ({result['cap']})" if result["cap"] else "")

    async def _site_refused(self, user_id: int, status: int) -> None:
        """hh does not want more pages now: stop opening them for hours; quick scores keep working."""
        self._site_until = time.monotonic() + SITE_REST
        log.warning("site refused a vacancy page (HTTP %s), pages paused", status)
        await self._send(user_id, "⚠️ hh временно не отдаёт страницы вакансий. На несколько часов перестаю их "
                                  "открывать: новые вакансии приходят, но оценка пока предварительная.")

    async def _tell(self, user_id: int, profile: dict[str, Any]) -> None:
        rows = await _all(self.db, f"""
            SELECT f.*, s.label FROM feed_items f LEFT JOIN searches s ON s.id = f.search_id
            WHERE {OPEN_ITEMS} AND f.notified = 0 AND f.score >= {BEST}
              AND f.created_at > datetime('now', '-{MAX_AGE_DAYS} days')
              AND (f.rating = 'full' OR f.tries >= {MAX_TRIES}) ORDER BY f.score DESC, f.id LIMIT 10""",
            open_args(user_id, profile))
        for row in rows:
            await self._send(user_id, feed_text(row, row["label"]), feed_keyboard(row["id"], row["url"], app_link.url))
            await self.db.conn.execute("UPDATE feed_items SET notified = 1 WHERE id = ?", (row["id"],))
            await self.db.conn.commit()

    async def _send(self, user_id: int, text: str, markup: Any = None) -> None:
        try:
            await self.bot.send_message(user_id, text, reply_markup=markup, disable_notification=is_quiet_hours())
        except TelegramAPIError as exc:
            log.warning("cannot send to %s: %s", user_id, exc)


# --- one vacancy the person took or brought themselves ---------------------------------------

async def fair_fit(db: Database, llm: LLMChain, user_id: int, vacancy: Any, *, fresh: bool = False) -> bool:
    """Give a tracked vacancy the same careful score the feed uses. False when it could not be scored now."""
    row = None
    if vacancy.url:
        rows = await _all(db, "SELECT * FROM feed_items WHERE user_id = ? AND url = ?", (user_id, vacancy.url))
        row = rows[0] if rows else None
    if row and row["rating"] == "full" and not fresh:
        result = {"score": row["score"], "summary": row["reason"], "criteria": json.loads(row["criteria"])}
    else:
        profile = (await db.get_profile(user_id)).data
        item = FeedItem(url=vacancy.url or "", title=vacancy.title or "Вакансия", company=vacancy.company,
                        salary=vacancy.salary, remote=bool(row and row["remote"]))
        try:
            result = await score_vacancy(llm, profile, item, vacancy.description)
        except LLMError as exc:
            log.warning("vacancy %s not scored: %s", vacancy.id, str(exc)[:200])
            return False
    await db.set_fit(user_id, vacancy.id, result["score"], result["summary"], result.get("gaps", vacancy.gaps))
    await db.set_criteria(user_id, vacancy.id, result["criteria"])
    return True
