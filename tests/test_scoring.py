import json

import httpx
import pytest

from app.db import Database
from app.feeds import FeedItem, build_rank_prompt, is_remote_search
from app.llm import LLMError
from app.profile import directions, get_field, parse_text_answer
from app.rater import PAGES_PER_DAY, Rater, pages_left
from app.scoring import build_prompt, evaluate

REMOTE = {"work_format": "Удалёнка", "directions": "Все три", "resume": "Поддержка 2 года, чаты. " * 20}


def answer(role=9, experience=8, where="remote", calls="none", schedule=None):
    return {"role": {"score": role, "note": "поддержка"}, "experience": {"score": experience, "note": "2 года"},
            "format": {"value": where, "note": ""}, "calls": {"value": calls, "note": ""},
            "schedule": {"score": schedule, "note": "2/2"}, "summary": "Опыт совпадает"}


# --- rules -----------------------------------------------------------------------------------


def test_good_remote_vacancy_scores_high_and_unknown_costs_nothing():
    full = evaluate(answer(), REMOTE, "от 60 000 ₽")
    vague = evaluate(answer(where="unknown", calls="unknown", experience=8), REMOTE, None)
    assert full["score"] == 9 and full["cap"] is None
    assert vague["score"] == 9
    notes = {c["key"]: (c["score"], c["note"]) for c in vague["criteria"]}
    assert notes["format"] == (None, "не указано") and notes["salary"] == (None, "не указана")


def test_cold_calls_and_office_are_capped():
    assert evaluate(answer(10, 10, calls="cold"), REMOTE, None)["score"] == 4
    office = evaluate(answer(10, 10, where="office"), REMOTE, None)
    assert office["score"] == 4 and office["cap"] == "не удалёнка"
    assert evaluate(answer(10, 10, where="hybrid"), REMOTE, None)["score"] == 4
    # Someone who does not ask for remote work is not punished for an office.
    assert evaluate(answer(10, 10, where="office"), {"work_format": "Неважно"}, None)["score"] == 10
    # Incoming calls are fine.
    assert evaluate(answer(10, 10, calls="warm"), REMOTE, None)["score"] >= 9


def test_other_profession_is_not_lifted_by_remote_and_pay():
    assert evaluate(answer(role=1, experience=9), {**REMOTE, "salary_min": 50000}, "от 200 000 ₽")["score"] <= 3


def test_low_pay_costs_moderately():
    profile = {**REMOTE, "salary_min": 60000}
    enough, little = (evaluate(answer(), profile, s)["score"] for s in ("до 70 000 ₽", "до 40 000 ₽"))
    assert enough == 9 and 6 <= little < enough
    dollars = evaluate(answer(), profile, "от 500 $")
    assert next(c for c in dollars["criteria"] if c["key"] == "salary")["score"] is None


def test_unusable_answer_is_an_error():
    for bad in ({}, {"role": "да"}, {"role": {"score": None}}):
        with pytest.raises(LLMError):
            evaluate(bad, REMOTE, None)


# --- what the model is told ------------------------------------------------------------------


def test_prompts_know_about_directions_and_remote_search():
    assert is_remote_search("https://hh.ru/search/vacancy/rss?text=x&work_format=REMOTE&order_by=publication_time")
    assert not is_remote_search("https://hh.ru/search/vacancy/rss?text=x&area=1")
    item = FeedItem(url="u", title="Оператор", region="Уфа", remote=True)
    quick = build_rank_prompt(REMOTE, [item])
    assert "удалённо (компания: Уфа)" in quick and "продажи" in quick and "наравне" in quick
    assert "удалённо по фильтру hh" in build_prompt(REMOTE, item, "текст")


def test_directions_field():
    field = get_field("directions")
    assert parse_text_answer(field, "продажи, Поддержка") == "Поддержка, Продажи"
    assert parse_text_answer(field, "Все три") == "Поддержка, Call-центр, Продажи"
    assert directions({"directions": "Все три"}) == ["Поддержка", "Call-центр", "Продажи"]
    assert directions({}) == []
    with pytest.raises(ValueError):
        parse_text_answer(field, "космонавт")


# --- the worker ------------------------------------------------------------------------------


class FakeLLM:
    def __init__(self, result=None, error=None):
        self.result, self.error, self.calls = result, error, 0

    async def complete(self, system, user, *, json_mode=True, fast=False):
        self.calls += 1
        if self.error:
            raise LLMError(self.error)
        if "список вакансий" in system:
            return json.dumps({"items": [{"i": 0, "score": 7, "reason": "быстро"}]}), "fake"
        return json.dumps(self.result), "fake"


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, reply_markup=None, disable_notification=False):
        self.sent.append((chat_id, text))


PAGE = '<html><body><h1 data-qa="vacancy-title">Оператор</h1><div data-qa="vacancy-description">' \
       + "Отвечать клиентам в чате. " * 20 + "</div></body></html>"


@pytest.fixture
async def world(tmp_path, monkeypatch):
    import app.rater
    import app.vacancy

    async def public(url):
        return None

    monkeypatch.setattr(app.vacancy, "_check_public", public)
    monkeypatch.setattr(app.rater, "PAGE_PAUSE", 0)
    db = Database(str(tmp_path / "t.db"))
    await db.connect()
    for user in (1, 2):
        for key, value in {"name": "Аня", **REMOTE}.items():
            await db.set_profile_field(user, key, value)
        await db.set_onboarded(user)
    site = {"status": 200, "asked": []}

    def handler(request):
        site["asked"].append(str(request.url))
        return httpx.Response(site["status"], text=PAGE, headers={"content-type": "text/html"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def add(n, score, user=1, **kw):
        return await db.add_feed_item(user, 1, url=f"https://hh.ru/vacancy/{n}", title=f"Оператор {n}", company="Икс",
                                      region="Уфа", salary=None, score=score, reason=None if score is None else "ок",
                                      notified=False, remote=True, **kw)

    async def row(item_id):
        async with db.conn.execute("SELECT * FROM feed_items WHERE id = ?", (item_id,)) as cur:
            return await cur.fetchone()

    def rater(llm):
        return Rater(FakeBot(), db, llm, http, {1, 2})

    yield db, site, add, row, rater
    await db.close()
    await http.aclose()


async def test_rater_reads_scores_and_tells_once(world):
    db, site, add, row, make = world
    good, weak, other = await add(1, 7), await add(2, 3), await add(3, 7, user=2)
    rater = make(FakeLLM(answer(10, 9)))
    await rater.work(1)
    await rater.work(1)
    r = await row(good)
    assert (r["rating"], r["score"]) == ("full", 10) and json.loads(r["criteria"])[0]["title"] == "Должность"
    assert site["asked"] == ["https://hh.ru/vacancy/1"]  # the weak one is not worth a page, and pages are cached
    assert (await row(weak))["rating"] == "quick" and (await row(other))["rating"] == "quick"
    assert [chat for chat, _ in rater.bot.sent] == [1] and "10/10" in rater.bot.sent[0][1]


async def test_rater_ranks_what_the_poller_could_not(world):
    db, site, add, row, make = world
    item = await add(1, None)
    down = make(FakeLLM(error="quota"))
    await down.work(1)
    assert (await row(item))["score"] is None and down.bot.sent == []
    up = make(FakeLLM(answer(7, 7)))
    await up.work(1)
    assert (await row(item))["rating"] == "full" and up.bot.sent == []  # below 8: only in the app


async def test_refused_page_pauses_reading_and_warns_once(world):
    db, site, add, row, make = world
    items = [await add(n, 7) for n in range(3)]
    site["status"] = 403
    rater = make(FakeLLM(answer()))
    await rater.work(1)
    await rater.work(1)
    assert len(site["asked"]) == 1
    assert len(rater.bot.sent) == 1 and "не отдаёт" in rater.bot.sent[0][1]
    assert all([(await row(i))["tries"] == 0 for i in items])  # they wait, not dropped


async def test_daily_page_limit(world):
    db, site, add, row, make = world
    for n in range(PAGES_PER_DAY):
        await db.conn.execute("INSERT INTO feed_details (item_id, user_id, description) VALUES (?, 1, 'x')", (1000 + n,))
    await db.conn.commit()
    await add(1, 7)
    rater = make(FakeLLM(answer()))
    await rater.work(1)
    assert await pages_left(db, 1) == 0 and await pages_left(db, 2) == PAGES_PER_DAY
    assert site["asked"] == []


async def test_feed_starts_over_once_after_the_update(tmp_path):
    path = str(tmp_path / "t.db")
    db = Database(path)
    await db.connect()
    await db.set_profile_field(1, "name", "Аня")
    await db.set_profile_field(2, "name", "Без ленты")
    await db.add_feed_item(1, 1, url="u", title="t", company=None, region=None, salary=None, score=6, reason="",
                           notified=False)
    await db.conn.execute("PRAGMA user_version = 0")
    await db.close()
    db = Database(path)
    await db.connect()
    since = (await db.get_profile(1)).data["feed_since"]
    assert since and "feed_since" not in (await db.get_profile(2)).data
    await db.set_profile_field(1, "feed_since", "2000-01-01")
    await db.close()
    db = Database(path)
    await db.connect()
    assert (await db.get_profile(1)).data["feed_since"] == "2000-01-01"  # not again
    await db.close()
