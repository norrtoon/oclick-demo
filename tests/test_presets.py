from urllib.parse import parse_qs, urlparse

import httpx

from app.bot.ui import OpenCB, UndoCB, status_done_keyboard
from app.feeds import is_hh_search_url, to_rss_url
from app.presets import PRESETS, find_area, get_preset, preset_search_url


def _params(url):
    return {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}


def test_presets_cover_sales_call_and_support():
    assert [p.key for p in PRESETS] == ["sales", "call", "support", "remote"]
    for preset in PRESETS:
        assert preset.channels and all(c.isascii() for c in preset.channels)
    assert get_preset("call").title.startswith("📞")
    assert get_preset("nope") is None


def test_preset_url_uses_city_salary_or_remote():
    preset = get_preset("support")
    url, label = preset_search_url(preset, {"work_format": "Офис", "salary_min": 60000}, ("1", "Москва"))
    params = _params(url)
    assert params["area"] == "1" and params["salary"] == "60000" and "оператор чата" in params["text"]
    assert label == "Поддержка (чаты и звонки), Москва"
    assert is_hh_search_url(url) and "rss" in to_rss_url(url)

    url, label = preset_search_url(preset, {"work_format": "Удалёнка"}, ("1", "Москва"))
    params = _params(url)
    assert params["work_format"] == "REMOTE" and "area" not in params and "salary" not in params
    assert label.endswith("удалённо")

    url, label = preset_search_url(get_preset("sales"), {}, None)
    assert "area" not in _params(url) and label == "Продажи"


async def test_find_area():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.hh.ru"
        if request.url.params["text"] == "Казань":
            return httpx.Response(200, json={"items": [{"id": "13551", "text": "Большая Казань"},
                                                       {"id": "88", "text": "Казань"}]})
        return httpx.Response(200, json={"items": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await find_area(client, "Казань") == ("88", "Казань")  # the exact name wins
        assert await find_area(client, "Нигдеград") is None
        assert await find_area(client, "") is None

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500))) as client:
        assert await find_area(client, "Казань") is None


def test_status_done_keyboard_offers_undo_and_all_statuses():
    rows = status_done_keyboard(7, "new").inline_keyboard
    undo, everything = rows[0][0], rows[1][0]
    assert "Отменить" in undo.text and "Новая" in undo.text
    assert UndoCB.unpack(undo.callback_data) == UndoCB(vid=7, status="new")
    assert OpenCB.unpack(everything.callback_data) == OpenCB(vid=7)
    assert len(status_done_keyboard(7, None).inline_keyboard) == 1


def test_remote_preset_is_remote_whatever_the_profile():
    url, label = preset_search_url(get_preset("remote"), {"work_format": "Офис", "salary_min": 50000}, ("1", "Москва"))
    params = _params(url)
    assert params["work_format"] == "REMOTE" and "area" not in params and params["salary"] == "50000"
    assert label == "Удалёнка"
    assert "оператор чата" in params["text"] and "менеджер по продажам" in params["text"]


def test_all_presets_fit_in_the_subscription_limit():
    from app.bot.search_handlers import MAX_SEARCHES

    channels = {c for p in PRESETS for c in p.channels}
    assert len(PRESETS) + len(channels) <= MAX_SEARCHES
