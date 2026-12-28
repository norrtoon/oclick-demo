import asyncio
import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer

from app.db import Database
from app.llm import LLMChain
from app.web.server import build_app
from app.web.service import ensure_schema

TOKEN = "123456:TEST-token"
ME, OTHER, STRANGER = 111, 222, 333

PROFILE = {"name": "Аня Смирнова", "roles": "менеджер", "resume": "Продажи B2B, 2 года", "stop_words": "холодные звонки"}
VACANCY_TEXT = "Менеджер по продажам\n" + "Ищем менеджера для работы с B2B клиентами, холодные звонки. " * 5


def init_data(user_id: int, token: str = TOKEN, auth_date: int | None = None) -> str:
    fields = {
        "auth_date": str(auth_date or int(time.time())),
        "query_id": "AAH",
        "user": json.dumps({"id": user_id, "first_name": "Аня"}, ensure_ascii=False),
    }
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


class FakeLLM:
    name = "fake"

    def __init__(self):
        self.calls = 0
        self.prompts = []

    async def complete(self, system, user, *, json_mode, fast=False):
        self.calls += 1
        self.prompts.append(user)
        if "довести до ума" in system:  # letter chat
            if "?" in user.rsplit("НОВОЕ СООБЩЕНИЕ", 1)[1]:
                return json.dumps({"reply": "Потому что это главное требование.", "letter": None})
            facts = ["Английский на уровне B2"] if "английский" in user.rsplit("НОВОЕ СООБЩЕНИЕ", 1)[1] else []
            return json.dumps({"reply": "Добавил английский.", "letter": "Здравствуйте! Знаю английский на B2.",
                               "facts": facts})
        if "список вакансий" in system:  # feed ranking
            return json.dumps({"items": [{"i": 0, "score": 9, "reason": "то, что надо"}]})
        if "Ты оцениваешь" in system:
            mark = 10 if "Английский на уровне B2" in user else 7
            return json.dumps({"role": {"score": mark}, "experience": {"score": mark}, "summary": "Опыт продаж есть"
                               if mark == 7 else "Теперь всё сходится"})
        if "редактируешь" in system:
            return json.dumps({"letter": f"Переписанное письмо {self.calls}"})
        if "Английский на уровне B2" in user:
            return json.dumps({"fit_score": 9, "fit_summary": "Теперь всё сходится", "gaps": [], "letter": "Новое"})
        return json.dumps({"fit_score": 7, "fit_summary": "Опыт продаж есть", "gaps": ["Английский"],
                           "letter": "Здравствуйте! Мой опыт в B2B продажах…"})


class FakePoller:
    """Stands in for FeedPoller: records first checks; searches named "broken" fail like a dead feed."""

    def __init__(self):
        self.checked = []

    async def check_search(self, search, *, initial=False, notify=True):
        from app.feeds import FeedError

        self.checked.append((search.label, initial, notify))
        if "broken" in search.label:
            raise FeedError("dead")
        return 2


@pytest.fixture
async def env(tmp_path, monkeypatch):
    from app.web import searches

    async def fake_area(http, city):
        return ("1", "Москва") if city.lower() == "москва" else None

    monkeypatch.setattr(searches, "find_area", fake_area)
    db = Database(str(tmp_path / "t.db"))
    await db.connect()
    await ensure_schema(db)
    for key, value in PROFILE.items():
        await db.set_profile_field(ME, key, value)
    await db.set_onboarded(ME)
    http = httpx.AsyncClient()
    llm = FakeLLM()
    poller = FakePoller()
    app = build_app(db, LLMChain([llm]), http, TOKEN, {ME, OTHER}, min_score=6, poller=poller)
    client = TestClient(TestServer(app))
    await client.start_server()

    async def call(method, path, user=ME, **kwargs):
        headers = {"Authorization": "tma " + init_data(user)} if user else {}
        response = await client.request(method, path, headers=headers, **kwargs)
        return response.status, await response.json()

    try:
        call.llm = llm
        call.poller = poller
        call.app = app
        yield db, call, client
    finally:
        await client.close()
        await http.aclose()
        await db.close()


async def test_page_is_public_and_api_needs_telegram(env):
    db, call, client = env
    page = await client.get("/")
    assert page.status == 200 and "telegram-web-app.js" in await page.text()
    assert "Content-Security-Policy" in page.headers

    assert (await call("GET", "/api/summary", user=None))[0] == 401
    assert (await call("GET", "/api/summary", user=STRANGER))[0] == 403

    forged = await client.get("/api/summary", headers={"Authorization": "tma " + init_data(ME, token="999:other")})
    assert forged.status == 401
    old = await client.get("/api/summary", headers={"Authorization": "tma " + init_data(ME, auth_date=1_000_000)})
    assert old.status == 401


async def test_add_vacancy_write_and_rewrite_letter(env):
    db, call, _ = env
    status, added = await call("POST", "/api/vacancies", json={"text": VACANCY_TEXT})
    assert status == 200 and added["duplicate"] is False
    vid = added["id"]

    status, v = await call("POST", f"/api/vacancies/{vid}/letter", json={"action": "write"})
    assert status == 200
    assert v["fit_score"] == 7 and v["gaps"] == ["Английский"]
    assert v["letter"].endswith("С уважением,\nАня Смирнова")
    assert v["stop_words"] == ["холодные звонки"]

    status, v = await call("POST", f"/api/vacancies/{vid}/letter", json={"action": "short"})
    assert status == 200 and v["letter"].startswith("Переписанное письмо")
    assert v["fit_score"] == 7  # a rewrite keeps the score

    assert (await call("POST", f"/api/vacancies/{vid}/letter", json={"action": "bogus"}))[0] == 400

    status, summary = await call("GET", "/api/summary")
    assert summary["counts"]["new"] == 1 and summary["name"] == "Аня Смирнова"
    status, items = await call("GET", "/api/vacancies")
    assert [i["id"] for i in items] == [vid]


async def test_short_text_is_refused(env):
    _, call, _ = env
    status, body = await call("POST", "/api/vacancies", json={"text": "привет"})
    assert status == 422 and body["error"]
    assert (await call("POST", "/api/vacancies", json={"text": ""}))[0] == 400
    assert (await call("POST", "/api/vacancies", data="not json"))[0] == 400


async def test_known_link_is_a_duplicate(env):
    db, call, _ = env
    vid = await db.add_vacancy(ME, url="https://hh.ru/vacancy/42", source="hh", title="T", company=None,
                               salary=None, description="d")
    status, added = await call("POST", "/api/vacancies", json={"text": "https://spb.hh.ru/vacancy/42?from=x"})
    assert status == 200 and added == {"id": vid, "duplicate": True}


async def test_status_and_isolation_between_users(env):
    db, call, _ = env
    vid = await db.add_vacancy(ME, url=None, source="text", title="T", company=None, salary=None, description="d")

    status, v = await call("PATCH", f"/api/vacancies/{vid}", json={"status": "interview"})
    assert status == 200 and v["status"] == "interview"
    assert (await call("PATCH", f"/api/vacancies/{vid}", json={"status": "bogus"}))[0] == 400

    assert (await call("GET", f"/api/vacancies/{vid}", user=OTHER))[0] == 404
    assert (await call("PATCH", f"/api/vacancies/{vid}", user=OTHER, json={"status": "offer"}))[0] == 404
    assert (await call("GET", "/api/vacancies", user=OTHER))[1] == []
    assert (await db.get_vacancy(ME, vid)).status == "interview"


async def test_feed_hide_and_take(env):
    db, call, _ = env
    post = "Ищем менеджера по продажам в B2B. " * 12
    keep = await db.add_feed_item(ME, None, url="https://t.me/jobs/1", title="Менеджер по продажам", company="Школа",
                                  region=None, salary="100 000 ₽", score=8, reason="подходит", notified=True, text=post)
    weak = await db.add_feed_item(ME, None, url="https://hh.ru/vacancy/2", title="Курьер", company=None, region=None,
                                  salary="не указан", score=3, reason="мимо", notified=False)
    await db.add_feed_item(ME, None, url="https://hh.ru/vacancy/3", title="Отсеяна", company=None, region=None,
                           salary=None, score=None, reason="отсеяно фильтром", notified=False)

    status, feed = await call("GET", "/api/feed")
    assert feed["min_score"] == 6
    assert [f["id"] for f in feed["items"]] == [keep, weak]  # best first, prefiltered ones never shown
    assert feed["items"][1]["salary"] is None  # "не указан" is no salary

    status, detail = await call("GET", f"/api/feed/{keep}")
    assert status == 200 and "B2B" in detail["description"] and detail["vacancy_id"] is None

    assert (await call("POST", f"/api/feed/{weak}/hide"))[0] == 200
    assert (await call("POST", f"/api/feed/{weak}/hide", user=OTHER))[0] == 404
    assert (await call("GET", f"/api/feed/{keep}", user=OTHER))[0] == 404

    status, taken = await call("POST", f"/api/feed/{keep}/take")
    assert status == 200 and taken["duplicate"] is False
    v = await db.get_vacancy(ME, taken["id"])
    assert v.url == "https://t.me/jobs/1" and v.salary == "100 000 ₽" and "B2B" in v.description
    assert v.title == "Менеджер по продажам"  # the ranked title, not the post's first line

    assert (await call("GET", "/api/feed"))[1]["items"] == []  # hidden and taken items are gone
    assert (await call("POST", f"/api/feed/{keep}/take"))[1]["duplicate"] is True
    assert (await call("GET", f"/api/feed/{keep}"))[1]["vacancy_id"] == taken["id"]


async def test_feed_repeats_and_ranking(env):
    db, call, _ = env
    first = await db.add_feed_item(ME, None, url="https://hh.ru/vacancy/10", title="Менеджер", company="ЕЦТ",
                                   region=None, salary=None, score=None, reason=None, notified=True)
    again = await db.add_feed_item(ME, None, url="https://hh.ru/vacancy/11", title="Менеджер ", company="ецт",
                                   region=None, salary=None, score=None, reason=None, notified=True)
    items = (await call("GET", "/api/feed"))[1]["items"]
    assert [i["id"] for i in items] == [again]  # the same job twice is shown once
    assert items[0]["score"] is None

    status, ranked = await call("POST", "/api/feed/rank")
    assert status == 200 and ranked["scored"] == 1
    scores = {i["id"]: i["score"] for i in ranked["items"]}
    assert scores.get(again) == 9 or scores.get(first) == 9


async def test_feed_page_is_fetched_once(env, monkeypatch):
    db, call, _ = env
    from app.vacancy import Vacancy

    fetched = []

    async def fake_fetch(http, url):
        fetched.append(url)
        return Vacancy(description="Полное описание вакансии", url=url, source="hh", title="Менеджер", company="ЕЦТ",
                       salary="70 000 ₽")

    monkeypatch.setattr("app.rater.fetch_vacancy", fake_fetch)
    item = await db.add_feed_item(ME, None, url="https://hh.ru/vacancy/5", title="Менеджер", company=None,
                                  region=None, salary=None, score=7, reason="ок", notified=True)
    detail = (await call("GET", f"/api/feed/{item}"))[1]
    assert detail["description"] == "Полное описание вакансии" and detail["salary"] == "70 000 ₽"
    await call("GET", f"/api/feed/{item}")
    taken = (await call("POST", f"/api/feed/{item}/take"))[1]
    assert fetched == ["https://hh.ru/vacancy/5"]
    assert (await db.get_vacancy(ME, taken["id"])).company == "ЕЦТ"


async def test_letter_chat_edit_and_restore(env):
    db, call, _ = env
    vid = await db.add_vacancy(ME, url=None, source="text", title="Менеджер", company=None, salary=None,
                               description=VACANCY_TEXT)
    first = (await call("POST", f"/api/vacancies/{vid}/letter", json={"action": "write"}))[1]
    assert first["chat"] == []

    status, v = await call("POST", f"/api/vacancies/{vid}/chat", json={"message": "Добавь, что я знаю английский на B2"})
    assert status == 200
    assert v["letter"].startswith("Здравствуйте! Знаю английский") and v["letter"].endswith("Аня Смирнова")
    assert [(m["role"], m["text"]) for m in v["chat"]] == [
        ("user", "Добавь, что я знаю английский на B2"), ("assistant", "Добавил английский.")]
    assert v["chat"][1]["letter"] == v["letter"]

    # A question gets an answer and leaves the letter alone; the model sees the earlier turns.
    status, v2 = await call("POST", f"/api/vacancies/{vid}/chat", json={"message": "Почему ты начал с этого?"})
    assert v2["letter"] == v["letter"] and v2["chat"][-1]["letter"] is None
    assert "Добавил английский." in call.llm.prompts[-1]

    status, v3 = await call("POST", f"/api/vacancies/{vid}/chat", json={"quick": "short"})
    assert v3["chat"][-2]["text"] == "Сделай письмо короче"

    status, v4 = await call("PUT", f"/api/vacancies/{vid}/letter", json={"text": "Моё письмо"})
    assert v4["letter"] == "Моё письмо" and v4["chat"][-1]["role"] == "edit"

    status, v5 = await call("POST", f"/api/vacancies/{vid}/letter/restore", json={"letter_id": first["letter_id"]})
    assert v5["letter"] == first["letter"]

    assert (await call("POST", f"/api/vacancies/{vid}/chat", json={"message": "  "}))[0] == 400
    assert (await call("PUT", f"/api/vacancies/{vid}/letter", json={"text": ""}))[0] == 400
    assert (await call("POST", f"/api/vacancies/{vid}/letter/restore", json={"letter_id": "x"}))[0] == 400
    assert (await call("POST", f"/api/vacancies/{vid}/letter/restore", json={"letter_id": 99999}))[0] == 404
    assert (await call("POST", f"/api/vacancies/{vid}/chat", user=OTHER, json={"message": "hi"}))[0] == 404


async def test_facts_from_chat_go_to_profile_and_rescore(env):
    db, call, _ = env
    vid = await db.add_vacancy(ME, url=None, source="text", title="Менеджер", company=None, salary=None,
                               description=VACANCY_TEXT)
    await call("POST", f"/api/vacancies/{vid}/letter", json={"action": "write"})
    v = (await call("POST", f"/api/vacancies/{vid}/chat", json={"message": "Добавь, что я знаю английский на B2"}))[1]
    answer = v["chat"][-1]
    assert answer["facts"] == ["Английский на уровне B2"] and answer["facts_state"] == "pending"

    status, v = await call("POST", f"/api/vacancies/{vid}/chat/{answer['id']}/facts", json={"save": True})
    assert status == 200 and v["chat"][-1]["facts_state"] == "saved"
    assert (await db.get_profile(ME)).data["extra"] == "— Английский на уровне B2"
    await call("POST", f"/api/vacancies/{vid}/chat/{answer['id']}/facts", json={"save": True})
    assert (await db.get_profile(ME)).data["extra"] == "— Английский на уровне B2"  # not twice

    letter_before = v["letter"]
    status, v = await call("POST", f"/api/vacancies/{vid}/rescore")
    assert (v["fit_score"], v["gaps"]) == (10, [])  # the remembered fact reached the model
    assert v["letter"] == letter_before  # rescoring leaves the letter alone

    v = (await call("POST", f"/api/vacancies/{vid}/chat", json={"message": "Ещё раз: я знаю английский"}))[1]
    mid = v["chat"][-1]["id"]
    v = (await call("POST", f"/api/vacancies/{vid}/chat/{mid}/facts", json={"save": False}))[1]
    assert v["chat"][-1]["facts_state"] == "dismissed"
    assert (await call("POST", f"/api/vacancies/{vid}/chat/{mid}/facts", json={"save": "yes"}))[0] == 400
    assert (await call("POST", f"/api/vacancies/{vid}/chat/{mid}/facts", user=OTHER, json={"save": True}))[0] == 404


async def test_resume_can_be_added_from_the_app(env):
    db, call, _ = env
    await db.set_profile_field(ME, "resume", "")
    assert (await call("GET", "/api/summary"))[1]["has_resume"] is False
    status, body = await call("PUT", "/api/profile/resume", json={"text": "коротко"})
    assert status == 422 and "коротко" in body["error"]
    status, summary = await call("PUT", "/api/profile/resume", json={"text": "Опыт продаж B2B. " * 30})
    assert status == 200 and summary["has_resume"] is True


def test_letter_prompt_without_resume_forbids_inventing():
    from app.letters import build_letter_prompt

    prompt = build_letter_prompt({"name": "Аня"}, "Менеджер", None, None, "Описание")
    assert "Не придумывай опыт" in prompt
    assert "Не придумывай опыт" not in build_letter_prompt(PROFILE, "Менеджер", None, None, "Описание")


async def _settle(app):
    from app.web.server import SEARCHES

    await asyncio.gather(*list(app[SEARCHES].checks.tasks))


async def test_where_to_search_is_saved_to_the_profile(env):
    db, call, _ = env
    status, o = await call("PUT", "/api/profile/where", json={"location": "Москва", "work_format": "Гибрид",
                                                               "salary_min": "60к"})
    assert status == 200 and o["where"]["area"] == "Москва" and o["where"]["salary_min"] == 60000
    assert (await db.get_profile(ME)).data["work_format"] == "Гибрид"
    status, body = await call("PUT", "/api/profile/where", json={"salary_min": "много"})
    assert status == 422 and body["error"]
    status, body = await call("PUT", "/api/profile/where", json={"work_format": "Космос"})
    assert status == 422
    o = (await call("PUT", "/api/profile/where", json={"location": "Урюпинск"}))[1]
    assert o["where"]["area"] is None  # unknown to hh: the app warns that the search is Russia-wide


async def test_add_own_search_and_channel(env):
    db, call, _ = env
    status, o = await call("POST", "/api/searches", json={"text": "https://spb.hh.ru/search/vacancy?text=продажи&page=2"})
    assert status == 200 and o["added"] == 1
    status, o = await call("POST", "/api/searches", json={"text": "@rabota_go"})
    assert status == 200 and [s["kind"] for s in o["searches"]] == ["hh", "tg"]
    await _settle(call.app)
    assert call.poller.checked == [(o["searches"][0]["label"], True, False), ("@rabota_go", True, False)]

    assert (await call("POST", "/api/searches", json={"text": "@rabota_go"}))[0] == 422  # already there
    status, body = await call("POST", "/api/searches", json={"text": "просто текст"})
    assert status == 422 and "hh" in body["error"]
    assert (await call("POST", "/api/searches", json={}))[0] == 400

    sid = o["searches"][1]["id"]
    assert (await call("DELETE", f"/api/searches/{sid}", user=OTHER))[1]["searches"] == []
    o = (await call("DELETE", f"/api/searches/{sid}"))[1]
    assert [s["kind"] for s in o["searches"]] == ["hh"]


async def test_ready_made_sets(env):
    db, call, _ = env
    await call("PUT", "/api/profile/where", json={"location": "Москва", "work_format": "Офис"})
    o = (await call("GET", "/api/searches"))[1]
    assert [p["key"] for p in o["presets"]] == ["sales", "call", "support", "remote"]
    assert not any(p["added"] for p in o["presets"])

    status, o = await call("POST", "/api/searches", json={"presets": ["sales"]})
    assert status == 200 and o["added"] == 3  # an hh search for Moscow plus two channels
    hh = [s for s in o["searches"] if s["kind"] == "hh"][0]
    assert "area=1" in hh["url"] and hh["label"].endswith("Москва")
    await _settle(call.app)
    assert [c[0] for c in call.poller.checked][0] == hh["label"]  # hh first, then channels
    assert all(notify is False for _, _, notify in call.poller.checked)

    o = (await call("GET", "/api/searches"))[1]
    assert o["checking"] is False and o["found"] == 6
    assert next(p for p in o["presets"] if p["key"] == "sales")["added"] is True

    status, o = await call("POST", "/api/searches", json={"presets": ["all"]})
    assert o["added"] > 0 and len(o["searches"]) <= 15  # channels shared between sets are added once
    assert (await call("POST", "/api/searches", json={"presets": ["nope"]}))[0] == 400


async def test_failed_first_check_removes_the_search(env):
    db, call, _ = env
    await db.add_search(ME, "https://example.org/x", "seed")  # unrelated, stays
    from app.web.server import SEARCHES

    searches = call.app[SEARCHES]
    sid = await db.add_search(ME, "https://hh.ru/search/vacancy/rss?text=broken", "broken")
    searches._start_checks(ME, [sid])
    await _settle(call.app)
    o = (await call("GET", "/api/searches"))[1]
    assert o["failed"] == ["broken"] and [s["label"] for s in o["searches"]] == ["seed"]
    assert (await call("GET", "/api/searches"))[1]["failed"] == []  # reported once


async def test_suggested_query_needs_a_resume(env):
    db, call, _ = env
    await db.set_profile_field(ME, "resume", "")
    await db.set_profile_field(ME, "roles", "")
    assert (await call("GET", "/api/searches"))[1]["can_suggest"] is False
    status, body = await call("POST", "/api/searches/suggest")
    assert status == 422 and "резюме" in body["error"]
    status, o = await call("POST", "/api/searches", json={"query": '"менеджер по продажам"'})
    assert status == 200 and o["searches"][0]["label"] == '"менеджер по продажам"'


async def test_finder_and_stats(env):
    db, call, client = env
    assert (await call("GET", "/api/stats", user=None))[0] == 401
    assert (await call("POST", "/api/searches", json={"finder": "name@example.org"}))[0] == 422
    status, data = await call("POST", "/api/searches", json={"finder": "Оператор"})
    assert status == 200 and data["searches"][0]["kind"] == "finder"
    assert (await call("POST", "/api/searches", json={"finder": "оператор"}))[0] == 422
    assert not (await call("GET", "/api/searches", user=OTHER))[1]["searches"]
    assert len((await call("GET", "/api/stats"))[1]["sources"]) == 3
    assert (await call("DELETE", "/api/searches/" + str(data["searches"][0]["id"])))[0] == 200
