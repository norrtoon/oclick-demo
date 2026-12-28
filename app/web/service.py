"""What the Mini App does with vacancies: read one in, write letters and talk about them, browse the feed.

The bot's handlers do the same steps around Telegram messages; this module keeps them free of Telegram.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from typing import Any

import httpx

from app.db import STATUSES, Database, VacancyRow
from app.letters import REWRITES, find_stop_words, generate_letter, has_resume, rewrite_letter
from app.llm import LLMChain, LLMError
from app.profile import ALL_DIRECTIONS, FIELDS, directions, get_field, parse_text_answer
from app.rater import OPEN_ITEMS, fair_fit, open_args, rank_unscored, read_details, score_again
from app.sources import listing_key, source
from app.vacancy import Vacancy, VacancyError, canonical_url, fetch_vacancy, find_url, vacancy_from_text
from app.web.chat import ChatTurn, chat_about_letter

MIN_VACANCY_TEXT = 150
FORWARDED_POST_TEXT = 300
MAX_LETTER = 10_000
LIST_LIMIT = 300
DEEP_SEARCH_ID = -1  # app.deep_search.SEARCH_ID
FEED_LIMIT = 150
CHAT_SHOWN = 60

SCHEMA = """
CREATE TABLE IF NOT EXISTS letter_chat (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    vacancy_id INTEGER NOT NULL REFERENCES vacancies(id) ON DELETE CASCADE,
    role       TEXT    NOT NULL,
    text       TEXT    NOT NULL,
    letter_id  INTEGER,
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_letter_chat ON letter_chat(vacancy_id, id);
"""

# letter_chat columns added after it shipped: facts the model noticed (JSON list) and what the user chose.
CHAT_MIGRATIONS = [("facts", "TEXT"), ("facts_state", "TEXT")]
MAX_EXTRA = 3000

QUICK_EDITS = {
    "short": "Сделай письмо короче",
    "formal": "Сделай тон официальнее",
    "lively": "Сделай письмо живее и теплее",
    "regen": "Напиши другой вариант письма",
}


class NotFound(Exception):
    pass


@dataclass
class Added:
    vacancy_id: int
    duplicate: bool


async def ensure_schema(db: Database) -> None:
    await db.conn.executescript(SCHEMA)
    async with db.conn.execute("PRAGMA table_info(letter_chat)") as cur:
        columns = {row["name"] for row in await cur.fetchall()}
    for column, definition in CHAT_MIGRATIONS:
        if column not in columns:
            await db.conn.execute(f"ALTER TABLE letter_chat ADD COLUMN {column} {definition}")
    await db.conn.commit()


# --- reading ---------------------------------------------------------------------------------

def vacancy_brief(v: VacancyRow) -> dict[str, Any]:
    return {
        "id": v.id, "title": v.title, "company": v.company, "salary": v.salary, "url": v.url,
        "source": v.source, "status": v.status, "fit_score": v.fit_score, "created_at": v.created_at,
    }


__all__ = ["rank_unscored"]  # used by the server as part of this module


async def summary(db: Database, user_id: int) -> dict[str, Any]:
    profile = await db.get_profile(user_id)
    counts = await db.status_counts(user_id)
    return {
        "name": profile.data.get("name"),
        "onboarded": profile.onboarded,
        "has_resume": has_resume(profile.data),
        "counts": {status: counts.get(status, 0) for status in STATUSES},
        "statuses": [{"id": s, "label": label} for s, label in STATUSES.items()],
        "quick_edits": QUICK_EDITS,
    }


async def vacancy_list(db: Database, user_id: int) -> list[dict[str, Any]]:
    async with db.conn.execute("SELECT DISTINCT l.vacancy_id FROM letters l JOIN vacancies v ON v.id = l.vacancy_id "
                               "WHERE v.user_id = ?", (user_id,)) as cur:
        written = {r["vacancy_id"] for r in await cur.fetchall()}
    async with db.conn.execute("SELECT vacancy_id, state FROM letter_jobs WHERE user_id = ?", (user_id,)) as cur:
        jobs = {r["vacancy_id"]: r["state"] for r in await cur.fetchall()}
    return [
        {**vacancy_brief(v), "letter_state": "ready" if v.id in written else
         {"queued": "writing", "failed": "failed"}.get(jobs.get(v.id, ""), "none")}
        for v in await db.list_vacancies(user_id, limit=LIST_LIMIT)
    ]


async def letter_job(db: Database, vacancy_id: int) -> dict[str, Any] | None:
    async with db.conn.execute("SELECT state, error FROM letter_jobs WHERE vacancy_id = ?", (vacancy_id,)) as cur:
        row = await cur.fetchone()
    return {"state": row["state"], "error": row["error"]} if row else None


async def set_text(db: Database, user_id: int, vacancy_id: int, text: str) -> None:
    """The person pasted the vacancy text the site would not give; the letter goes back to the queue."""
    if len(text.strip()) < MIN_VACANCY_TEXT:
        raise VacancyError("Это слишком коротко. Вставь текст вакансии целиком.")
    await _vacancy(db, user_id, vacancy_id)
    await db.conn.execute("UPDATE vacancies SET description = ? WHERE id = ? AND user_id = ?",
                          (vacancy_from_text(text).description, vacancy_id, user_id))
    await db.conn.execute("""INSERT INTO letter_jobs (vacancy_id, user_id) VALUES (?, ?) ON CONFLICT (vacancy_id)
        DO UPDATE SET state = 'queued', tries = 0, error = NULL, next_at = datetime('now')""", (vacancy_id, user_id))
    await db.conn.commit()


# --- the whole profile -----------------------------------------------------------------------

# A change in these makes earlier scores wrong.
SCORING_FIELDS = {"directions", "roles", "level", "work_format", "salary_min", "resume", "extra", "location"}


async def profile_view(db: Database, user_id: int) -> dict[str, Any]:
    data = (await db.get_profile(user_id)).data
    fields = []
    for f in FIELDS:
        value = data.get(f.key) or ""
        if f.kind == "multi":
            value = directions(data)
        fields.append({
            "key": f.key, "title": f.title, "hint": re.sub(r"<[^>]+>", "", f.question), "kind": f.kind,
            "options": [o for o in f.options if o != ALL_DIRECTIONS], "value": value, "skippable": f.skippable,
        })
    return {"fields": fields, "has_resume": has_resume(data)}


async def set_profile(db: Database, user_id: int, key: str, value: Any) -> None:
    field = next((f for f in FIELDS if f.key == key), None)
    if field is None:
        raise ValueError(key)
    if isinstance(value, list):
        value = ", ".join(str(v) for v in value)
    text = str(value if value is not None else "").strip()
    if not text and field.key == "name":
        raise VacancyError("Имя нужно для подписи письма.")
    try:
        parsed = parse_text_answer(field, text) if text else ""
    except ValueError as exc:
        raise VacancyError(str(exc)) from exc
    if (await db.get_profile(user_id)).data.get(key) == parsed:
        return
    await db.set_profile_field(user_id, key, parsed)
    if key == "name":
        await db.set_onboarded(user_id)
    if key in SCORING_FIELDS:
        await score_again(db, user_id)


async def _vacancy(db: Database, user_id: int, vacancy_id: int) -> VacancyRow:
    vacancy = await db.get_vacancy(user_id, vacancy_id)
    if vacancy is None:
        raise NotFound
    return vacancy


async def chat_history(db: Database, user_id: int, vacancy_id: int) -> list[dict[str, Any]]:
    async with db.conn.execute(
        f"""SELECT c.id, c.role, c.text, c.letter_id, c.created_at, c.facts, c.facts_state, l.text AS letter
            FROM letter_chat c LEFT JOIN letters l ON l.id = c.letter_id
            WHERE c.user_id = ? AND c.vacancy_id = ? ORDER BY c.id DESC LIMIT {CHAT_SHOWN}""",
        (user_id, vacancy_id),
    ) as cur:
        rows = await cur.fetchall()
    return [
        {"id": r["id"], "role": r["role"], "text": r["text"], "letter_id": r["letter_id"], "letter": r["letter"],
         "created_at": r["created_at"], "facts": json.loads(r["facts"]) if r["facts"] else [],
         "facts_state": r["facts_state"]}
        for r in reversed(rows)
    ]


async def _latest_letter_id(db: Database, vacancy_id: int) -> int | None:
    async with db.conn.execute(
        "SELECT id FROM letters WHERE vacancy_id = ? ORDER BY id DESC LIMIT 1", (vacancy_id,)
    ) as cur:
        row = await cur.fetchone()
    return row["id"] if row else None


async def vacancy_detail(db: Database, user_id: int, vacancy_id: int) -> dict[str, Any]:
    vacancy = await _vacancy(db, user_id, vacancy_id)
    profile = await db.get_profile(user_id)
    return {
        **vacancy_brief(vacancy),
        "fit_summary": vacancy.fit_summary,
        "gaps": vacancy.gaps,
        "criteria": vacancy.criteria or [],
        "description": vacancy.description,
        "stop_words": find_stop_words(vacancy.description, profile.data.get("stop_words")),
        "letter": await db.latest_letter(vacancy.id),
        "letter_id": await _latest_letter_id(db, vacancy.id),
        "job": await letter_job(db, vacancy.id),
        "chat": await chat_history(db, user_id, vacancy.id),
        "has_resume": has_resume(profile.data),
    }


async def set_status(db: Database, user_id: int, vacancy_id: int, status: str) -> None:
    if status not in STATUSES:
        raise ValueError(status)
    await _vacancy(db, user_id, vacancy_id)
    await db.set_status(user_id, vacancy_id, status)


# --- adding a vacancy ------------------------------------------------------------------------

async def read_vacancy(text: str, http: httpx.AsyncClient) -> Vacancy:
    """A link, a link with a pasted post, or the vacancy text itself."""
    raw_url = find_url(text)
    rest = text.replace(raw_url, "") if raw_url else text
    url = canonical_url(raw_url) if raw_url else None
    if len(rest.strip()) >= FORWARDED_POST_TEXT:
        return vacancy_from_text(rest, url)
    if url:
        return await fetch_vacancy(http, url)
    if len(text.strip()) >= MIN_VACANCY_TEXT:
        return vacancy_from_text(text)
    raise VacancyError("Пришли ссылку на вакансию или её полный текст.")


async def add_vacancy(db: Database, http: httpx.AsyncClient, user_id: int, text: str) -> Added:
    url = find_url(text)
    if url:
        existing = await db.find_vacancy_by_url(user_id, canonical_url(url))
        if existing:
            return Added(existing.id, duplicate=True)
    vacancy = await read_vacancy(text, http)
    vacancy_id = await db.add_vacancy(
        user_id, url=vacancy.url, source=vacancy.source, title=vacancy.title, company=vacancy.company,
        salary=vacancy.salary, description=vacancy.description,
    )
    return Added(vacancy_id, duplicate=False)


# --- letters ---------------------------------------------------------------------------------

async def _note(db: Database, user_id: int, vacancy_id: int, role: str, text: str, letter_id: int | None = None,
                facts: list[str] | None = None):
    await db.conn.execute(
        """INSERT INTO letter_chat (user_id, vacancy_id, role, text, letter_id, facts, facts_state)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (user_id, vacancy_id, role, text, letter_id,
         json.dumps(facts, ensure_ascii=False) if facts else None, "pending" if facts else None),
    )
    await db.conn.commit()


async def write_letter(db: Database, llm: LLMChain, user_id: int, vacancy_id: int, action: str) -> None:
    """action 'write' scores the vacancy and writes a fresh letter; the others rewrite the latest one."""
    if action != "write" and action not in REWRITES:
        raise ValueError(action)
    vacancy = await _vacancy(db, user_id, vacancy_id)
    profile = await db.get_profile(user_id)
    letter = await db.latest_letter(vacancy.id)

    if action == "write" or not letter:
        result, scored = await asyncio.gather(
            generate_letter(llm, profile.data, vacancy.title, vacancy.company, vacancy.salary, vacancy.description),
            fair_fit(db, llm, user_id, vacancy),
        )
        now = await _vacancy(db, user_id, vacancy_id)
        score, summary = (now.fit_score, now.fit_summary) if scored else (result.fit_score, result.fit_summary)
        await db.set_fit(user_id, vacancy.id, score, summary, result.gaps)
    else:
        result = await rewrite_letter(
            llm, profile.data, vacancy.title, vacancy.company, vacancy.salary, vacancy.description, letter, action
        )
    await db.add_letter(vacancy.id, result.letter, result.provider)
    await db.conn.execute("DELETE FROM letter_jobs WHERE vacancy_id = ?", (vacancy.id,))
    await db.conn.commit()


async def chat(db: Database, llm: LLMChain, user_id: int, vacancy_id: int, message: str) -> None:
    """One chat turn: the model answers and, if asked for a change, writes a new version of the letter."""
    message = message.strip()
    if not message:
        raise ValueError("empty")
    vacancy = await _vacancy(db, user_id, vacancy_id)
    profile = await db.get_profile(user_id)
    letter = await db.latest_letter(vacancy.id)
    history = [ChatTurn(m["role"], m["text"]) for m in await chat_history(db, user_id, vacancy.id)]

    answer = await chat_about_letter(
        llm, profile.data, vacancy.title, vacancy.company, vacancy.salary, vacancy.description,
        letter, history, message,
    )
    letter_id = await db.add_letter(vacancy.id, answer.letter, answer.provider) if answer.letter else None
    await _note(db, user_id, vacancy.id, "user", message)
    await _note(db, user_id, vacancy.id, "assistant", answer.reply or "Готово, обновил письмо.", letter_id,
                answer.facts)


async def decide_facts(db: Database, user_id: int, vacancy_id: int, message_id: int, save: bool) -> None:
    """The user's answer to "remember this about you?": saved facts go to the profile's "Что ещё учесть"."""
    await _vacancy(db, user_id, vacancy_id)
    async with db.conn.execute(
        "SELECT facts, facts_state FROM letter_chat WHERE id = ? AND user_id = ? AND vacancy_id = ?",
        (message_id, user_id, vacancy_id),
    ) as cur:
        row = await cur.fetchone()
    if row is None or not row["facts"]:
        raise NotFound
    if row["facts_state"] != "pending":
        return
    if save:
        profile = await db.get_profile(user_id)
        extra = (profile.data.get("extra") or "").strip()
        new = [f for f in json.loads(row["facts"]) if f.lower() not in extra.lower()]
        if new:
            extra = "\n".join(filter(None, [extra, *(f"— {f}" for f in new)]))
            await db.set_profile_field(user_id, "extra", extra[-MAX_EXTRA:])
    await db.conn.execute(
        "UPDATE letter_chat SET facts_state = ? WHERE id = ?", ("saved" if save else "dismissed", message_id)
    )
    await db.conn.commit()


async def rescore(db: Database, llm: LLMChain, user_id: int, vacancy_id: int) -> None:
    """Score the vacancy again against the current profile (new resume, remembered facts); the letter stays."""
    vacancy = await _vacancy(db, user_id, vacancy_id)
    if not await fair_fit(db, llm, user_id, vacancy, fresh=True):
        raise LLMError("rescore failed")


async def save_resume(db: Database, user_id: int, text: str) -> None:
    value = parse_text_answer(get_field("resume"), text)  # ValueError when too short to be a resume
    await db.set_profile_field(user_id, "resume", value)
    await score_again(db, user_id)


async def save_letter(db: Database, user_id: int, vacancy_id: int, text: str) -> None:
    """The candidate's own edit becomes the current letter."""
    text = text.strip()
    if not text or len(text) > MAX_LETTER:
        raise ValueError("letter")
    vacancy = await _vacancy(db, user_id, vacancy_id)
    if text == (await db.latest_letter(vacancy.id) or "").strip():
        return
    letter_id = await db.add_letter(vacancy.id, text, "manual")
    await _note(db, user_id, vacancy.id, "edit", "Письмо отредактировано вручную.", letter_id)


async def restore_letter(db: Database, user_id: int, vacancy_id: int, letter_id: int) -> None:
    vacancy = await _vacancy(db, user_id, vacancy_id)
    async with db.conn.execute(
        "SELECT text FROM letters WHERE id = ? AND vacancy_id = ?", (letter_id, vacancy.id)
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        raise NotFound
    new_id = await db.add_letter(vacancy.id, row["text"], "restored")
    await _note(db, user_id, vacancy.id, "edit", "Вернули прежнюю версию письма.", new_id)


# --- feed ------------------------------------------------------------------------------------

def _feed_item(r: Any) -> dict[str, Any]:
    salary = r["salary"]
    if salary and "не указ" in salary.lower():
        salary = None
    platform = source(r["url"])
    label = r["label"] or ("Глубокий поиск" if r["search_id"] == DEEP_SEARCH_ID else None)
    if platform == "finder":
        label = "Finder" + (f" · {label}" if label else "")
    return {
        "id": r["id"], "url": r["url"], "title": r["title"], "company": r["company"], "region": r["region"],
        "salary": salary, "score": r["score"], "reason": r["reason"], "created_at": r["created_at"],
        "text": r["text"], "kind": r["kind"] or platform,
        "source": label, "alternate": r["alternate"],
        "remote": bool(r["remote"]), "preliminary": r["rating"] != "full",
        "criteria": json.loads(r["criteria"]) if r["criteria"] else [],
    }


async def feed(db: Database, user_id: int, min_score: int) -> dict[str, Any]:
    """Found vacancies, best first: good matches, then unscored, then weak ones. No repeats, nothing taken or hidden."""
    async with db.conn.execute(
        f"""SELECT f.*, s.label, s.kind FROM feed_items f LEFT JOIN searches s ON s.id = f.search_id
            WHERE {OPEN_ITEMS}
            ORDER BY f.score IS NULL, f.score DESC, f.id DESC LIMIT {FEED_LIMIT}""",
        open_args(user_id, (await db.get_profile(user_id)).data),
    ) as cur:
        rows = await cur.fetchall()
    items, seen = [], set()
    for r in rows:
        key = listing_key(r)
        if key in seen and key[0]:
            continue  # the same job posted twice (hh often repeats it under new IDs)
        seen.add(key)
        items.append(_feed_item(r))
    return {"items": items, "min_score": min_score}


async def _feed_row(db: Database, user_id: int, item_id: int) -> Any:
    async with db.conn.execute(
        """SELECT f.*, s.label, s.kind FROM feed_items f LEFT JOIN searches s ON s.id = f.search_id
           WHERE f.id = ? AND f.user_id = ?""",
        (item_id, user_id),
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        raise NotFound
    return row


async def feed_detail(db: Database, http: httpx.AsyncClient, user_id: int, item_id: int,
                      min_score: int) -> dict[str, Any]:
    row = await _feed_row(db, user_id, item_id)
    item = _feed_item(row)
    taken = await db.find_vacancy_by_url(user_id, row["url"])
    item["vacancy_id"] = taken.id if taken else None
    item["min_score"] = min_score
    try:
        vacancy = await read_details(db, http, user_id, row)
    except VacancyError as exc:
        item["description"], item["error"] = None, str(exc) or "Сайт не отдал вакансию."
        return item
    item["description"] = vacancy.description
    item["salary"] = item["salary"] or vacancy.salary
    item["company"] = item["company"] or vacancy.company
    return item


async def hide_feed_item(db: Database, user_id: int, item_id: int) -> None:
    await _feed_row(db, user_id, item_id)
    await db.hide_feed_item(user_id, item_id)


async def take_feed_item(db: Database, http: httpx.AsyncClient, user_id: int, item_id: int) -> Added:
    """Turn a feed item into a tracked vacancy, or find the one made earlier."""
    row = await _feed_row(db, user_id, item_id)
    existing = await db.find_vacancy_by_url(user_id, row["url"])
    if existing:
        return Added(existing.id, duplicate=True)
    vacancy = await read_details(db, http, user_id, row)
    is_post = bool(row["text"])
    # A post's first line is a poor title; the ranking model named the job for it.
    title = row["title"] if is_post else (vacancy.title or row["title"])
    vacancy_id = await db.add_vacancy(
        user_id, url=row["url"], source=vacancy.source, title=title,
        company=vacancy.company or row["company"], salary=vacancy.salary or row["salary"],
        description=vacancy.description,
    )
    return Added(vacancy_id, duplicate=False)
