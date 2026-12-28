import json
from datetime import datetime

import httpx
import pytest

from app.db import Database
from app.feeds import (
    FeedError,
    FeedItem,
    build_rank_prompt,
    is_hh_search_url,
    max_salary,
    parse_feed,
    prefilter,
    rank_items,
    search_label,
    search_page_url,
    to_rss_url,
)
from app.llm import LLMError
from app.poller import FeedPoller
from app.rater import MOSCOW, is_quiet_hours
from app.vacancy import canonical_url

RSS = """<?xml version='1.0' encoding='utf-8'?>
<rss version="2.0"><channel><title>HeadHunter Vacancy</title><link>https://hh.ru</link>
<description>HeadHunter Vacancy</description>
<item><pubDate>2026-11-24T19:13:57.712+03:00</pubDate><title>Менеджер по продажам (B2B)</title>
<link>https://hh.ru/vacancy/101</link><guid>https://hh.ru/vacancy/101</guid>
<description>&lt;p&gt;Вакансия компании: Ромашка&lt;/p&gt; &lt;p&gt;Создана: 24.11.2026&lt;/p&gt;
&lt;p&gt;Регион: Москва&lt;/p&gt; &lt;p&gt;Предполагаемый уровень месячного дохода: от 90 000 до 120 000 ₽&lt;/p&gt;</description></item>
<item><pubDate>2026-11-24T19:10:00.000+03:00</pubDate><title>Менеджер холодные звонки</title>
<link>https://hh.ru/vacancy/102?from=rss</link><guid>x</guid>
<description>&lt;p&gt;Вакансия компании: Колл-центр&lt;/p&gt; &lt;p&gt;Регион: Москва&lt;/p&gt;</description></item>
<item><pubDate>2026-11-24T19:00:00.000+03:00</pubDate><title>Стажёр в отдел продаж</title>
<link>https://hh.ru/vacancy/103</link><guid>y</guid>
<description>&lt;p&gt;Вакансия компании: Альфа&lt;/p&gt; &lt;p&gt;Регион: Москва&lt;/p&gt;
&lt;p&gt;Предполагаемый уровень месячного дохода: до 40 000 ₽&lt;/p&gt;</description></item>
<item><title>Аккаунт-менеджер</title><link>https://hh.ru/vacancy/104</link>
<description>&lt;p&gt;Вакансия компании: Бета&lt;/p&gt;</description></item>
</channel></rss>"""

PROFILE = {
    "name": "Аня", "roles": "менеджер по продажам", "level": "1–3 года", "location": "Москва",
    "work_format": "Гибрид", "salary_min": 70000, "stop_words": "холодные звонки",
    "resume": "Продажи B2B, 2 года.", "tone": "Деловой", "length": "Короткое", "grammar": "«я работала»",
    "sample_letter": "", "extra": "",
}


# --- URLs -----------------------------------------------------------------------------------


def test_search_url_detection_and_rss():
    page = "https://spb.hh.ru/search/vacancy?text=%D0%BF%D1%80%D0%BE%D0%B4%D0%B0%D0%B6%D0%B8&area=2&salary=80000&page=3&hhtmFrom=main&order_by=relevance"
    assert is_hh_search_url(page)
    assert not is_hh_search_url("https://hh.ru/vacancy/123")
    assert not is_hh_search_url("https://example.com/search/vacancy?text=x")
    rss = to_rss_url(page)
    assert rss.startswith("https://hh.ru/search/vacancy/rss?")
    assert "page=" not in rss and "hhtmFrom" not in rss and "relevance" not in rss
    assert "area=2" in rss and "salary=80000" in rss and rss.endswith("order_by=publication_time")
    assert search_label(page) == "продажи, от 80000 ₽"
    assert search_page_url(rss).startswith("https://hh.ru/search/vacancy?")
    with pytest.raises(FeedError):
        to_rss_url("https://hh.ru/vacancy/1")


def test_canonical_url():
    assert canonical_url("https://spb.hh.ru/vacancy/555?query=x") == "https://hh.ru/vacancy/555"
    assert canonical_url("https://example.com/job/1") == "https://example.com/job/1"


# --- parsing and filtering ------------------------------------------------------------------


def test_parse_feed():
    items = parse_feed(RSS)
    assert len(items) == 4
    first = items[0]
    assert (first.url, first.title, first.company, first.region) == (
        "https://hh.ru/vacancy/101", "Менеджер по продажам (B2B)", "Ромашка", "Москва")
    assert first.salary == "от 90 000 до 120 000 ₽"
    assert items[1].url == "https://hh.ru/vacancy/102"
    assert items[3].salary is None and items[3].region is None


def test_parse_feed_rejects_junk():
    with pytest.raises(FeedError):
        parse_feed("<html>not rss</html>")
    with pytest.raises(FeedError):
        parse_feed("garbage")
    bomb = '<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;">]><rss>&b;</rss>'
    with pytest.raises(FeedError):
        parse_feed(bomb)


@pytest.mark.parametrize("salary,expected", [
    ("от 90 000 до 120 000 ₽", 120000), ("до 40 000 ₽", 40000), ("от 1 500 $", None), (None, None),
])
def test_max_salary(salary, expected):
    assert max_salary(salary) == expected


def test_prefilter_drops_stop_words_and_low_salary():
    kept = prefilter(parse_feed(RSS), PROFILE)
    assert [i.url.rsplit("/", 1)[1] for i in kept] == ["101", "104"]


# --- ranking --------------------------------------------------------------------------------


class FakeLLM:
    def __init__(self, answer=None, error=None):
        self.answer, self.error, self.prompts = answer, error, []
        self.providers = [object()]

    async def complete(self, system, user, *, json_mode=True, fast=False):
        self.prompts.append(user)
        if self.error:
            raise LLMError(self.error)
        return self.answer(user) if callable(self.answer) else self.answer, "fake"


async def test_rank_items_batches_and_tolerates_gaps():
    items = [FeedItem(url=f"https://hh.ru/vacancy/{n}", title=f"Вакансия {n}") for n in range(12)]

    def answer(prompt):
        count = prompt.count("Вакансия ")
        return json.dumps({"items": [{"i": i, "score": 15 if i == 0 else 5, "reason": "ок"}
                                     for i in range(count) if i != 1]})

    llm = FakeLLM(answer)
    ranked = await rank_items(llm, PROFILE, items)
    assert len(llm.prompts) == 2  # 10 + 2
    assert ranked[0][1] == 10  # clamped
    assert ranked[1][1] is None  # the model skipped it
    assert "Аня" not in llm.prompts[0]


def test_quiet_hours():
    assert is_quiet_hours(datetime(2026, 11, 24, 23, 30, tzinfo=MOSCOW))
    assert is_quiet_hours(datetime(2026, 11, 24, 7, 59, tzinfo=MOSCOW))
    assert not is_quiet_hours(datetime(2026, 11, 24, 12, 0, tzinfo=MOSCOW))


# --- the poller end to end ------------------------------------------------------------------


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, reply_markup=None, disable_notification=False):
        self.sent.append((chat_id, text))


async def _setup(tmp_path, rss_status=200):
    db = Database(str(tmp_path / "t.db"))
    await db.connect()
    for key, value in PROFILE.items():
        await db.set_profile_field(1, key, value)
    await db.set_onboarded(1)
    transport = httpx.MockTransport(lambda r: httpx.Response(rss_status, text=RSS))
    return db, httpx.AsyncClient(transport=transport)


async def test_poller_stores_new_items_once(tmp_path):
    db, http = await _setup(tmp_path)
    bot = FakeBot()
    llm = FakeLLM(lambda p: json.dumps({"items": [{"i": 0, "score": 8, "reason": "профиль"},
                                                  {"i": 1, "score": 4, "reason": "не то"}]}))
    poller = FeedPoller(bot, db, llm, http, {1}, 30, 6)
    sid = await db.add_search(1, "https://hh.ru/search/vacancy/rss?text=x", "x")
    search = (await db.list_searches(1))[0]
    assert search.id == sid

    assert await poller.check_search(search) == 1
    assert bot.sent == []  # the rater reads the vacancy in full and writes about the best
    assert "Ромашка" not in llm.prompts[0] or "Колл-центр" not in llm.prompts[0]  # filtered before ranking

    assert await poller.check_search(search) == 0  # nothing new the second time
    assert await db.known_urls(1, ["https://hh.ru/vacancy/103"]) == {"https://hh.ru/vacancy/103"}
    await db.close()
    await http.aclose()


async def test_poller_without_model_leaves_items_for_the_rater(tmp_path):
    db, http = await _setup(tmp_path)
    bot = FakeBot()
    poller = FeedPoller(bot, db, FakeLLM(error="down"), http, {1}, 30, 6)
    await db.add_search(1, "https://hh.ru/search/vacancy/rss?text=x", "x")
    assert await poller.check_search((await db.list_searches(1))[0]) == 0
    async with db.conn.execute("SELECT COUNT(*) AS n FROM feed_items WHERE score IS NULL AND reason IS NULL") as cur:
        assert (await cur.fetchone())["n"] == 2  # the two that passed the filter
    await db.close()
    await http.aclose()


async def test_poller_warns_after_repeated_failures(tmp_path):
    db, http = await _setup(tmp_path, rss_status=503)
    bot = FakeBot()
    poller = FeedPoller(bot, db, FakeLLM("{}"), http, {1}, 30, 6)
    await db.add_search(1, "https://hh.ru/search/vacancy/rss?text=x", "x")
    search = (await db.list_searches(1))[0]
    for _ in range(3):
        assert await poller.check_search(search) == 0
    assert len(bot.sent) == 1 and "не отвечает" in bot.sent[0][1]
    with pytest.raises(FeedError):
        await poller.check_search(search, initial=True)
    await db.close()
    await http.aclose()


async def test_search_dedup_and_delete(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    await db.connect()
    assert await db.add_search(1, "u", "l") is not None
    assert await db.add_search(1, "u", "l") is None
    sid = (await db.list_searches(1))[0].id
    await db.delete_search(2, sid)  # someone else cannot delete it
    assert len(await db.list_searches(1)) == 1
    await db.delete_search(1, sid)
    assert await db.list_searches(1) == []
    await db.close()


def test_rank_prompt_without_resume_says_so_and_keeps_newest_facts():
    from app.feeds import NO_RESUME_RANK

    items = [FeedItem(url="u", title="Оператор чата")]
    prompt = build_rank_prompt({"roles": "поддержка", "extra": "старое " * 200 + "— готова работать по ночам"}, items)
    assert NO_RESUME_RANK in prompt and "РЕЗЮМЕ\n<<<" not in prompt
    assert "готова работать по ночам" in prompt
    with_resume = build_rank_prompt({"resume": "Оператор поддержки 2 года"}, items)
    assert "Оператор поддержки 2 года" in with_resume and NO_RESUME_RANK not in with_resume


async def test_poller_can_check_without_messages(tmp_path):
    db, http = await _setup(tmp_path)
    bot = FakeBot()
    llm = FakeLLM(lambda p: json.dumps({"items": [{"i": 0, "score": 8, "reason": "профиль"}]}))
    poller = FeedPoller(bot, db, llm, http, {1}, 30, 6)
    await db.add_search(1, "https://hh.ru/search/vacancy/rss?text=x", "x")
    found = await poller.check_search((await db.list_searches(1))[0], initial=True, notify=False)
    assert found == 1 and bot.sent == []  # the Mini App shows it in its feed instead
    assert await db.known_urls(1, ["https://hh.ru/vacancy/101"])
    await db.close()
    await http.aclose()
