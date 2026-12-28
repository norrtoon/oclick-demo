"""Match listings across feeds and measure what each source contributes, per person."""

from __future__ import annotations

from typing import Any

from app.db import Database
from app.feeds import FeedItem, card_key, max_salary

FINDER = "https://finder.work/vacancies/"
LABELS = {"hh": "hh.ru", "finder": "Finder", "tg": "Telegram"}


def source(url: str) -> str:
    if url.startswith(FINDER):
        return "finder"
    return "tg" if url.startswith("https://t.me/") else "hh"


def listing_key(row: Any) -> tuple[str, str, str, int | None]:
    title, employer = card_key(row["title"], row["company"])
    city = "" if row["remote"] else (row["region"] or "").strip().casefold()
    return title, employer or row["url"], city, max_salary(row["salary"])


def compatible(item: FeedItem, city: str, pay: int | None) -> bool:
    """Only compare pay and location when both ads specify them. Remote jobs often list different cities."""
    other = max_salary(item.salary)
    if other and pay and min(other, pay) < 0.8 * max(other, pay):
        return False
    return not city or item.remote or not item.region or item.region.strip().casefold() == city


async def unseen(db: Database, user_id: int, profile: dict[str, Any], items: list[FeedItem]) -> list[FeedItem]:
    """Keep one listing and attach its second platform link, even when feeds arrive at different times."""
    if not items:
        return []
    since = profile.get("feed_since") or ""
    async with db.conn.execute("""
        SELECT f.id, f.url, f.title, f.company, f.alternate, f.region, f.remote, f.salary
        FROM feed_items f WHERE f.user_id = ?
          AND coalesce(f.reason, '') NOT IN ('отсеяно фильтром', 'старый или короткий пост')
          AND (f.created_at >= ?
            OR EXISTS (SELECT 1 FROM feed_decisions x WHERE x.user_id = f.user_id AND x.item_id = f.id)
            OR EXISTS (SELECT 1 FROM feed_hidden h WHERE h.user_id = f.user_id AND h.item_id = f.id))
        UNION ALL SELECT NULL, url, title, company, NULL, NULL, 0, salary FROM vacancies
        WHERE user_id = ? AND url IS NOT NULL""", (user_id, since, user_id)) as cur:
        rows = await cur.fetchall()
    seen = {url for r in rows for url in (r["url"], r["alternate"]) if url}
    known: dict[tuple[str, str], list[Any]] = {}
    for row in rows:
        if row["company"]:
            known.setdefault(card_key(row["title"], row["company"]), []).append(row)
    fresh: dict[tuple[str, str], list[FeedItem]] = {}
    result, links = [], []
    for item in items:
        if item.url in seen:
            continue
        seen.add(item.url)
        key = card_key(item.title, item.company)
        if not key[1] and source(item.url) != "hh":
            key = key[0], item.url
        old = next((r for r in known.get(key, []) if compatible(item, *listing_key(r)[2:])), None)
        if old:
            if old["id"] and not old["alternate"] and source(item.url) != source(old["url"]):
                links.append((item.url, user_id, old["id"]))
            continue
        group = fresh.setdefault(key, [])
        first = next((x for x in group if compatible(item, "" if x.remote else (x.region or "").strip().casefold(),
                                                     max_salary(x.salary))), None)
        if first is None:
            group.append(item)
            result.append(item)
        elif item.company and source(first.url) != source(item.url):
            first.alternate = item.url
    if links:
        await db.conn.executemany("UPDATE feed_items SET alternate = ? WHERE user_id = ? AND id = ? "
                                  "AND alternate IS NULL", links)
        await db.conn.commit()
    return result


async def stats(db: Database, user_id: int, minimum: int) -> dict[str, Any]:
    """Last 30 days of the current feed. Attribute a card to the first source that supplied it."""
    since = (await db.get_profile(user_id)).data.get("feed_since") or ""
    async with db.conn.execute("""
        SELECT f.url, f.title, f.company, f.region, f.remote, f.salary, f.query, f.score,
               v.applied_at, v.id AS tracked
        FROM feed_items f LEFT JOIN vacancies v ON v.user_id = f.user_id AND v.url = f.url
        WHERE f.user_id = ? AND f.created_at >= max(?, datetime('now', '-30 days'))
          AND coalesce(f.reason, '') NOT IN ('отсеяно фильтром', 'старый или короткий пост')
        ORDER BY f.created_at, f.id""", (user_id, since)) as cur:
        rows = await cur.fetchall()

    def empty(label: str) -> dict[str, Any]:
        return {"label": label, "found": 0, "good": 0, "taken": 0, "applied": 0}

    sources = {k: empty(v) for k, v in LABELS.items()}
    queries: dict[str, dict[str, Any]] = {}
    seen = set()
    for row in rows:
        key = listing_key(row)
        if key in seen:
            continue
        seen.add(key)
        groups = [sources[source(row["url"])]]
        if row["query"]:
            query = row["query"].casefold()
            groups.append(queries.setdefault(query, empty(query)))
        for group in groups:
            group["found"] += 1
            group["good"] += int((row["score"] or 0) >= minimum)
            group["taken"] += int(row["tracked"] is not None)
            group["applied"] += int(row["applied_at"] is not None)
    ordered = sorted(queries.values(), key=lambda q: (q["applied"], q["taken"], q["good"]), reverse=True)
    return {"sources": list(sources.values()), "queries": ordered, "minimum": minimum}
