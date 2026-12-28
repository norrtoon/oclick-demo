import json
import time

import httpx
import pytest

from app.db import Database
from app.letters import generate_letter, rewrite_letter
from app.llm import GeminiProvider, LLMChain, LLMError, OpenRouterProvider
from app.vacancy import VacancyError, fetch_vacancy

PROFILE = {
    "name": "Аня", "grammar": "«я работала»", "roles": "менеджер по продажам", "level": "1–3 года",
    "location": "Москва", "work_format": "Гибрид", "salary_min": 80000, "stop_words": "",
    "resume": "Анна Смирнова\nТел +7 000 345 67 89. Продажи B2B, 2 года, CRM Битрикс24, план 120%. Аня — лучшая.",
    "tone": "Деловой", "length": "Короткое (4–6 предложений)", "sample_letter": "", "extra": "",
}


class FakeProvider:
    def __init__(self, name, answer=None, error=None):
        self.name, self.answer, self.error = name, answer, error
        self.calls = []

    async def complete(self, system, user, *, json_mode):
        self.calls.append((system, user))
        if self.error:
            raise LLMError(self.error)
        return self.answer


# --- database -------------------------------------------------------------------------------


async def test_database_roundtrip(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    await db.connect()
    try:
        assert (await db.get_profile(1)).data == {}
        await db.set_profile_field(1, "name", "Аня")
        await db.set_onboarded(1)
        profile = await db.get_profile(1)
        assert profile.data == {"name": "Аня"} and profile.onboarded

        vid = await db.add_vacancy(1, url="https://hh.ru/vacancy/1", source="hh", title="T", company=None,
                                   salary=None, description="d")
        assert (await db.find_vacancy_by_url(1, "https://hh.ru/vacancy/1")).id == vid
        assert await db.get_vacancy(2, vid) is None  # someone else's vacancy stays hidden

        await db.set_fit(1, vid, 8, "ok", ["Excel"])
        await db.add_letter(vid, "first", "gemini")
        await db.add_letter(vid, "second", "gemini")
        assert await db.latest_letter(vid) == "second"
        await db.set_status(1, vid, "applied")
        row = await db.get_vacancy(1, vid)
        assert (row.status, row.fit_score, row.gaps) == ("applied", 8, ["Excel"])
        assert await db.status_counts(1) == {"applied": 1}
        with pytest.raises(ValueError):
            await db.set_status(1, vid, "bogus")
    finally:
        await db.close()


# --- letters --------------------------------------------------------------------------------


async def test_generate_letter_scrubs_and_signs():
    answer = json.dumps({"fit_score": 12, "fit_summary": "Подходит", "gaps": ["Английский"],
                         "letter": "Два года продаю B2B.\n\nС уважением,\n[Имя]"}, ensure_ascii=False)
    provider = FakeProvider("gemini", answer)
    result = await generate_letter(LLMChain([provider]), PROFILE, "Менеджер", "Икс", None, "Описание")
    assert result.letter == "Два года продаю B2B.\n\nС уважением,\nАня"
    assert (result.fit_score, result.gaps, result.provider) == (10, ["Английский"], "gemini")
    _, prompt = provider.calls[0]
    assert "345 67 89" not in prompt and "Аня" not in prompt and "Анна" not in prompt
    assert "Битрикс24" in prompt


async def test_chain_falls_back_and_plain_text_answer():
    bad = FakeProvider("gemini", error="429")
    good = FakeProvider("openrouter", "Просто текст письма без JSON.")
    result = await generate_letter(LLMChain([bad, good]), PROFILE, None, None, None, "Описание")
    assert result.provider == "openrouter"
    assert result.letter.startswith("Просто текст письма")
    assert result.fit_score is None


async def test_chain_all_fail():
    with pytest.raises(LLMError):
        await LLMChain([FakeProvider("a", error="x")]).complete("s", "u")
    with pytest.raises(LLMError):
        await LLMChain([]).complete("s", "u")


async def test_rewrite_sends_letter_without_signature():
    provider = FakeProvider("gemini", '{"letter": "Короче."}')
    result = await rewrite_letter(LLMChain([provider]), PROFILE, "T", None, None, "D",
                                  "Длинное письмо.\n\nС уважением,\nАня", "short")
    assert result.letter == "Короче.\n\nС уважением,\nАня"
    _, prompt = provider.calls[0]
    assert "Длинное письмо." in prompt and "Аня" not in prompt and "вдвое" in prompt


# --- HTTP providers (mocked transport) ------------------------------------------------------


async def test_gemini_provider_picks_model_and_skips_thoughts():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        assert request.headers["x-goog-api-key"] == "k"
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"models": [
                {"name": "models/gemini-3-flash", "supportedGenerationMethods": ["generateContent"]}]})
        body = json.loads(request.content)
        assert body["generationConfig"]["responseMimeType"] == "application/json"
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [
            {"text": "думаю...", "thought": True}, {"text": '{"letter": "ok"}'}]}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        text = await GeminiProvider(client, "k").complete("s", "u", json_mode=True)
    assert text == '{"letter": "ok"}'
    assert seen[-1].endswith("/models/gemini-3-flash:generateContent")


async def test_gemini_provider_http_error():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(429, text="quota"))) as c:
        with pytest.raises(LLMError):
            await GeminiProvider(c, "k", "gemini-3-flash").complete("s", "u", json_mode=True)


async def test_openrouter_tries_next_free_model():
    used = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [
                {"id": "google/gemma-x:free", "context_length": 1}, {"id": "qwen/q:free", "context_length": 1},
                {"id": "paid/model", "context_length": 9}]})
        model = json.loads(request.content)["model"]
        used.append(model)
        if model.startswith("google"):
            return httpx.Response(429, json={"error": {"message": "rate"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ответ"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        text = await OpenRouterProvider(client, "k").complete("s", "u", json_mode=True)
    assert text == "ответ"
    assert used == ["google/gemma-x:free", "qwen/q:free"]


def test_openrouter_rejects_paid_model():
    with pytest.raises(ValueError):
        OpenRouterProvider(httpx.AsyncClient(), "k", "openai/gpt-x")


# --- fetching -------------------------------------------------------------------------------


async def test_fetch_refuses_private_addresses():
    async with httpx.AsyncClient() as client:
        for url in ("http://127.0.0.1/", "http://localhost:8080/", "ftp://example.com/x"):
            with pytest.raises(VacancyError):
                await fetch_vacancy(client, url)


# --- wiring ---------------------------------------------------------------------------------


def test_dispatcher_builds():
    from app.main import build_dispatcher

    dp = build_dispatcher(Database(":memory:"), LLMChain([]), httpx.AsyncClient(), {1})
    assert {"message", "callback_query"} <= set(dp.resolve_used_update_types())


async def test_gemini_falls_back_to_next_model_when_busy():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"models": [
                {"name": f"models/{n}", "supportedGenerationMethods": ["generateContent"]}
                for n in ("gemini-3.8-flash", "gemini-3.5-flash", "gemini-3.8-flash-lite")]})
        model = request.url.path.rsplit("/", 1)[1].split(":")[0]
        calls.append(model)
        if model == "gemini-3.8-flash":
            return httpx.Response(503, json={"error": {"message": "high demand"}})
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "ok"}]}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = GeminiProvider(client, "k")
        assert await provider.models() == ["gemini-3.8-flash", "gemini-3.5-flash", "gemini-3.8-flash-lite"]
        assert await provider.complete("s", "u", json_mode=False) == "ok"
    assert calls == ["gemini-3.8-flash", "gemini-3.5-flash"]


async def test_busy_models_get_a_second_round_but_hard_errors_do_not():
    from app.llm import TransientLLMError, with_rounds

    attempts = []

    async def flaky(model):
        attempts.append(model)
        if len(attempts) < 3:
            raise TransientLLMError("busy")
        return "done"

    assert await with_rounds("x", ["a", "b"], flaky) == "done"
    assert attempts == ["a", "b", "a"]

    hard = []

    async def broken(model):
        hard.append(model)
        raise LLMError("bad key")

    with pytest.raises(LLMError):
        await with_rounds("x", ["a", "b"], broken)
    assert hard == ["a", "b"]


def test_quota_rest_and_lite_first_order():
    from app.llm import order_for, quota_rest

    assert quota_rest(429, '{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}') == 3600
    assert quota_rest(429, '{"retryDelay": "37s", "message": "exceeded your current quota"}') == 37
    assert quota_rest(429, "upstream rate-limited") == 60
    assert quota_rest(503, "high demand") == 0
    models = ["gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.8-flash-lite"]
    assert order_for(models, fast=True)[0] == "gemini-3.8-flash-lite"
    assert order_for(models, fast=False) == models
    many = ["f1", "f2", "f3", "f4", "a-lite"]
    assert order_for(many, fast=False) == ["f1", "f2", "a-lite", "f3", "f4"]
    soon = {"slow:f1": time.monotonic() + 60, "f2": time.monotonic() + 60}
    assert order_for(many, False, soon) == ["f3", "f4", "a-lite", "f1", "f2"]


async def test_exhausted_model_rests_and_is_skipped_next_time():
    from app.llm import TransientLLMError, with_rounds

    resting: dict[str, float] = {}
    calls = []

    async def call(model):
        calls.append(model)
        if model == "a":
            raise TransientLLMError("quota", rest=3600)
        return "ok"

    assert await with_rounds("x", ["a", "b"], call, resting=resting) == "ok"
    assert await with_rounds("x", ["a", "b"], call, resting=resting) == "ok"
    assert calls == ["a", "b", "b"]  # "a" is not asked again while it rests

    async def busy(model):
        raise TransientLLMError("quota", rest=3600)

    with pytest.raises(LLMError, match="resting"):
        await with_rounds("x", ["a", "b"], busy, resting=resting)


def test_pick_gemini_keeps_lite_models_when_many_full_ones():
    from app.llm import pick_gemini_models

    names = [f"gemini-3.{n}-flash" for n in range(9)] + ["gemini-3.8-flash-lite", "gemini-3.5-flash-lite"]
    picked = pick_gemini_models([{"name": f"models/{n}", "supportedGenerationMethods": ["generateContent"]}
                                 for n in names])
    assert picked[:4] == ["gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.6-flash", "gemini-3.5-flash"]
    assert picked[4:] == ["gemini-3.8-flash-lite", "gemini-3.5-flash-lite"]


async def test_silent_model_is_overtaken_and_left_out(monkeypatch):
    import asyncio

    import app.llm

    monkeypatch.setattr(app.llm, "HEDGE_AFTER", 0.02)
    resting: dict[str, float] = {}
    cancelled = []

    async def call(model):
        if model == "slow":
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.append(model)
                raise
        return model

    assert await app.llm.with_rounds("x", ["slow", "quick"], call, resting=resting) == "quick"
    await asyncio.sleep(0)
    assert cancelled == ["slow"] and "slow" not in resting
    cancelled.clear()
    assert await app.llm.with_rounds("x", ["slow", "quick"], call, resting=resting) == "quick"
    assert cancelled == []  # the slow one now goes last and was not even started


async def test_stiff_letter_gets_one_quick_pass():
    from app.letters import stiff_phrases

    stiff = "Меня заинтересовала вакансия. Отвечала в чатах, 60 обращений в день."
    assert stiff_phrases(stiff) == ["меня заинтересовала"]
    assert stiff_phrases("Два года отвечаю в чатах, 60 обращений в день. С Usedesk не работала.") == []

    class Script:
        name = "s"

        def __init__(self, *letters):
            self.letters, self.calls = list(letters), 0

        async def complete(self, system, user, *, json_mode, fast=False):
            self.calls += 1
            return json.dumps({"letter": self.letters.pop(0)}, ensure_ascii=False)

    good = "Два года отвечаю в чатах, 60 обращений в день. Могу созвониться завтра."
    llm = Script(stiff, good)
    result = await generate_letter(LLMChain([llm]), PROFILE, "T", None, None, "D")
    assert result.letter.startswith(good) and llm.calls == 2
    worse = Script(stiff, "Откликаюсь на вакансию, полностью соответствую, успешный опыт.")
    assert (await generate_letter(LLMChain([worse]), PROFILE, "T", None, None, "D")).letter.startswith(stiff)
    clean = Script(good)
    await generate_letter(LLMChain([clean]), PROFILE, "T", None, None, "D")
    assert clean.calls == 1
