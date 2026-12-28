"""SQLite storage: profiles, vacancies (with their application status) and letters."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS profiles (
    user_id    INTEGER PRIMARY KEY,
    data       TEXT    NOT NULL DEFAULT '{}',
    onboarded  INTEGER NOT NULL DEFAULT 0,
    created_at TEXT    NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS vacancies (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    url         TEXT,
    source      TEXT,
    title       TEXT,
    company     TEXT,
    salary      TEXT,
    description TEXT    NOT NULL,
    status      TEXT    NOT NULL DEFAULT 'new',
    fit_score   INTEGER,
    fit_summary TEXT,
    gaps        TEXT,
    created_at  TEXT    NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_vacancies_user ON vacancies(user_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_vacancies_url ON vacancies(user_id, url);
CREATE TABLE IF NOT EXISTS letters (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    vacancy_id INTEGER NOT NULL REFERENCES vacancies(id) ON DELETE CASCADE,
    text       TEXT    NOT NULL,
    provider   TEXT,
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_letters_vacancy ON letters(vacancy_id, id DESC);
CREATE TABLE IF NOT EXISTS searches (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL,
    rss_url      TEXT    NOT NULL,
    label        TEXT    NOT NULL,
    kind         TEXT    NOT NULL DEFAULT 'hh',
    errors       INTEGER NOT NULL DEFAULT 0,
    last_checked TEXT,
    created_at   TEXT    NOT NULL DEFAULT (datetime('now')),
    UNIQUE (user_id, rss_url)
);
CREATE TABLE IF NOT EXISTS feed_items (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    search_id  INTEGER,
    url        TEXT    NOT NULL,
    title      TEXT    NOT NULL,
    company    TEXT,
    region     TEXT,
    salary     TEXT,
    score      INTEGER,
    reason     TEXT,
    text       TEXT,
    rating     TEXT    NOT NULL DEFAULT 'quick',
    criteria   TEXT,
    tries      INTEGER NOT NULL DEFAULT 0,
    remote     INTEGER NOT NULL DEFAULT 0,
    notified   INTEGER NOT NULL DEFAULT 0,
    created_at TEXT    NOT NULL DEFAULT (datetime('now')),
    UNIQUE (user_id, url)
);
CREATE TABLE IF NOT EXISTS feed_decisions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    item_id    INTEGER NOT NULL,
    action     TEXT    NOT NULL,
    reason     TEXT,
    vacancy_id INTEGER,
    created_at TEXT    NOT NULL DEFAULT (datetime('now')),
    UNIQUE (user_id, item_id)
);
CREATE TABLE IF NOT EXISTS deep_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    state       TEXT    NOT NULL DEFAULT 'running',
    looked      INTEGER NOT NULL DEFAULT 0,
    good        INTEGER NOT NULL DEFAULT 0,
    error       TEXT,
    started_at  TEXT    NOT NULL DEFAULT (datetime('now')),
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS letter_jobs (
    vacancy_id INTEGER PRIMARY KEY REFERENCES vacancies(id) ON DELETE CASCADE,
    user_id    INTEGER NOT NULL,
    state      TEXT    NOT NULL DEFAULT 'queued',
    tries      INTEGER NOT NULL DEFAULT 0,
    error      TEXT,
    next_at    TEXT    NOT NULL DEFAULT (datetime('now')),
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS feed_hidden (
    user_id    INTEGER NOT NULL,
    item_id    INTEGER NOT NULL,
    created_at TEXT    NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (user_id, item_id)
);
CREATE TABLE IF NOT EXISTS feed_details (
    item_id     INTEGER PRIMARY KEY,
    user_id     INTEGER NOT NULL,
    source      TEXT,
    title       TEXT,
    company     TEXT,
    salary      TEXT,
    description TEXT    NOT NULL,
    fetched_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);
"""

# Columns added after the first release: (table, column, definition). Applied once on start.
MIGRATIONS = [
    ("searches", "kind", "TEXT NOT NULL DEFAULT 'hh'"),
    ("feed_items", "text", "TEXT"),
    ("feed_items", "query", "TEXT"),
    ("feed_items", "alternate", "TEXT"),
    ("deep_runs", "warning", "TEXT"),
    # 'quick': judged by the title in a batch; 'full': by the whole text, with marks per criterion.
    ("feed_items", "rating", "TEXT NOT NULL DEFAULT 'quick'"),
    ("feed_items", "criteria", "TEXT"),
    ("feed_items", "tries", "INTEGER NOT NULL DEFAULT 0"),
    ("feed_items", "remote", "INTEGER NOT NULL DEFAULT 0"),
    ("vacancies", "criteria", "TEXT"),
    ("vacancies", "applied_at", "TEXT"),
]

STATUSES: dict[str, str] = {
    "new": "🆕 Новая",
    "applied": "📨 Отклик отправлен",
    "interview": "💬 Пригласили",
    "offer": "🎉 Оффер",
    "rejected": "❌ Отказ",
    "skipped": "🙈 Не подходит",
}


@dataclass
class Profile:
    user_id: int
    data: dict[str, Any]
    onboarded: bool


@dataclass
class Search:
    id: int
    user_id: int
    rss_url: str
    label: str
    errors: int
    kind: str = "hh"


@dataclass
class FeedItemRow:
    id: int
    user_id: int
    url: str
    title: str
    company: str | None
    region: str | None
    salary: str | None
    score: int | None
    reason: str | None
    text: str | None = None


@dataclass
class VacancyRow:
    id: int
    user_id: int
    url: str | None
    source: str | None
    title: str | None
    company: str | None
    salary: str | None
    description: str
    status: str
    fit_score: int | None
    fit_summary: str | None
    gaps: list[str]
    created_at: str
    criteria: list[dict[str, Any]] | None = None


def _vacancy(row: aiosqlite.Row) -> VacancyRow:
    gaps = json.loads(row["gaps"]) if row["gaps"] else []
    return VacancyRow(
        id=row["id"], user_id=row["user_id"], url=row["url"], source=row["source"],
        title=row["title"], company=row["company"], salary=row["salary"],
        description=row["description"], status=row["status"], fit_score=row["fit_score"],
        fit_summary=row["fit_summary"], gaps=gaps, created_at=row["created_at"],
        criteria=json.loads(row["criteria"]) if row["criteria"] else None,
    )


class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        self._conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA foreign_keys = ON")
        await self._conn.execute("PRAGMA journal_mode = WAL")
        await self._conn.executescript(SCHEMA)
        await self._migrate()
        await self._conn.commit()

    async def _migrate(self) -> None:
        for table, column, definition in MIGRATIONS:
            async with self.conn.execute(f"PRAGMA table_info({table})") as cur:
                columns = {row["name"] for row in await cur.fetchall()}
            if column not in columns:
                await self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        await self.conn.execute("CREATE INDEX IF NOT EXISTS idx_feed_user ON feed_items(user_id, id DESC)")
        async with self.conn.execute("PRAGMA user_version") as cur:
            version = (await cur.fetchone())[0]
        # A run cut short by a restart does not count as today's one.
        await self.conn.execute("UPDATE deep_runs SET state = 'failed', finished_at = datetime('now'), "
                                "error = 'Поиск прервался из-за перезапуска бота. Запусти ещё раз.' "
                                "WHERE state = 'running'")
        if version < 1:
            # Fair scoring starts here: what was found and scored before stays stored but leaves the feed.
            await self.conn.execute(
                "UPDATE profiles SET data = json_set(data, '$.feed_since', datetime('now')) "
                "WHERE EXISTS (SELECT 1 FROM feed_items f WHERE f.user_id = profiles.user_id)"
            )
            await self.conn.execute("PRAGMA user_version = 1")

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("database is not connected")
        return self._conn

    # --- profiles -------------------------------------------------------------------------

    async def get_profile(self, user_id: int) -> Profile:
        async with self.conn.execute(
            "SELECT data, onboarded FROM profiles WHERE user_id = ?", (user_id,)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return Profile(user_id=user_id, data={}, onboarded=False)
        return Profile(user_id=user_id, data=json.loads(row["data"]), onboarded=bool(row["onboarded"]))

    async def set_profile_field(self, user_id: int, key: str, value: Any) -> Profile:
        profile = await self.get_profile(user_id)
        profile.data[key] = value
        await self.conn.execute(
            """INSERT INTO profiles (user_id, data) VALUES (?, ?)
               ON CONFLICT(user_id) DO UPDATE SET data = excluded.data, updated_at = datetime('now')""",
            (user_id, json.dumps(profile.data, ensure_ascii=False)),
        )
        await self.conn.commit()
        return profile

    async def set_onboarded(self, user_id: int) -> None:
        await self.conn.execute(
            "UPDATE profiles SET onboarded = 1, updated_at = datetime('now') WHERE user_id = ?", (user_id,)
        )
        await self.conn.commit()

    # --- vacancies ------------------------------------------------------------------------

    async def add_vacancy(
        self, user_id: int, *, url: str | None, source: str | None, title: str | None,
        company: str | None, salary: str | None, description: str,
    ) -> int:
        cur = await self.conn.execute(
            """INSERT INTO vacancies (user_id, url, source, title, company, salary, description)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (user_id, url, source, title, company, salary, description),
        )
        await self.conn.commit()
        return int(cur.lastrowid)

    async def get_vacancy(self, user_id: int, vacancy_id: int) -> VacancyRow | None:
        async with self.conn.execute(
            "SELECT * FROM vacancies WHERE id = ? AND user_id = ?", (vacancy_id, user_id)
        ) as cur:
            row = await cur.fetchone()
        return _vacancy(row) if row else None

    async def find_vacancy_by_url(self, user_id: int, url: str) -> VacancyRow | None:
        async with self.conn.execute(
            "SELECT * FROM vacancies WHERE user_id = ? AND url = ? ORDER BY id DESC LIMIT 1", (user_id, url)
        ) as cur:
            row = await cur.fetchone()
        return _vacancy(row) if row else None

    async def list_vacancies(self, user_id: int, limit: int = 20) -> list[VacancyRow]:
        async with self.conn.execute(
            "SELECT * FROM vacancies WHERE user_id = ? ORDER BY id DESC LIMIT ?", (user_id, limit)
        ) as cur:
            rows = await cur.fetchall()
        return [_vacancy(r) for r in rows]

    async def status_counts(self, user_id: int) -> dict[str, int]:
        async with self.conn.execute(
            "SELECT status, COUNT(*) AS n FROM vacancies WHERE user_id = ? GROUP BY status", (user_id,)
        ) as cur:
            rows = await cur.fetchall()
        return {r["status"]: r["n"] for r in rows}

    async def set_status(self, user_id: int, vacancy_id: int, status: str) -> None:
        if status not in STATUSES:
            raise ValueError(f"unknown status {status}")
        await self.conn.execute(
            """UPDATE vacancies SET status = ?, updated_at = datetime('now'),
               applied_at = CASE WHEN ? = 'applied' THEN datetime('now') ELSE applied_at END
               WHERE id = ? AND user_id = ? AND status != ?""",
            (status, status, vacancy_id, user_id, status),
        )
        await self.conn.commit()

    async def set_fit(
        self, user_id: int, vacancy_id: int, score: int | None, summary: str | None, gaps: list[str]
    ) -> None:
        await self.conn.execute(
            """UPDATE vacancies SET fit_score = ?, fit_summary = ?, gaps = ?, updated_at = datetime('now')
               WHERE id = ? AND user_id = ?""",
            (score, summary, json.dumps(gaps, ensure_ascii=False), vacancy_id, user_id),
        )
        await self.conn.commit()

    async def set_criteria(self, user_id: int, vacancy_id: int, criteria: list[dict[str, Any]]) -> None:
        await self.conn.execute("UPDATE vacancies SET criteria = ? WHERE id = ? AND user_id = ?",
                                (json.dumps(criteria, ensure_ascii=False), vacancy_id, user_id))
        await self.conn.commit()

    # --- letters --------------------------------------------------------------------------

    async def add_letter(self, vacancy_id: int, text: str, provider: str | None) -> int:
        cur = await self.conn.execute(
            "INSERT INTO letters (vacancy_id, text, provider) VALUES (?, ?, ?)", (vacancy_id, text, provider)
        )
        await self.conn.commit()
        return int(cur.lastrowid)

    async def latest_letter(self, vacancy_id: int) -> str | None:
        async with self.conn.execute(
            "SELECT text FROM letters WHERE vacancy_id = ? ORDER BY id DESC LIMIT 1", (vacancy_id,)
        ) as cur:
            row = await cur.fetchone()
        return row["text"] if row else None

    # --- searches (hh RSS subscriptions) --------------------------------------------------

    async def add_search(self, user_id: int, rss_url: str, label: str, kind: str = "hh") -> int | None:
        """New search id, or None when this user already follows that feed. kind: 'hh', 'finder' or 'tg'."""
        cur = await self.conn.execute(
            "INSERT OR IGNORE INTO searches (user_id, rss_url, label, kind) VALUES (?, ?, ?, ?)",
            (user_id, rss_url, label, kind),
        )
        await self.conn.commit()
        return int(cur.lastrowid) if cur.rowcount else None

    async def list_searches(self, user_id: int | None = None) -> list[Search]:
        query, args = "SELECT * FROM searches", ()
        if user_id is not None:
            query, args = query + " WHERE user_id = ?", (user_id,)
        async with self.conn.execute(query + " ORDER BY id", args) as cur:
            rows = await cur.fetchall()
        return [Search(id=r["id"], user_id=r["user_id"], rss_url=r["rss_url"], label=r["label"], errors=r["errors"],
                       kind=r["kind"]) for r in rows]

    async def rename_search(self, search_id: int, label: str) -> None:
        await self.conn.execute("UPDATE searches SET label = ? WHERE id = ?", (label, search_id))
        await self.conn.commit()

    async def delete_search(self, user_id: int, search_id: int) -> None:
        await self.conn.execute("DELETE FROM searches WHERE id = ? AND user_id = ?", (search_id, user_id))
        await self.conn.commit()

    async def mark_search_checked(self, search_id: int, ok: bool) -> int:
        """Record a check; returns the number of consecutive failures."""
        if ok:
            await self.conn.execute(
                "UPDATE searches SET errors = 0, last_checked = datetime('now') WHERE id = ?", (search_id,)
            )
        else:
            await self.conn.execute(
                "UPDATE searches SET errors = errors + 1, last_checked = datetime('now') WHERE id = ?", (search_id,)
            )
        await self.conn.commit()
        async with self.conn.execute("SELECT errors FROM searches WHERE id = ?", (search_id,)) as cur:
            row = await cur.fetchone()
        return row["errors"] if row else 0

    # --- feed items -----------------------------------------------------------------------

    async def known_urls(self, user_id: int, urls: list[str]) -> set[str]:
        """URLs already seen in a feed or already sent to the bot by hand."""
        if not urls:
            return set()
        marks = ",".join("?" * len(urls))
        known: set[str] = set()
        for table in ("feed_items", "vacancies"):
            async with self.conn.execute(
                f"SELECT url FROM {table} WHERE user_id = ? AND url IN ({marks})", (user_id, *urls)
            ) as cur:
                known.update(r["url"] for r in await cur.fetchall())
        return known

    async def add_feed_item(self, user_id: int, search_id: int | None, *, url: str, title: str,
                            company: str | None, region: str | None, salary: str | None,
                            score: int | None, reason: str | None, notified: bool,
                            text: str | None = None, remote: bool = False, query: str | None = None,
                            alternate: str | None = None) -> int | None:
        cur = await self.conn.execute(
            """INSERT OR IGNORE INTO feed_items
               (user_id, search_id, url, title, company, region, salary, score, reason, notified, text, remote,
                query, alternate)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (user_id, search_id, url, title, company, region, salary, score, reason, int(notified), text,
             int(remote), query, alternate),
        )
        await self.conn.commit()
        return int(cur.lastrowid) if cur.rowcount else None

    async def hide_feed_item(self, user_id: int, item_id: int) -> None:
        await self.conn.execute("INSERT OR IGNORE INTO feed_hidden (user_id, item_id) VALUES (?, ?)",
                                (user_id, item_id))
        await self.conn.commit()

    async def get_feed_item(self, user_id: int, item_id: int) -> FeedItemRow | None:
        async with self.conn.execute(
            "SELECT * FROM feed_items WHERE id = ? AND user_id = ?", (item_id, user_id)
        ) as cur:
            r = await cur.fetchone()
        if r is None:
            return None
        return FeedItemRow(id=r["id"], user_id=r["user_id"], url=r["url"], title=r["title"], company=r["company"],
                           region=r["region"], salary=r["salary"], score=r["score"], reason=r["reason"],
                           text=r["text"])
