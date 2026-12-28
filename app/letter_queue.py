"""Letters for taken cards, written in the background. The queue is in the database, so a restart loses nothing."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from typing import Any

import httpx

from app.db import Database
from app.llm import LLMChain, LLMError
from app.rater import read_details
from app.vacancy import VacancyError
from app.web.service import NotFound, write_letter

log = logging.getLogger(__name__)

PAUSE = 2.0
MAX_TRIES = 6
RETRY_MINUTES = 3
NO_PAGE = "Страница вакансии не открылась. Вставь её текст, и я напишу письмо."
NO_MODEL = "Нейросеть долго не отвечает. Нажми «Написать письмо», чтобы попробовать ещё раз."


class LetterQueue:
    def __init__(self, db: Database, llm: LLMChain, http: httpx.AsyncClient) -> None:
        self.db, self.llm, self.http = db, llm, http

    async def run(self) -> None:
        while True:
            try:
                busy = await self.step()
            except Exception:
                log.exception("letter queue failed")
                busy = False
            await asyncio.sleep(0 if busy else PAUSE)

    async def _one(self, query: str, args: tuple[Any, ...] = ()) -> Any:
        async with self.db.conn.execute(query, args) as cur:
            return await cur.fetchone()

    async def step(self) -> bool:
        """Do one job. False when there is nothing to do now."""
        job = await self._one("SELECT * FROM letter_jobs WHERE state = 'queued' AND next_at <= datetime('now') "
                              "ORDER BY next_at, created_at LIMIT 1")
        if job is None:
            return False
        vacancy_id, user_id = job["vacancy_id"], job["user_id"]
        try:
            vacancy = await self.db.get_vacancy(user_id, vacancy_id)
            if vacancy is not None and not await self.db.latest_letter(vacancy_id):
                if not vacancy.description:
                    await self._read(user_id, vacancy)
                await write_letter(self.db, self.llm, user_id, vacancy_id, "write")
            await self._done(vacancy_id)
        except (NotFound, sqlite3.IntegrityError):
            await self._done(vacancy_id)  # the card was taken back while its letter was being written
        except VacancyError as exc:
            log.info("no text for vacancy %s: %s", vacancy_id, exc)
            await self._fail(vacancy_id, NO_PAGE)
        except LLMError as exc:
            log.warning("letter for vacancy %s failed (try %s): %s", vacancy_id, job["tries"] + 1, str(exc)[:200])
            if job["tries"] + 1 >= MAX_TRIES:
                await self._fail(vacancy_id, NO_MODEL)
            else:
                await self.db.conn.execute(
                    "UPDATE letter_jobs SET tries = tries + 1, next_at = datetime('now', ?) WHERE vacancy_id = ?",
                    (f"+{RETRY_MINUTES} minutes", vacancy_id))
                await self.db.conn.commit()
        return True

    async def _read(self, user_id: int, vacancy: Any) -> None:
        row = await self._one("SELECT * FROM feed_items WHERE user_id = ? AND url = ?", (user_id, vacancy.url))
        if row is None:
            raise VacancyError("no feed item")
        page = await read_details(self.db, self.http, user_id, row)
        await self.db.conn.execute(
            """UPDATE vacancies SET description = ?, company = COALESCE(company, ?), salary = COALESCE(salary, ?)
               WHERE id = ? AND user_id = ?""", (page.description, page.company, page.salary, vacancy.id, user_id))
        await self.db.conn.commit()

    async def _done(self, vacancy_id: int) -> None:
        await self.db.conn.execute("DELETE FROM letter_jobs WHERE vacancy_id = ?", (vacancy_id,))
        await self.db.conn.commit()

    async def _fail(self, vacancy_id: int, error: str) -> None:
        await self.db.conn.execute("UPDATE letter_jobs SET state = 'failed', error = ? WHERE vacancy_id = ?",
                                   (error, vacancy_id))
        await self.db.conn.commit()
