import asyncio
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app import finder, sources
from app.db import Database
from app.deep_search import DeepSearch, prioritize
from app.feeds import FeedError, FeedItem
from app.poller import FeedPoller
from app.rater import PAGES_PER_DAY, Rater, pages_left
from app.vacancy import VacancyError, canonical_url, fetch_vacancy
from app.web import deck, service
from app.web.searches import Searches
from tests.test_deep_search import PROFILE, FakeLLM, feed

URL = "https://finder.work/vacancies/42"
JOB = {"id": 42, "title": "Оператор 42", "employer": "Компания", "salary": "65000 RUB",
       "city": "Пермь", "workplace": "remote", "excerpt": "Помощь клиентам", "description": "Письма и чат. " * 25}


@pytest.fixture
async def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(finder, "_next_call", 0)
    monkeypatch.setattr(finder, "INTERVAL", 0)
    for attr in ("REQUEST_PAUSE", "PAGE_PAUSE", "MODEL_PAUSE"):
        monkeypatch.setattr("app.deep_search." + attr, 0)
    db = Database(str(tmp_path / "t.db"))
    await db.connect()
    await service.ensure_schema(db)
    for key, value in PROFILE.items():
        await db.set_profile_field(1, key, value)
    await db.set_onboarded(1)
    site = {"jobs": [JOB], "requests": [], "status": 200, "active": True, "hh": 200}

    def handler(req):
        if req.url.host == "hh.ru":
            return httpx.Response(site["hh"], text=feed([]))
        assert str(req.url) == finder.ENDPOINT
        call = json.loads(req.content)["params"]
        site["requests"].append(call)
        if call["name"] == "get_vacancy":
            payload = {**JOB, "active": site["active"]}
        else:
            offset = call["arguments"]["offset"]
            payload = {"results": site["jobs"][offset:offset+20]}
        body = json.dumps({"result": {"structuredContent": payload}})
        return httpx.Response(site["status"], text=f"event: message\ndata: {body}\n\n")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        yield db, http, site
    await db.close()


async def test_finder_pages_privacy_and_expiry(setup):
    db, http, site = setup
    old = (datetime.now(UTC) - timedelta(days=31)).isoformat()
    site["jobs"] = [{**JOB, "id": i} for i in range(20)] + [JOB, JOB, {**JOB, "id": 45, "posted_at": old}]
    results = await finder.search(http, "оператор", {**PROFILE, "location": "Пермь"}, pages=2)
    assert len(results) == 21
    assert results[-1].url == URL and results[-1].remote and results[-1].salary == "65000 ₽"
    assert site["requests"][-1]["arguments"] == {"country": "ru", "query": "оператор", "limit": 20, "offset": 20}
    await finder.search(http, "оператор", {"location": "Пермь"})
    assert site["requests"][-1]["arguments"]["city"] == "Пермь"
    assert canonical_url(URL + "?utm_source=mcp") == URL
    assert (await fetch_vacancy(http, URL)).description == JOB["description"].strip()
    site["active"] = False
    with pytest.raises(VacancyError, match="закрыта"):
        await fetch_vacancy(http, URL)
    site["status"] = 429
    with pytest.raises(FeedError):
        await finder.search(http, "оператор", PROFILE)


async def test_finder_subscription_rating_stats_and_undo(setup, monkeypatch):
    db, http, site = setup
    llm = FakeLLM()
    poller = FeedPoller(None, db, llm, http, {1}, 30, 6)
    searches = Searches(db, llm, http, poller)
    await searches.add_finder(1, "Оператор чата")
    await asyncio.gather(*searches.checks.tasks)
    sub = (await db.list_searches(1))[0]
    assert sub.kind == "finder" and await poller.check_search(sub) == 0
    rater = Rater(None, db, llm, http, {1})
    rater._site_until = float("inf")
    await rater._score_round(1, PROFILE)
    assert await pages_left(db, 1) == PAGES_PER_DAY
    card = (await deck.deck(db, 1, 6))["cards"][0]
    assert not card["preliminary"] and card["kind"] == "finder" and card["description"]
    vid = await deck.take(db, 1, card["id"])
    assert (await db.get_vacancy(1, vid)).source == "finder"
    assert (await sources.stats(db, 1, 6))["queries"][0]["taken"] == 1
    await deck.undo(db, 1)
    assert not (await sources.stats(db, 1, 6))["queries"][0]["taken"]
    vid = await deck.take(db, 1, card["id"])
    await db.set_status(1, vid, "applied")
    await db.set_status(1, vid, "interview")
    assert (await sources.stats(db, 1, 6))["sources"][1] == dict(label="Finder", found=1, good=1, taken=1, applied=1)
    assert not (await sources.stats(db, 2, 6))["queries"]


async def test_matching_across_platforms_and_users(setup):
    db, http, site = setup
    hh = FeedItem(url="https://hh.ru/vacancy/91", title="Оператор-чата", company="ООО «Ёлка»")
    other = FeedItem(url=URL, title="оператор чата", company="елка")
    assert await sources.unseen(db, 1, PROFILE, [hh, other]) == [hh]
    assert hh.alternate == URL
    i = await db.add_feed_item(1, 2, url=hh.url, title=hh.title, company=hh.company,
                               region=None, salary=None, score=9, reason=None, notified=True)
    assert not await sources.unseen(db, 1, PROFILE, [other])
    assert (await deck.card(db, 1, i))["alternate"] == URL
    await deck.skip(db, 1, i)
    assert not await sources.unseen(db, 1, PROFILE, [other])
    assert await sources.unseen(db, 2, PROFILE, [other]) == [other]


async def test_deep_when_hh_unavailable(setup):
    db, http, site = setup
    site["hh"] = 503
    llm = FakeLLM()
    deep = DeepSearch(None, db, llm, http, Rater(None, db, llm, http, {1}))
    await deep.start(1)
    await asyncio.gather(*deep.runs.tasks)
    last = (await deep.status(1))["last"]
    assert last["good"] == 1 and last["warning"].startswith("hh")
    assert (await deck.deck(db, 1, 6))["cards"][0]["kind"] == "finder"


def test_query_selection():
    history = [dict(label="Продажи", found=20, good=0, taken=0, applied=0),
               dict(label="Чаты", found=7, good=4, taken=2, applied=1)]
    assert prioritize(["продажи", "новое", "чаты"], history) == ["чаты", "новое", "продажи"]
    assert not finder.clean_query("a@example.org") and not finder.clean_query("+7 999 123 45 67")


async def test_keep_distinct_jobs_and_unknown_employers(setup):
    db, http, site = setup
    items = [FeedItem(url=f"{sources.FINDER}{i}", title="Оператор", company=company, salary=salary, region=city)
             for i, (company, salary, city) in enumerate([
                 ("К", "50 000 ₽", "Пермь"), ("К", "105 000 ₽", "Пермь"), ("К", "105 000 ₽", "Казань"),
                 (None, None, None), (None, None, None)])]
    assert await sources.unseen(db, 1, PROFILE, items) == items


async def test_failed_finder_keeps_hh_and_reports_partial_result(setup, monkeypatch):
    db, http, site = setup
    site["status"] = 503
    llm = FakeLLM()
    deep = DeepSearch(None, db, llm, http, Rater(None, db, llm, http, {1}))

    async def hh(*args):
        return [FeedItem(url="https://hh.ru/vacancy/77", title="Оператор 77", company="Фирма")]

    monkeypatch.setattr(deep, "_hh", hh)
    deep.rater._site_until = float("inf")
    await deep.start(1)
    await asyncio.gather(*deep.runs.tasks)
    last = (await deep.status(1))["last"]
    assert last["good"] == 1 and "Finder" in last["warning"]
    assert (await deck.deck(db, 1, 6))["cards"][0]["kind"] == "hh"


async def test_new_titles_take_personal_results_into_account():
    from app.deep_search import job_titles

    class Model:
        async def complete(self, system, prompt, **kwargs):
            assert "Удачные: ['чаты']" in prompt and "Слабые: ['оператор продаж']" in prompt
            return json.dumps({"titles": ["Чаты", "чаты", "a@example.org", "чат-поддержка"]}), "fake"

    history = [dict(label="оператор продаж", found=8, good=0, taken=0),
               dict(label="чаты", found=5, good=4, taken=1)]
    assert await job_titles(Model(), {**PROFILE, "roles": "Оператор"}, history) == ["Оператор", "чаты", "чат-поддержка"]


async def test_search_stats_exclude_old_records_and_other_profiles(setup):
    db, http, site = setup
    for i in range(3):
        await db.add_feed_item(1, 1, url=f"{URL}{i}", title=f"Роль {i}", company="К", region=None,
                               salary=None, score=9, reason=None, notified=True, query="роль")
    await db.conn.execute("UPDATE feed_items SET created_at=datetime('now','-31 days') WHERE id=1")
    assert (await sources.stats(db, 1, 6))["queries"][0]["found"] == 2
    await db.set_profile_field(1, "feed_since", "2100-01-01")
    assert not (await sources.stats(db, 1, 6))["queries"]
