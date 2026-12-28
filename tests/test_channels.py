import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.channels import (
    channel_feed_url,
    channel_name_from_feed,
    fetch_channel,
    fetch_post,
    guess_title,
    is_fresh,
    parse_channel_html,
    parse_channel_ref,
    parse_post_ref,
)
from app.db import Database
from app.feeds import FeedError, FeedItem, build_rank_prompt, rank_items
from app.llm import LLMError
from app.poller import FeedPoller

NOW = datetime.now(UTC)
VACANCY = (
    "🔥 Менеджер по продажам B2B\n\nКомпания «Ромашка» ищет менеджера по продажам стройматериалов. "
    "Опыт от 1 года, CRM, холодные и тёплые звонки. Зарплата от 90 000 ₽, гибрид, Москва. "
    "Писать: @hr_romashka #вакансия #продажи"
)
AD = "Курс «Как найти работу мечты» со скидкой 50%! Успей купить до пятницы, осталось 10 мест. " * 3


def post_html(post_id: int, text: str, when: datetime, reply: str | None = None) -> str:
    reply_html = (f'<a class="tgme_widget_message_reply"><div class="tgme_widget_message_text js-message_reply_text">'
                  f"{reply}</div></a>") if reply else ""
    body = text.replace("\n", "<br/>")
    return (
        f'<div class="tgme_widget_message_wrap"><div class="tgme_widget_message" data-post="jobs_msk/{post_id}">'
        f'<div class="tgme_widget_message_bubble">{reply_html}'
        f'<div class="tgme_widget_message_text js-message_text" dir="auto">{body}</div>'
        f'<a class="tgme_widget_message_date" href="https://t.me/jobs_msk/{post_id}">'
        f'<time datetime="{when.isoformat()}">x</time></a></div></div></div>'
    )


def channel_html(posts: str) -> str:
    return (f'<html><head><meta property="og:title" content="Вакансии Москва"></head><body>'
            f'<div class="tgme_channel_info"></div>{posts}</body></html>')


CHANNEL = channel_html(
    post_html(10, VACANCY, NOW - timedelta(hours=2), reply="старый пост")
    + post_html(11, AD, NOW - timedelta(hours=1))
    + post_html(12, "Коротко: всем привет!", NOW)
    + post_html(9, VACANCY.replace("Ромашка", "Старая"), NOW - timedelta(days=30))
    + '<div class="tgme_widget_message" data-post="jobs_msk/13"><div class="tgme_widget_message_photo"></div></div>'
)


# --- references -----------------------------------------------------------------------------


@pytest.mark.parametrize("text,url,expected", [
    ("@jobs_msk", None, "jobs_msk"),
    ("  @jobs_msk  ", None, "jobs_msk"),
    ("https://t.me/jobs_msk", "https://t.me/jobs_msk", "jobs_msk"),
    ("t.me/s/jobs_msk", "https://t.me/s/jobs_msk", "jobs_msk"),
    ("https://telegram.me/jobs_msk", "https://telegram.me/jobs_msk", "jobs_msk"),
    ("https://t.me/jobs_msk/123", "https://t.me/jobs_msk/123", None),
    ("https://t.me/joinchat/abc", "https://t.me/joinchat/abc", None),
    ("https://t.me/+abcdef", "https://t.me/+abcdef", None),
    ("напиши @hr_romashka про вакансию", None, None),
    ("https://hh.ru/vacancy/1", "https://hh.ru/vacancy/1", None),
])
def test_parse_channel_ref(text, url, expected):
    assert parse_channel_ref(text, url) == expected


def test_parse_post_ref_and_urls():
    assert parse_post_ref("https://t.me/jobs_msk/123") == ("jobs_msk", 123)
    assert parse_post_ref("https://t.me/s/jobs_msk/123?single") == ("jobs_msk", 123)
    assert parse_post_ref("https://t.me/jobs_msk") is None
    assert parse_post_ref("https://t.me/c/123/45") is None
    assert channel_name_from_feed(channel_feed_url("jobs_msk")) == "jobs_msk"


# --- parsing --------------------------------------------------------------------------------


def test_parse_channel_html():
    title, items = parse_channel_html(CHANNEL, "jobs_msk")
    assert title == "Вакансии Москва"
    assert [i.url for i in items] == [f"https://t.me/jobs_msk/{n}" for n in (10, 11, 12, 9)]  # photo-only post skipped
    first = items[0]
    assert first.text.startswith("🔥 Менеджер по продажам B2B\n\nКомпания")
    assert "старый пост" not in first.text  # the quoted reply is not part of the post
    assert first.title == "Менеджер по продажам B2B"
    assert first.published


def test_guess_title_and_freshness():
    assert guess_title("#вакансия #продажи\n🚀🚀 Junior аналитик (удалённо)") == "Junior аналитик (удалённо)"
    assert guess_title("🚀🚀🚀") == "Пост из канала"
    old = FeedItem(url="u", title="t", published=(NOW - timedelta(days=20)).isoformat())
    assert not is_fresh(old)
    assert is_fresh(FeedItem(url="u", title="t", published=NOW.isoformat()))
    assert is_fresh(FeedItem(url="u", title="t"))


async def test_fetch_channel_handles_redirect_and_post_embed():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/s/private_one":
            return httpx.Response(302, headers={"location": "https://t.me/private_one"})
        if request.url.path == "/s/jobs_msk":
            return httpx.Response(200, text=CHANNEL)
        if request.url.path == "/jobs_msk/10":
            return httpx.Response(200, text=post_html(10, VACANCY, NOW))
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(FeedError):
            await fetch_channel(client, "private_one")
        title, items = await fetch_channel(client, "jobs_msk")
        assert len(items) == 4
        assert (await fetch_post(client, "jobs_msk", 10)).startswith("🔥 Менеджер")


# --- ranking with post text -----------------------------------------------------------------


class FakeLLM:
    def __init__(self, answer=None, error=None):
        self.answer, self.error, self.prompts = answer, error, []

    async def complete(self, system, user, *, json_mode=True, fast=False):
        self.prompts.append(user)
        if self.error:
            raise LLMError(self.error)
        return self.answer(user) if callable(self.answer) else self.answer, "fake"


async def test_rank_posts_takes_title_and_company_from_model():
    _, items = parse_channel_html(CHANNEL, "jobs_msk")
    items = items[:2]
    llm = FakeLLM(json.dumps({"items": [
        {"i": 0, "score": 8, "reason": "B2B продажи", "title": "Менеджер по продажам", "company": "Ромашка"},
        {"i": 1, "score": 1, "reason": "реклама курса", "title": "", "company": None},
    ]}, ensure_ascii=False))
    ranked = await rank_items(llm, {"roles": "менеджер"}, items)
    assert [(i.title, i.company, s) for i, s, _ in ranked] == [
        ("Менеджер по продажам", "Ромашка", 8), (items[1].title, None, 1)]
    assert "Пост из Telegram-канала" in llm.prompts[0] and "Ромашка" in llm.prompts[0]


def test_rank_prompt_uses_batches_of_five_for_posts():
    items = [FeedItem(url=f"u{i}", title="t", text="текст " * 400) for i in range(2)]
    prompt = build_rank_prompt({}, items)
    assert prompt.count("Пост из Telegram-канала") == 2
    assert len(prompt) < 6000  # each post is cut for the prompt


# --- poller with a channel ------------------------------------------------------------------


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, reply_markup=None, disable_notification=False):
        self.sent.append(text)


async def _poller(tmp_path, llm):
    db = Database(str(tmp_path / "t.db"))
    await db.connect()
    profile = {"name": "Аня", "roles": "менеджер", "resume": "продажи", "stop_words": ""}
    for key, value in profile.items():
        await db.set_profile_field(1, key, value)
    await db.set_onboarded(1)
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=CHANNEL)))
    poller = FeedPoller(FakeBot(), db, llm, http, {1}, 30, 6)
    await db.add_search(1, channel_feed_url("jobs_msk"), "@jobs_msk", "tg")
    return db, http, poller


async def test_poller_channel_sends_only_vacancies_and_keeps_text(tmp_path):
    def answer(prompt):
        # Only the fresh, long posts reach the model: the vacancy and the ad.
        assert prompt.count("Пост из Telegram-канала") == 2
        return json.dumps({"items": [{"i": 0, "score": 9, "reason": "профиль", "title": "Менеджер B2B",
                                      "company": "Ромашка"}, {"i": 1, "score": 1, "reason": "реклама"}]})

    db, http, poller = await _poller(tmp_path, FakeLLM(answer))
    search = (await db.list_searches(1))[0]
    assert await poller.check_search(search) == 1
    assert poller.bot.sent == []  # writing to the chat is the rater's job
    renamed = (await db.list_searches(1))[0]
    assert renamed.label == "Вакансии Москва (@jobs_msk)" and renamed.kind == "tg"

    async with db.conn.execute("SELECT id FROM feed_items WHERE score = 9") as cur:
        item_id = (await cur.fetchone())["id"]
    item = await db.get_feed_item(1, item_id)
    assert item.text.startswith("🔥 Менеджер") and item.company == "Ромашка"
    assert await poller.check_search(search) == 0  # all four posts are now known
    await db.close()
    await http.aclose()


async def test_poller_channel_waits_when_model_is_down(tmp_path):
    db, http, poller = await _poller(tmp_path, FakeLLM(error="down"))
    search = (await db.list_searches(1))[0]
    assert await poller.check_search(search) == 0
    assert poller.bot.sent == []
    # Everything is stored; the two candidates wait for the rater without a score, old/short ones are dropped.
    async with db.conn.execute("SELECT url, score, reason FROM feed_items ORDER BY url") as cur:
        rows = {r["url"].rsplit("/", 1)[1]: (r["score"], r["reason"]) for r in await cur.fetchall()}
    assert rows == {"9": (None, "старый или короткий пост"), "10": (None, None), "11": (None, None),
                    "12": (None, "старый или короткий пост")}
    await db.close()
    await http.aclose()


async def test_migration_adds_columns_to_old_database(tmp_path):
    import aiosqlite

    path = str(tmp_path / "old.db")
    async with aiosqlite.connect(path) as conn:
        await conn.executescript(
            "CREATE TABLE searches (id INTEGER PRIMARY KEY, user_id INTEGER, rss_url TEXT, label TEXT, "
            "errors INTEGER NOT NULL DEFAULT 0, last_checked TEXT, created_at TEXT, UNIQUE(user_id, rss_url));"
            "CREATE TABLE feed_items (id INTEGER PRIMARY KEY, user_id INTEGER, search_id INTEGER, url TEXT, "
            "title TEXT, company TEXT, region TEXT, salary TEXT, score INTEGER, reason TEXT, "
            "notified INTEGER NOT NULL DEFAULT 0, created_at TEXT, UNIQUE(user_id, url));"
            "INSERT INTO searches (user_id, rss_url, label) VALUES (1, 'https://hh.ru/search/vacancy/rss?x', 'old');"
        )
        await conn.commit()
    db = Database(path)
    await db.connect()
    assert (await db.list_searches(1))[0].kind == "hh"
    assert await db.add_feed_item(1, 1, url="u", title="t", company=None, region=None, salary=None, score=None,
                                  reason=None, notified=False, text="пост") is not None
    await db.close()
    db = Database(path)
    await db.connect()  # a second start leaves the migrated schema alone
    await db.close()
