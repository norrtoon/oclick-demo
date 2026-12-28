"""Public Finder Jobs MCP. Only role names, an optional city and public job IDs leave the app."""

from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from app.feeds import FeedError, FeedItem
from app.vacancy import MAX_DESCRIPTION, Vacancy, VacancyError

ENDPOINT = "https://mcp.finder.work/mcp"
PAGE = 20
INTERVAL = 1.6  # below the shared limit of 40 calls per minute
_next_call = 0.0


def clean_query(value: str) -> str:
    value = " ".join(value.split()).strip(' "«»')
    if not value or len(value) > 80 or re.search(r"@|https?:|www\.|\d{5}|(?:\D*\d){7}", value, re.I):
        return ""
    if not any(ch.isalpha() for ch in value):
        return ""
    return value


async def _call(http: httpx.AsyncClient, name: str, args: dict[str, Any]) -> dict[str, Any]:
    global _next_call
    while (delay := _next_call - time.monotonic()) > 0:
        await asyncio.sleep(delay)
    _next_call = time.monotonic() + INTERVAL
    try:
        response = await http.post(ENDPOINT, headers={"Accept": "application/json, text/event-stream"},
                                   json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                         "params": {"name": name, "arguments": args}}, timeout=12)
        if response.status_code == 429:
            _next_call = time.monotonic() + 60
        response.raise_for_status()
        body = response.text
        raw = next((line[5:] for line in body.splitlines() if line.startswith("data:")), body)
        result = json.loads(raw)["result"]
        if result.get("isError"):
            raise FeedError("Finder не смог обработать запрос.")
        data = result.get("structuredContent")
        if data is None:
            data = json.loads(result["content"][0]["text"])
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise FeedError("Finder временно недоступен.") from exc


def _text(value: Any, limit: int = 160) -> str | None:
    return (value.strip()[:limit] or None) if isinstance(value, str) else None


async def search(http: httpx.AsyncClient, query: str, profile: dict[str, Any], pages: int = 1) -> list[FeedItem]:
    role = clean_query(query)
    if not role:
        raise FeedError("Укажи название должности.")
    args = {"country": "ru", "query": role, "limit": PAGE}
    remote = profile.get("work_format") == "Удалёнка"
    city = clean_query(profile.get("location") or "")
    if city and not remote:
        args["city"] = city
    items: dict[str, FeedItem] = {}
    cutoff = datetime.now(UTC).date() - timedelta(days=30)
    for page in range(min(pages, 6)):
        data = await _call(http, "search_vacancies", {**args, "offset": page * PAGE})
        rows = data.get("results")
        if not isinstance(rows, list):
            raise FeedError("Finder не вернул список вакансий.")
        for row in rows:
            if not isinstance(row, dict) or row.get("active") is False:
                continue
            key, title = str(row.get("id")), _text(row.get("title"))
            if not re.fullmatch(r"[0-9]{1,15}", key) or not title:
                continue
            mode = row.get("workplace")
            if remote and mode in ("office", "onsite", "hybrid"):
                continue
            date = _text(row.get("posted_at"), 10)
            if date and date < cutoff.isoformat():
                continue
            salary = (_text(row.get("salary")) or "").replace("RUB", "₽") or None
            items[key] = FeedItem(url=f"https://finder.work/vacancies/{key}", title=title,
                                  company=_text(row.get("employer")), region=_text(row.get("city")), salary=salary,
                                  remote=mode == "remote", published=date, query=role,
                                  excerpt=_text(row.get("excerpt"), 350))
        if len(rows) < PAGE:
            break
    return list(items.values())


async def details(http: httpx.AsyncClient, key: int) -> Vacancy:
    try:
        row = await _call(http, "get_vacancy", {"id": key, "country": "ru"})
    except FeedError as exc:
        raise VacancyError(str(exc)) from exc
    if row.get("active") is False:
        raise VacancyError("Вакансия на Finder уже закрыта.", status=410)
    text = _text(row.get("description"), MAX_DESCRIPTION)
    if not text or str(row.get("id")) != str(key):
        raise VacancyError("Finder не вернул описание вакансии.")
    return Vacancy(description=text, url=f"https://finder.work/vacancies/{key}", source="finder",
                   title=_text(row.get("title")), company=_text(row.get("employer")), salary=_text(row.get("salary")))
