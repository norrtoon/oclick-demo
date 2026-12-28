"""Language models: Gemini first, free OpenRouter models as the fallback.

Both are called over plain HTTPS with httpx, so the bot depends on no vendor SDK.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

import httpx

log = logging.getLogger(__name__)

MODEL_LIST_TTL = 6 * 3600
REQUEST_TIMEOUT = 90


class LLMError(Exception):
    pass


class TransientLLMError(LLMError):
    """Overloaded, rate-limited or timed out: worth another model or a second try.

    rest: seconds to leave this model alone (an exhausted quota), 0 to try it again at once.
    """

    def __init__(self, message: str, rest: float = 0) -> None:
        super().__init__(message)
        self.rest = rest


TRANSIENT_STATUSES = {408, 429, 500, 502, 503, 504}
RETRY_PAUSE = 4.0
HEDGE_AFTER = 8.0  # seconds of silence before the next model is started beside the first
SLOW_REST = 2 * 3600.0  # how long a model that lost the race by silence is asked last
GONE_REST = 24 * 3600.0


async def _hedged(name: str, models: list[str], call: Callable[[str], Awaitable[str]],
                  resting: dict[str, float], errors: list[str]) -> tuple[str | None, bool]:
    """One round: (answer or None, were all failures transient).

    The first model gets HEDGE_AFTER seconds alone. If it is still silent the next one starts beside it, and the
    first answer wins: free models can sit in a queue for a minute while a neighbour answers in seconds. A failure
    starts the next model at once.
    """
    waiting = list(models)
    running: dict[asyncio.Task[str], tuple[str, float]] = {}
    transient_only = True
    try:
        while waiting or running:
            if waiting:
                model = waiting.pop(0)
                running[asyncio.ensure_future(call(model))] = (model, time.monotonic())
            done, _ = await asyncio.wait(running, timeout=HEDGE_AFTER if waiting else None,
                                         return_when=asyncio.FIRST_COMPLETED)
            answer = None
            for task in done:
                model, started = running.pop(task)
                try:
                    answer = task.result()
                    log.info("%s %s answered in %.1fs", name, model, time.monotonic() - started)
                except TransientLLMError as exc:
                    errors.append(str(exc))
                    if exc.rest:
                        resting[model] = time.monotonic() + exc.rest
                        log.info("%s %s rests for %.0f min", name, model, exc.rest / 60)
                except LLMError as exc:
                    errors.append(str(exc))
                    transient_only = False
            if answer is not None:
                # Whoever was still silent goes last for a while, so the next call starts with a quick model.
                for model, started in running.values():
                    if time.monotonic() - started >= HEDGE_AFTER:
                        resting[f"slow:{model}"] = time.monotonic() + SLOW_REST
                return answer, True
        return None, transient_only
    finally:
        for task in running:
            task.cancel()


async def with_rounds(name: str, models: list[str], call: Callable[[str], Awaitable[str]], rounds: int = 2,
                      resting: dict[str, float] | None = None) -> str:
    """Try the models (see _hedged); if every failure was transient, pause and go round once more.

    Models whose quota ran out are put to rest in `resting` (model -> monotonic time) and skipped.
    """
    resting = resting if resting is not None else {}
    errors: list[str] = []
    for round_no in range(rounds):
        now = time.monotonic()
        awake = [m for m in models if resting.get(m, 0) <= now]
        awake.sort(key=lambda m: resting.get(f"slow:{m}", 0) > now)  # recently slow ones last, still usable
        if not awake:
            errors.append(f"{name}: every model is resting after an exhausted quota")
            break
        answer, transient_only = await _hedged(name, awake, call, resting, errors)
        if answer is not None:
            return answer
        if not transient_only or round_no == rounds - 1:
            break
        log.info("%s: all models busy, retrying in %.0fs", name, RETRY_PAUSE)
        await asyncio.sleep(RETRY_PAUSE)
    raise LLMError("; ".join(errors[-len(models):]))


def quota_rest(status: int, body: str) -> float:
    """How long to leave a model alone after a 429. Daily quotas get an hour, others their retry delay."""
    if status != 429:
        return 0
    if "PerDay" in body or "per day" in body.lower():
        return 3600
    match = re.search(r'"retryDelay":\s*"(\d+(?:\.\d+)?)s"', body)
    if match:
        return min(max(float(match.group(1)), 30), 3600)
    return 600 if "quota" in body.lower() else 60


class Provider(Protocol):
    name: str

    async def complete(self, system: str, user: str, *, json_mode: bool, fast: bool = False) -> str: ...


# --- Gemini ---------------------------------------------------------------------------------

GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
_GEMINI_SKIP = ("image", "tts", "live", "audio", "embedding", "robotics", "computer", "exp", "thinking")


def pick_gemini_models(models: list[dict[str, Any]], limit: int = 7) -> list[str]:
    """Flash models, best first: stable before preview, full before lite, newer before older."""
    candidates = []
    for model in models:
        name = str(model.get("name", "")).removeprefix("models/")
        if "generateContent" not in model.get("supportedGenerationMethods", []):
            continue
        match = re.match(r"gemini-(\d+(?:\.\d+)*)-flash", name)
        if not match or any(word in name for word in _GEMINI_SKIP):
            continue
        version = tuple(int(x) for x in match.group(1).split("."))
        candidates.append(("lite" not in name, "preview" not in name, version, -len(name), name))
    candidates.sort(reverse=True)
    full = [c[-1] for c in candidates if c[0]]
    lite = [c[-1] for c in candidates if not c[0]]
    # Keep some lite models even when there are many full ones: ranking runs on them (see order_for).
    return (full[: max(1, limit - 3)] + lite[:3])[:limit] if lite else full[:limit]


def order_for(models: list[str], fast: bool, resting: dict[str, float] | None = None) -> list[str]:
    """Scoring runs on lite models only, letters start with full ones. Free quotas are per model, and a background
    score can wait for the next quota, so it must not eat the models a person's letter needs."""
    now, resting = time.monotonic(), resting or {}
    lite = [m for m in models if "lite" in m]
    if fast:
        return lite or models
    # Two full models that were not slow lately, then the lite ones as a safety net, then the rest.
    full = sorted((m for m in models if "lite" not in m),
                  key=lambda m: resting.get(m, 0) > now or resting.get(f"slow:{m}", 0) > now)
    return [*full[:2], *lite, *full[2:]]


def pick_gemini_model(models: list[dict[str, Any]]) -> str | None:
    picked = pick_gemini_models(models, limit=1)
    return picked[0] if picked else None


class GeminiProvider:
    name = "gemini"

    def __init__(self, client: httpx.AsyncClient, api_key: str, model: str = "") -> None:
        self.client = client
        self.api_key = api_key
        self.fixed_model = model
        self._models: list[str] = []
        self._models_at = 0.0
        self._resting: dict[str, float] = {}

    async def models(self) -> list[str]:
        if self.fixed_model:
            return [self.fixed_model]
        if self._models and time.monotonic() - self._models_at < MODEL_LIST_TTL:
            return self._models
        listed: list[dict[str, Any]] = []
        page_token = ""
        for _ in range(10):
            params: dict[str, Any] = {"pageSize": 1000}
            if page_token:
                params["pageToken"] = page_token
            data = await self._get("/models", params)
            listed.extend(data.get("models", []))
            page_token = data.get("nextPageToken", "")
            if not page_token:
                break
        picked = pick_gemini_models(listed)
        if not picked:
            raise LLMError("gemini: no flash model available for this key")
        if picked != self._models:
            log.info("gemini models: %s", ", ".join(picked))
        self._models, self._models_at = picked, time.monotonic()
        return picked

    async def model(self) -> str:
        return (await self.models())[0]

    async def _get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        try:
            response = await self.client.get(
                GEMINI_BASE + path, params=params, headers={"x-goog-api-key": self.api_key}, timeout=30
            )
        except httpx.HTTPError as exc:
            raise LLMError(f"gemini: {exc!r}") from exc
        if response.status_code != 200:
            raise LLMError(f"gemini: HTTP {response.status_code}: {response.text[:300]}")
        return response.json()

    async def complete(self, system: str, user: str, *, json_mode: bool, fast: bool = False) -> str:
        models = order_for(await self.models(), fast, self._resting)
        return await with_rounds("gemini", models, lambda m: self._complete(m, system, user, json_mode, fast),
                                 resting=self._resting)

    async def _complete(self, model: str, system: str, user: str, json_mode: bool, fast: bool = False) -> str:
        # Scoring (fast) must give the same vacancy the same marks; letters need some freedom.
        config: dict[str, Any] = {"temperature": 0.1 if fast else 0.7, "maxOutputTokens": 8192}
        if not model.startswith("gemini-2"):
            config["thinkingConfig"] = {"thinkingLevel": "low"}
        if json_mode:
            config["responseMimeType"] = "application/json"
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": config,
        }
        try:
            response = await self.client.post(
                f"{GEMINI_BASE}/models/{model}:generateContent",
                json=body,
                headers={"x-goog-api-key": self.api_key},
                timeout=REQUEST_TIMEOUT,
            )
        except httpx.HTTPError as exc:
            raise TransientLLMError(f"gemini {model}: {exc!r}") from exc
        if response.status_code != 200:
            if response.status_code == 404 and not self.fixed_model:
                # Listed but closed to this key: leave it out for a day instead of asking every time.
                raise TransientLLMError(f"gemini {model}: HTTP 404", GONE_REST)
            message = f"gemini {model}: HTTP {response.status_code}: {response.text[:200]}"
            if response.status_code in TRANSIENT_STATUSES:
                raise TransientLLMError(message, quota_rest(response.status_code, response.text))
            raise LLMError(message)
        data = response.json()
        candidates = data.get("candidates") or []
        if not candidates:
            reason = (data.get("promptFeedback") or {}).get("blockReason", "no candidates")
            raise LLMError(f"gemini {model}: {reason}")
        parts = (candidates[0].get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        if not text.strip():
            raise TransientLLMError(f"gemini {model}: empty answer ({candidates[0].get('finishReason')})")
        return text


# --- OpenRouter -----------------------------------------------------------------------------

OPENROUTER_BASE = "https://openrouter.ai/api/v1"
_OPENROUTER_PREFERRED = ("google/gemma", "deepseek/", "qwen/", "meta-llama/llama", "mistralai/")


def pick_openrouter_models(models: list[dict[str, Any]], limit: int = 5) -> list[str]:
    """Free text models only, the families that write Russian well first, bigger context next."""
    ranked = []
    for model in models:
        model_id = str(model.get("id", ""))
        if not model_id.endswith(":free"):
            continue
        outputs = (model.get("architecture") or {}).get("output_modalities") or ["text"]
        if "text" not in outputs:
            continue
        rank = next((i for i, p in enumerate(_OPENROUTER_PREFERRED) if model_id.startswith(p)), 99)
        ranked.append((rank, -int(model.get("context_length") or 0), model_id))
    ranked.sort()
    return [model_id for _, _, model_id in ranked[:limit]]


class OpenRouterProvider:
    name = "openrouter"

    def __init__(self, client: httpx.AsyncClient, api_key: str, model: str = "") -> None:
        if model and not model.endswith(":free"):
            raise ValueError("OPENROUTER_MODEL must be a free model (its id ends with ':free')")
        self.client = client
        self.api_key = api_key
        self.fixed_model = model
        self._models: list[str] = []
        self._models_at = 0.0
        self._resting: dict[str, float] = {}

    async def models(self) -> list[str]:
        if self.fixed_model:
            return [self.fixed_model]
        if self._models and time.monotonic() - self._models_at < MODEL_LIST_TTL:
            return self._models
        try:
            response = await self.client.get(f"{OPENROUTER_BASE}/models", timeout=30)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise LLMError(f"openrouter: model list: {exc!r}") from exc
        picked = pick_openrouter_models(response.json().get("data", []))
        if not picked:
            raise LLMError("openrouter: no free models available")
        log.info("openrouter models: %s", ", ".join(picked))
        self._models, self._models_at = picked, time.monotonic()
        return picked

    async def complete(self, system: str, user: str, *, json_mode: bool, fast: bool = False) -> str:
        models = await self.models()
        return await with_rounds("openrouter", models, lambda m: self._complete(m, system, user),
                                 resting=self._resting)

    async def _complete(self, model: str, system: str, user: str) -> str:
        body = {
            "model": model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": 0.7,
        }
        try:
            response = await self.client.post(
                f"{OPENROUTER_BASE}/chat/completions",
                json=body,
                headers={"Authorization": f"Bearer {self.api_key}", "X-Title": "oclick"},
                timeout=REQUEST_TIMEOUT,
            )
        except httpx.HTTPError as exc:
            raise TransientLLMError(f"openrouter {model}: {exc!r}") from exc
        if response.status_code != 200:
            message = f"openrouter {model}: HTTP {response.status_code}: {response.text[:200]}"
            if response.status_code in TRANSIENT_STATUSES:
                raise TransientLLMError(message, quota_rest(response.status_code, response.text))
            raise LLMError(message)
        data = response.json()
        if data.get("error"):
            raise TransientLLMError(f"openrouter {model}: {str(data['error'])[:200]}")
        choices = data.get("choices") or []
        text = ((choices[0].get("message") or {}).get("content") if choices else None) or ""
        if not text.strip():
            raise TransientLLMError(f"openrouter {model}: empty answer")
        return text


# --- chain ----------------------------------------------------------------------------------

class LLMChain:
    def __init__(self, providers: list[Provider]) -> None:
        self.providers = providers

    async def complete(self, system: str, user: str, *, json_mode: bool = True,
                       fast: bool = False) -> tuple[str, str]:
        """(answer, provider name). Tries each provider in order. fast=True: quick, cheap jobs such as ranking."""
        extra = {"fast": True} if fast else {}
        if not self.providers:
            raise LLMError("no language model configured (set GEMINI_API_KEY or OPENROUTER_API_KEY)")
        errors = []
        for provider in self.providers:
            try:
                return await provider.complete(system, user, json_mode=json_mode, **extra), provider.name
            except LLMError as exc:
                log.warning("%s failed: %s", provider.name, exc)
                errors.append(str(exc))
        raise LLMError(" | ".join(errors))
