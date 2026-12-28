import json

import httpx
import pytest

from app.db import Database
from app.letter_queue import MAX_TRIES, LetterQueue
from app.llm import LLMError
from app.rater import disliked
from app.vacancy import Vacancy, VacancyError
from app.web import deck, service

TEXT = "Отвечать клиентам в чате и почте, вести базу знаний. " * 6


class FakeLLM:
    def __init__(self, error=None):
        self.error = error

    async def complete(self, system, user, *, json_mode=True, fast=False):
        if self.error:
            raise LLMError(self.error)
        return json.dumps({"role": {"score": 8}, "letter": "Два года отвечаю в чатах.", "gaps": []}), "fake"


@pytest.fixture
async def world(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    await db.connect()
    await service.ensure_schema(db)
    for user in (1, 2):
        await db.set_profile_field(user, "name", "Аня")

    async def add(n, score, user=1, text=TEXT, title=None, company="Икс"):
        return await db.add_feed_item(user, 1, url=f"https://hh.ru/vacancy/{user}{n}", title=title or f"Работа {n}",
                                      company=company, region=None, salary=None, score=score, reason="ок",
                                      notified=False, text=text)

    yield db, add
    await db.close()


async def ids(db, user=1):
    return [c["id"] for c in (await deck.deck(db, user, 6))["cards"]]


async def test_cards_best_first_and_weak_only_counted(world):
    db, add = world
    six, nine, weak, theirs = await add(1, 6), await add(2, 9), await add(3, 3), await add(4, 9, user=2)
    d = await deck.deck(db, 1, 6)
    assert [c["id"] for c in d["cards"]] == [nine, six] and d["weak"] == 1 and d["can_undo"] is False
    assert d["cards"][0]["description"] == TEXT.strip() or d["cards"][0]["description"] == TEXT
    assert await ids(db, 2) == [theirs] and weak


async def test_undo_goes_back_step_by_step_and_removes_the_vacancy(world):
    db, add = world
    a, b, c = await add(1, 9), await add(2, 8), await add(3, 7)
    await deck.skip(db, 1, a)
    vacancy = await deck.take(db, 1, b)
    await deck.skip(db, 1, c)
    assert await ids(db) == []
    assert [(await deck.undo(db, 1))["id"] for _ in range(3)] == [c, b, a]
    assert await ids(db) == [a, b, c] and await db.get_vacancy(1, vacancy) is None
    with pytest.raises(deck.CannotUndo):
        await deck.undo(db, 1)


async def test_undo_never_deletes_a_vacancy_already_answered(world):
    db, add = world
    vacancy = await deck.take(db, 1, await add(1, 9))
    await db.set_status(1, vacancy, "applied")
    with pytest.raises(deck.CannotUndo):
        await deck.undo(db, 1)
    assert await db.get_vacancy(1, vacancy)


async def test_people_cannot_touch_each_others_cards(world):
    db, add = world
    item = await add(1, 9)
    for call in (deck.take, deck.skip, deck.card):
        with pytest.raises(service.NotFound):
            await call(db, 2, item)
    await deck.skip(db, 1, item)
    with pytest.raises(deck.CannotUndo):
        await deck.undo(db, 2)


async def test_repeated_posting_goes_with_the_first(world):
    db, add = world
    first = await add(1, 9, title="Оператор")
    second = await add(2, 8, title="Оператор")
    assert await ids(db) == [first]
    await deck.skip(db, 1, first)
    assert await ids(db) == []
    await deck.undo(db, 1)
    assert await ids(db) == [first] and second


async def test_reason_reaches_the_next_scores(world):
    db, add = world
    item = await add(1, 9, title="Ночной оператор")
    await deck.skip(db, 1, item)
    assert await disliked(db, 1) == ""
    await deck.give_reason(db, 1, item, "schedule")
    assert "график — Ночной оператор" in await disliked(db, 1)
    assert await disliked(db, 2) == ""
    with pytest.raises(ValueError):
        await deck.give_reason(db, 1, item, "whatever")


# --- letters in the background ---------------------------------------------------------------


async def test_letter_is_written_after_take(world):
    db, add = world
    vacancy = await deck.take(db, 1, await add(1, 9))
    assert (await service.vacancy_list(db, 1))[0]["letter_state"] == "writing"
    queue = LetterQueue(db, FakeLLM(), None)
    assert await queue.step() and not await queue.step()
    assert (await db.latest_letter(vacancy)).startswith("Два года")
    assert (await service.vacancy_list(db, 1))[0]["letter_state"] == "ready"


async def test_missing_text_is_read_or_asked_for(world, monkeypatch):
    db, add = world
    vacancy = await deck.take(db, 1, await add(1, 9, text=None))

    async def closed(http, url):
        raise VacancyError("403", 403)

    monkeypatch.setattr("app.rater.fetch_vacancy", closed)
    queue = LetterQueue(db, FakeLLM(), None)
    await queue.step()
    detail = await service.vacancy_detail(db, 1, vacancy)
    assert detail["job"]["state"] == "failed" and "Вставь" in detail["job"]["error"]
    await service.set_text(db, 1, vacancy, TEXT)
    await queue.step()
    assert await db.latest_letter(vacancy)

    async def opened(http, url):
        return Vacancy(description=TEXT, url=url, company="Из страницы")

    monkeypatch.setattr("app.rater.fetch_vacancy", opened)
    other = await deck.take(db, 1, await add(2, 9, text=None))
    await queue.step()
    assert (await db.get_vacancy(1, other)).description == TEXT and await db.latest_letter(other)


async def test_busy_model_retries_then_gives_up(world):
    db, add = world
    vacancy = await deck.take(db, 1, await add(1, 9))
    queue = LetterQueue(db, FakeLLM("quota"), None)
    assert await queue.step() and not await queue.step()  # waits for its next try
    for _ in range(MAX_TRIES - 1):
        await db.conn.execute("UPDATE letter_jobs SET next_at = datetime('now')")
        await queue.step()
    assert (await service.letter_job(db, vacancy))["state"] == "failed"


async def test_card_taken_back_while_its_letter_is_written(world):
    db, add = world
    await deck.take(db, 1, await add(1, 9))

    class Slow(FakeLLM):
        async def complete(self, *a, **kw):
            if (await deck.deck(db, 1, 6))["can_undo"]:
                await deck.undo(db, 1)
            return await super().complete(*a, **kw)

    assert await LetterQueue(db, Slow(), None).step()
    async with db.conn.execute("SELECT (SELECT COUNT(*) FROM letters) + (SELECT COUNT(*) FROM letter_jobs)") as cur:
        assert (await cur.fetchone())[0] == 0


# --- the profile -----------------------------------------------------------------------------


async def test_profile_change_scores_open_cards_again(world):
    db, add = world
    item = await add(1, 9)
    await service.set_profile(db, 1, "tone", "Живой")
    assert await ids(db) == [item]
    await service.set_profile(db, 1, "directions", ["Поддержка", "Продажи"])
    view = {f["key"]: f for f in (await service.profile_view(db, 1))["fields"]}
    assert view["directions"]["value"] == ["Поддержка", "Продажи"] and "Все три" not in view["directions"]["options"]
    d = await deck.deck(db, 1, 6)
    assert d["cards"] == [] and d["waiting"] == 1
    await service.set_profile(db, 1, "directions", [])
    assert (await db.get_profile(1)).data["directions"] == ""
    for key, value in (("salary_min", "много"), ("name", ""), ("resume", "коротко")):
        with pytest.raises(VacancyError):
            await service.set_profile(db, 1, key, value)


async def test_page_files_are_versioned_and_routes_guarded(tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    from app.llm import LLMChain
    from app.web.server import build_app

    db = Database(str(tmp_path / "p.db"))
    await db.connect()
    await service.ensure_schema(db)
    http = httpx.AsyncClient()
    client = TestClient(TestServer(build_app(db, LLMChain([]), http, "1:T", {1})))
    await client.start_server()
    page = await (await client.get("/")).text()
    assert page.count("?v=") == 7
    assert "immutable" in (await client.get("/static/core.js")).headers["Cache-Control"]
    assert (await client.get("/static/../server.py")).status == 404
    for method, path in (("GET", "/api/deck"), ("POST", "/api/deck/undo"), ("GET", "/api/profile"),
                         ("POST", "/api/profile/resume-file")):
        assert (await client.request(method, path)).status == 401
    await client.close()
    await http.aclose()
    await db.close()
