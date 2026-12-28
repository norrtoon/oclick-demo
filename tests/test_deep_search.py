import asyncio
import json
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

import app.deep_search as deep_module
from app.db import Database
from app.deep_search import DeepSearch, TooSoon, is_recent, job_titles
from app.feeds import FeedItem
from app.llm import LLMError
from app.rater import MAX_TRIES, Rater
from app.web import deck, service

PROFILE = {"name": "Аня", "resume": "Поддержка 2 года, чаты. " * 20, "directions": "Поддержка, Продажи",
           "work_format": "Удалёнка", "level": "1–3 года", "salary_min": 50000}
PAGE = '<h1 data-qa="vacancy-title">x</h1><div data-qa="vacancy-description">' + "Отвечать в чате. " * 20 + "</div>"


def feed(numbers, days=1):
    when = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    items = "".join(f"<item><title>Оператор {n}</title><link>https://hh.ru/vacancy/{n}</link><pubDate>{when}</pubDate>"
                    f"<description>&lt;p&gt;Вакансия компании: К{n}&lt;/p&gt;</description></item>" for n in numbers)
    return f"<rss><channel>{items}</channel></rss>"


class FakeLLM:
    def __init__(self):
        self.fail_rank = 0
        self.scored = 0

    async def complete(self, system, user, *, json_mode=True, fast=False):
        if "названия должностей, под которыми" in system:
            return json.dumps({"titles": ["Оператор чата", "оператор чата", "«Специалист поддержки»"]}), "fake"
        if "список вакансий" in system:
            if self.fail_rank:
                self.fail_rank -= 1
                raise LLMError("quota")
            count = user.split("ВАКАНСИИ")[1].count("Оператор ")
            return json.dumps({"items": [{"i": i, "score": 8 if i < 18 else 2, "reason": "ок"}
                                         for i in range(count)]}), "fake"
        self.scored += 1
        return json.dumps({"role": {"score": 9}, "experience": {"score": 9}, "summary": "Да"}), "fake"


@pytest.fixture
async def world(tmp_path, monkeypatch):
    async def public(url):
        return None

    monkeypatch.setattr("app.vacancy._check_public", public)
    for name in ("REQUEST_PAUSE", "MODEL_PAUSE", "PAGE_PAUSE"):
        monkeypatch.setattr(deep_module, name, 0)
    db = Database(str(tmp_path / "t.db"))
    await db.connect()
    await service.ensure_schema(db)
    for user in (1, 2):
        for key, value in PROFILE.items():
            await db.set_profile_field(user, key, value)
        await db.set_onboarded(user)
    site = {"queries": [], "pages": 0, "rss": 200, "page": 200}

    monkeypatch.setattr("app.finder.INTERVAL", 0)
    monkeypatch.setattr("app.finder._next_call", 0)

    def handler(request):
        if request.url.host == "mcp.finder.work":
            return httpx.Response(site["rss"], json={"result": {"structuredContent": {"results": []}}})
        if "/rss" in request.url.path:
            query = {k: v[0] for k, v in parse_qs(urlparse(str(request.url)).query).items()}
            site["queries"].append(query)
            start = len(site["queries"]) * 7
            return httpx.Response(site["rss"], text=feed(range(start, start + 20)))
        site["pages"] += 1
        return httpx.Response(site["page"], text=PAGE, headers={"content-type": "text/html"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    llm = FakeLLM()
    rater = Rater(None, db, llm, http, {1, 2})
    search = DeepSearch(None, db, llm, http, rater)

    async def run(user=1):
        await search.start(user)
        await asyncio.gather(*search.runs.tasks)
        return await search.status(user)

    yield db, site, llm, search, run
    await db.close()
    await http.aclose()


async def test_finds_dedupes_reads_only_the_best_and_fills_the_deck(world):
    db, site, llm, search, run = world
    status = await run()
    assert len(site["queries"]) == 2 * 3  # two different titles, three slices each
    assert {q["order_by"] for q in site["queries"]} == {"relevance", "publication_time"}
    assert all(q["work_format"] == "REMOTE" and q["salary"] == "50000" for q in site["queries"])
    assert status["last"]["state"] == "done" and status["last"]["looked"] == 55  # 7..61, repeats dropped
    assert site["pages"] == 15 and llm.scored == 15
    d = await deck.deck(db, 1, 6)
    assert d["left"] == status["last"]["good"] and d["cards"][0]["source"] == "Глубокий поиск"
    assert (await deck.deck(db, 2, 6))["left"] == 0
    async with db.conn.execute("SELECT MIN(tries) AS t, MIN(notified) AS n FROM feed_items WHERE rating='quick'") as cur:
        row = await cur.fetchone()
    assert (row["t"], row["n"]) == (MAX_TRIES, 1)  # the rater leaves the rest alone, the chat stays quiet


async def test_once_a_day_and_not_without_a_profile(world):
    db, site, llm, search, run = world
    status = await run()
    assert not status["available"] and status["next_at"]
    with pytest.raises(TooSoon):
        await search.start(1)
    assert (await search.status(2))["available"]
    await db.conn.execute("UPDATE deep_runs SET started_at = datetime('now', '-21 hours')")
    assert not (await search.status(1))["available"]
    await db.conn.execute("UPDATE deep_runs SET started_at = datetime('now', '-24 hours')")
    assert (await search.status(1))["available"]
    await db.set_profile_field(3, "name", "Пустой")
    with pytest.raises(TooSoon):
        await search.start(3)


async def test_decided_vacancies_do_not_return_but_old_scores_get_a_chance(world):
    db, site, llm, search, run = world

    async def add(n):
        return await db.add_feed_item(1, 1, url=f"https://hh.ru/vacancy/{n}", title=f"Оператор {n}", company=f"К{n}",
                                      region=None, salary=None, score=6, reason="без резюме", notified=True)

    skipped, taken, old = await add(8), await add(9), await add(10)
    await deck.skip(db, 1, skipped)
    vacancy = await deck.take(db, 1, taken)
    await db.conn.execute("UPDATE feed_items SET created_at = '2026-01-01' WHERE id = ?", (old,))
    await db.set_profile_field(1, "feed_since", "2026-06-01")
    await run()
    async with db.conn.execute("SELECT id, search_id FROM feed_items WHERE id IN (?, ?, ?) ORDER BY id",
                               (skipped, taken, old)) as cur:
        assert [r["search_id"] for r in await cur.fetchall()] == [1, 1, -1]
    assert await db.get_vacancy(1, vacancy)


async def test_failures_do_not_use_up_the_day(world):
    db, site, llm, search, run = world
    site["rss"] = 503
    status = await run()
    assert status["last"]["state"] == "failed" and "hh" in status["last"]["error"] and status["available"]
    assert len(site["queries"]) == 3  # stops knocking after three refusals
    site["rss"], llm.fail_rank = 200, 1
    assert (await run())["last"]["state"] == "done"  # one busy moment is waited out


async def test_refused_pages_stop_reading(world):
    db, site, llm, search, run = world

    async def quiet(*args):
        return None

    search.rater._send = quiet
    site["page"] = 429
    status = await run()
    assert site["pages"] == 1 and status["last"]["state"] == "done" and status["last"]["good"] > 0


async def test_interrupted_run_can_be_repeated(tmp_path):
    path = str(tmp_path / "t.db")
    db = Database(path)
    await db.connect()
    await db.conn.execute("INSERT INTO deep_runs (user_id) VALUES (1)")
    await db.conn.commit()
    await db.close()
    db = Database(path)
    await db.connect()
    status = await DeepSearch(None, db, None, None, None).status(1)
    assert status["available"] and "перезапуск" in status["last"]["error"]
    await db.close()


async def test_titles_fall_back_and_old_posts_are_left_out():
    class Down:
        async def complete(self, *a, **kw):
            raise LLMError("quota")

    titles = await job_titles(Down(), {"directions": "Продажи", "roles": "Техподдержка"})
    assert titles == ["Техподдержка", "менеджер по продажам", "менеджер по работе с клиентами"]
    old = (datetime.now(UTC) - timedelta(days=40)).isoformat()
    assert not is_recent(FeedItem(url="u", title="t", published=old)) and is_recent(FeedItem(url="u", title="t"))


async def test_parallel_starts_launch_one_search(world):
    db, site, llm, search, run = world
    await asyncio.gather(search.start(1), search.start(1))
    await asyncio.gather(*search.runs.tasks)
    assert len(site["queries"]) == 6
    async with db.conn.execute("SELECT count(*) FROM deep_runs") as cur:
        assert (await cur.fetchone())[0] == 1


async def test_seen_company_title_and_blank_company_duplicates(world):
    db, site, llm, search, run = world
    await db.add_feed_item(1, 1, url="old", title=" Оператор ", company="Фирма",
                           region=None, salary=None, score=7, reason=None, notified=True)
    items = [FeedItem(url="u", title="оператор", company="ФИРМА"),
             FeedItem(url="v", title="Другой"), FeedItem(url="w", title="Другой ")]
    assert [i.url for i in await search._unseen(1, PROFILE, items)] == ["v"]
    assert [i.url for i in await search._unseen(2, PROFILE, items)] == ["u", "v"]


async def test_limit_shared_with_background_worker(world, monkeypatch):
    db, site, llm, search, run = world
    monkeypatch.setattr("app.rater.PAGES_PER_DAY", 1)
    search.min_score = 9
    status = await run()
    assert site["pages"] == 1
    assert status["last"]["good"] == (await deck.deck(db, 1, 9))["left"] == 1
    async with db.conn.execute("SELECT * FROM feed_items WHERE rating='quick' LIMIT 1") as cur:
        row = await cur.fetchone()
    await search.rater.score_one(1, PROFILE, row)
    assert site["pages"] == 1


async def test_missing_scores_allow_retry(world, monkeypatch):
    db, site, llm, search, run = world

    async def empty(*args, **kwargs):
        return "{}", "fake"

    monkeypatch.setattr(llm, "complete", empty)
    status = await run()
    assert status["available"] and status["last"]["state"] == "failed"


async def test_api_reports_only_the_callers_search(world):
    from aiohttp.test_utils import TestClient, TestServer

    from app.web.server import build_app
    from tests.test_web import TOKEN, init_data

    db, site, llm, search, run = world
    app = build_app(db, llm, search.http, TOKEN, {1, 2}, deep=search)
    first = {"Authorization": "tma " + init_data(1)}
    second = {"Authorization": "tma " + init_data(2)}
    async with TestClient(TestServer(app)) as client:
        assert (await client.post("/api/deep")).status == 401
        start = await client.post("/api/deep", headers=first)
        assert (await start.json())["running"]
        await asyncio.gather(*search.runs.tasks)
        status = await (await client.get("/api/deep", headers=first)).json()
        assert status["last"]["good"] > 0 and not status["available"]
        assert (await client.post("/api/deep", headers=first)).status == 422
        other = await (await client.get("/api/deep", headers=second)).json()
        assert other["available"] and other["last"] is None and not other["running"]
