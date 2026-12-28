"""Ready-made subscriptions for common job families: an hh search built from the profile plus checked channels.

The channels were checked on 2026-11-24: public, posting every day, with vacancies of that family.
Dropped after the check: dead for a year or more (remote_ru, hh_vacancy_udalenka, workathomerus, jobmar,
antirabstvo, TelegaWork, vakanser), closed (distantsiya, Gwork_home, vsem_po_rabote), off-profile
(partnerkin_job — traffic arbitrage, evacuatejobs — relocation, jobs_start — freelance abroad).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx

from app.vacancy import USER_AGENT


@dataclass(frozen=True)
class Preset:
    key: str
    title: str
    query: str
    channels: tuple[str, ...]
    remote_only: bool = False


PRESETS: tuple[Preset, ...] = (
    Preset(
        "sales", "💼 Продажи",
        '("менеджер по продажам" OR "менеджер по работе с клиентами" OR "специалист по продажам" '
        'OR "менеджер по развитию" OR "аккаунт-менеджер") NOT (стажер OR директор OR руководитель)',
        ("rabota_go", "normrabota"),
    ),
    Preset(
        "call", "📞 Call-центр",
        '("оператор call-центра" OR "оператор колл-центра" OR "оператор контакт-центра" '
        'OR "специалист контакт-центра" OR "оператор call центра" OR телемаркетолог '
        'OR "менеджер по телефонным продажам")',
        ("normrabota", "onlinevakansii"),
    ),
    Preset(
        "support", "💬 Поддержка (чаты и звонки)",
        '("специалист поддержки" OR "специалист службы поддержки" OR "оператор чата" OR "оператор поддержки" '
        'OR "менеджер поддержки" OR "служба заботы" OR "специалист клиентской поддержки" OR "customer support")',
        ("ecareer", "onlinevakansii", "perezvonyu"),
    ),
    Preset(
        "remote", "🏠 Удалёнка",
        '("менеджер по продажам" OR "менеджер по работе с клиентами" OR "специалист по продажам" '
        'OR "оператор call-центра" OR "оператор колл-центра" OR "оператор контакт-центра" '
        'OR "менеджер по телефонным продажам" OR "специалист поддержки" OR "оператор чата" '
        'OR "оператор поддержки" OR "специалист клиентской поддержки") NOT (директор OR руководитель)',
        ("noexperience", "zapwork", "naudalenkebro", "vdhl_good", "onlinevakansii", "ecareer"),
        remote_only=True,
    ),
)

_BY_KEY = {p.key: p for p in PRESETS}


def get_preset(key: str) -> Preset | None:
    return _BY_KEY.get(key)


async def find_area(client: httpx.AsyncClient, city: str) -> tuple[str, str] | None:
    """hh region id and name for a city name, from hh's public region suggestions."""
    city = (city or "").strip()
    if len(city) < 2:
        return None
    try:
        response = await client.get(
            "https://api.hh.ru/suggests/areas", params={"text": city[:50]},
            headers={"User-Agent": USER_AGENT, "HH-User-Agent": "oclick/1.0"}, timeout=10,
        )
        items = response.json().get("items", []) if response.status_code == 200 else []
    except (httpx.HTTPError, ValueError):
        return None
    if not items:
        return None
    exact = next((i for i in items if str(i.get("text", "")).lower() == city.lower()), items[0])
    return str(exact["id"]), str(exact.get("text") or city)


def preset_search_url(preset: Preset, profile: dict[str, Any], area: tuple[str, str] | None) -> tuple[str, str]:
    """(hh search page URL, label) for this preset and the person's city, format and salary."""
    params: dict[str, str] = {"text": preset.query}
    where = ""
    if preset.remote_only or profile.get("work_format") == "Удалёнка":
        params["work_format"] = "REMOTE"
        where = "удалённо"
    elif area:
        params["area"] = area[0]
        where = area[1]
    if profile.get("salary_min"):
        params["salary"] = str(int(profile["salary_min"]))
    name = preset.title.split(" ", 1)[1]
    label = name if preset.remote_only else name + (f", {where}" if where else "")
    return "https://hh.ru/search/vacancy?" + urlencode(params), label
