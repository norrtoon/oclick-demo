"""The deck: suitable vacancies one card at a time, with take, skip and an unlimited way back."""

from __future__ import annotations

import json
from typing import Any

from app.db import Database
from app.rater import OPEN_ITEMS, QUICK_PASS, REASONS, open_args
from app.sources import listing_key, source
from app.web.service import NotFound, _feed_item, _feed_row

CARDS_AT_ONCE = 12

CARD = """SELECT f.*, s.label, s.kind, d.description AS full_text, d.salary AS full_salary
          FROM feed_items f LEFT JOIN searches s ON s.id = f.search_id
          LEFT JOIN feed_details d ON d.item_id = f.id"""


class CannotUndo(Exception):
    """A refusal worth showing as is."""


def _card(row: Any) -> dict[str, Any]:
    card = _feed_item(row)
    card["description"] = row["text"] or row["full_text"]
    card["salary"] = card["salary"] or row["full_salary"]
    return card


async def _rows(db: Database, query: str, args: tuple[Any, ...]) -> list[Any]:
    async with db.conn.execute(query, args) as cur:
        return list(await cur.fetchall())


async def deck(db: Database, user_id: int, min_score: int) -> dict[str, Any]:
    profile = (await db.get_profile(user_id)).data
    args = open_args(user_id, profile)
    # The same job is often posted several times under new addresses: one card per title and company.
    rows = await _rows(db, f"{CARD} WHERE {OPEN_ITEMS} AND f.score >= ? "
                           "ORDER BY f.score DESC, f.rating = 'full' DESC, f.id DESC", (*args, min_score))
    cards, seen = [], set()
    for row in rows:
        key = listing_key(row)
        if key in seen:
            continue
        seen.add(key)
        cards.append(row)
    counts = (await _rows(db, f"""SELECT
        COALESCE(SUM(f.score < ?), 0) AS weak,
        COALESCE(SUM(f.score IS NULL OR (f.rating = 'quick' AND f.score >= {QUICK_PASS} AND f.tries < 2)), 0) AS waiting
        FROM feed_items f WHERE {OPEN_ITEMS}""", (min_score, *args)))[0]
    last = await _rows(db, "SELECT id FROM feed_decisions WHERE user_id = ? LIMIT 1", (user_id,))
    return {"cards": [_card(r) for r in cards[:CARDS_AT_ONCE]], "left": len(cards), "weak": counts["weak"],
            "waiting": counts["waiting"], "can_undo": bool(last)}


async def card(db: Database, user_id: int, item_id: int) -> dict[str, Any]:
    rows = await _rows(db, f"{CARD} WHERE f.id = ? AND f.user_id = ?", (item_id, user_id))
    if not rows:
        raise NotFound
    return _card(rows[0])


async def _twins(db: Database, user_id: int, row: Any) -> list[int]:
    """The other postings of the same job, so a card does not come back under another address."""
    since = (await db.get_profile(user_id)).data.get("feed_since") or ""
    rows = await _rows(db, """SELECT id, url, title, company, region, remote, salary FROM feed_items
        WHERE user_id = ? AND id != ? AND company IS NOT NULL AND created_at >= ?""", (user_id, row["id"], since))
    key = listing_key(row)
    return [r["id"] for r in rows if listing_key(r) == key] if row["company"] else []


async def skip(db: Database, user_id: int, item_id: int) -> None:
    row = await _feed_row(db, user_id, item_id)
    await db.conn.execute("INSERT OR IGNORE INTO feed_decisions (user_id, item_id, action) VALUES (?, ?, 'skip')",
                          (user_id, item_id))
    for twin in await _twins(db, user_id, row):
        await db.conn.execute("INSERT OR IGNORE INTO feed_hidden (user_id, item_id) VALUES (?, ?)", (user_id, twin))
    await db.conn.commit()


async def give_reason(db: Database, user_id: int, item_id: int, reason: str) -> None:
    if reason not in REASONS:
        raise ValueError(reason)
    await db.conn.execute("UPDATE feed_decisions SET reason = ? WHERE user_id = ? AND item_id = ? AND action = 'skip'",
                          (reason, user_id, item_id))
    await db.conn.commit()


async def take(db: Database, user_id: int, item_id: int) -> int:
    """Track the vacancy at once; its text and the letter are the queue's job, so the next card needs no waiting."""
    row = await _feed_row(db, user_id, item_id)
    existing = await db.find_vacancy_by_url(user_id, row["url"])
    if existing:
        return existing.id
    full = await card(db, user_id, item_id)
    vacancy_id = await db.add_vacancy(
        user_id, url=row["url"], source="telegram" if row["text"] else source(row["url"]),
        title=row["title"],
        company=row["company"], salary=full["salary"], description=full["description"] or "",
    )
    if row["score"] is not None:
        await db.set_fit(user_id, vacancy_id, row["score"], row["reason"], [])
    if row["criteria"]:
        await db.set_criteria(user_id, vacancy_id, json.loads(row["criteria"]))
    await db.conn.execute("""INSERT INTO feed_decisions (user_id, item_id, action, vacancy_id) VALUES (?, ?, 'take', ?)
        ON CONFLICT (user_id, item_id)
        DO UPDATE SET action = 'take', reason = NULL, vacancy_id = excluded.vacancy_id""",
                          (user_id, item_id, vacancy_id))
    for twin in await _twins(db, user_id, row):
        await db.conn.execute("INSERT OR IGNORE INTO feed_hidden (user_id, item_id) VALUES (?, ?)", (user_id, twin))
    await db.conn.execute("INSERT OR IGNORE INTO letter_jobs (vacancy_id, user_id) VALUES (?, ?)",
                          (vacancy_id, user_id))
    await db.conn.commit()
    return vacancy_id


async def undo(db: Database, user_id: int) -> dict[str, Any]:
    """Take back the latest decision and return its card. A vacancy already answered or worked on is not deleted."""
    rows = await _rows(db, """SELECT x.*, v.status,
            (SELECT COUNT(*) FROM letter_chat c WHERE c.vacancy_id = v.id) AS talk
        FROM feed_decisions x LEFT JOIN vacancies v ON v.id = x.vacancy_id AND v.user_id = x.user_id
        WHERE x.user_id = ? ORDER BY x.id DESC LIMIT 1""", (user_id,))
    if not rows:
        raise CannotUndo("Возвращаться больше некуда.")
    last = rows[0]
    if last["status"] is not None and (last["status"] != "new" or last["talk"]):
        raise CannotUndo("С прошлой вакансией ты уже работаешь. Она в «Откликах», статус можно поменять там.")
    row = await _feed_row(db, user_id, last["item_id"])
    if last["status"] is not None:
        await db.conn.execute("DELETE FROM vacancies WHERE id = ? AND user_id = ?", (last["vacancy_id"], user_id))
    await db.conn.execute("DELETE FROM feed_decisions WHERE id = ?", (last["id"],))
    for item_id in (last["item_id"], *await _twins(db, user_id, row)):
        await db.conn.execute("DELETE FROM feed_hidden WHERE user_id = ? AND item_id = ?", (user_id, item_id))
    await db.conn.commit()
    return {**await card(db, user_id, last["item_id"]), "was": last["action"]}
