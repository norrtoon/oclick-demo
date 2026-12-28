"""Public Telegram channels as a vacancy source, read through their web preview at t.me/s/<name>.

The preview shows the latest ~20 posts with their full text and date. Channels that turned the
preview off, private channels and bots redirect to t.me/<name> instead.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from app.feeds import FeedError, FeedItem
from app.resume import normalize
from app.vacancy import USER_AGENT

_NAME = r"[A-Za-z][A-Za-z0-9_]{3,31}"
_RESERVED = {"s", "c", "joinchat", "addstickers", "addemoji", "share", "proxy", "socks", "iv", "login", "setlanguage",
             "addlist", "boost", "contact", "invoice", "confirmphone"}
_AT_NAME = re.compile(rf"^\s*@({_NAME})\s*$")
MAX_POST_AGE = timedelta(days=14)
MIN_POST_CHARS = 150
POST_TEXT_LIMIT = 6000


def _tme_path(url: str) -> list[str] | None:
    parsed = urlparse(url if "://" in url else "https://" + url)
    host = (parsed.hostname or "").lower()
    if host not in ("t.me", "telegram.me", "www.t.me"):
        return None
    return [p for p in parsed.path.split("/") if p]


def parse_channel_ref(text: str, url: str | None) -> str | None:
    """'@jobs', 't.me/jobs', 't.me/s/jobs' -> 'jobs'. A link to one post is not a channel ref."""
    match = _AT_NAME.match(text or "")
    if match:
        return match.group(1)
    if not url:
        return None
    parts = _tme_path(url)
    if not parts:
        return None
    if parts[0] == "s" and len(parts) == 2:
        parts = parts[1:]
    if len(parts) == 1 and re.fullmatch(_NAME, parts[0]) and parts[0].lower() not in _RESERVED:
        return parts[0]
    return None


def parse_post_ref(url: str | None) -> tuple[str, int] | None:
    """'t.me/jobs/123' or 't.me/s/jobs/123' -> ('jobs', 123)."""
    if not url:
        return None
    parts = _tme_path(url)
    if not parts:
        return None
    if parts[0] == "s":
        parts = parts[1:]
    if len(parts) == 2 and re.fullmatch(_NAME, parts[0]) and parts[0].lower() not in _RESERVED and parts[1].isdigit():
        return parts[0], int(parts[1])
    return None


def channel_feed_url(name: str) -> str:
    return f"https://t.me/s/{name}"


def channel_name_from_feed(feed_url: str) -> str:
    return feed_url.rstrip("/").rsplit("/", 1)[-1]


def _post_text(node) -> str:
    for br in node.find_all("br"):
        br.replace_with("\n")
    return normalize(node.get_text())[:POST_TEXT_LIMIT]


def guess_title(text: str) -> str:
    """The first line that reads like words: emoji, hashtags and markers stripped."""
    for line in text.splitlines():
        line = re.sub(r"#\w+", "", line)
        line = re.sub(r"[^\w\s,.()/«»\"'+&–—-]", "", line).strip(" -–—:|")
        if len(line) >= 4:
            return line[:100]
    return "Пост из канала"


def parse_channel_html(html: str, name: str) -> tuple[str | None, list[FeedItem]]:
    soup = BeautifulSoup(html, "lxml")
    og = soup.find("meta", property="og:title")
    title = og.get("content").strip() if og and og.get("content") else None
    items = []
    for message in soup.select(".tgme_widget_message[data-post]"):
        post = message.get("data-post", "")
        post_id = post.rsplit("/", 1)[-1]
        text_node = message.select_one(".tgme_widget_message_text.js-message_text")
        if not post_id.isdigit() or text_node is None:
            continue
        text = _post_text(text_node)
        time_node = message.select_one(".tgme_widget_message_date time[datetime]")
        items.append(FeedItem(
            url=f"https://t.me/{name}/{post_id}",
            title=guess_title(text),
            published=time_node.get("datetime") if time_node else None,
            text=text,
        ))
    return title, items


def is_fresh(item: FeedItem, now: datetime | None = None) -> bool:
    if not item.published:
        return True
    try:
        published = datetime.fromisoformat(item.published)
    except ValueError:
        return True
    if published.tzinfo is None:
        published = published.replace(tzinfo=UTC)
    return (now or datetime.now(UTC)) - published <= MAX_POST_AGE


def looks_like_post_worth_ranking(item: FeedItem) -> bool:
    return bool(item.text) and len(item.text) >= MIN_POST_CHARS and is_fresh(item)


async def _get(client: httpx.AsyncClient, url: str) -> httpx.Response:
    try:
        return await client.get(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "ru-RU,ru;q=0.9"},
                                timeout=20, follow_redirects=False)
    except httpx.HTTPError as exc:
        raise FeedError(f"t.me did not answer: {exc!r}") from exc


async def fetch_channel(client: httpx.AsyncClient, name: str) -> tuple[str | None, list[FeedItem]]:
    response = await _get(client, channel_feed_url(name))
    if response.is_redirect:
        raise FeedError("the channel is private, has no web preview or does not exist")
    if response.status_code != 200:
        raise FeedError(f"t.me answered HTTP {response.status_code}")
    title, items = parse_channel_html(response.text, name)
    if not items and "tgme_channel_info" not in response.text:
        raise FeedError("no channel at this address")
    return title, items


async def fetch_post(client: httpx.AsyncClient, name: str, post_id: int) -> str:
    response = await _get(client, f"https://t.me/{name}/{post_id}?embed=1&mode=tme")
    if response.status_code != 200:
        raise FeedError(f"t.me answered HTTP {response.status_code}")
    node = BeautifulSoup(response.text, "lxml").select_one(".tgme_widget_message_text.js-message_text")
    if node is None:
        raise FeedError("the post has no text")
    return _post_text(node)
