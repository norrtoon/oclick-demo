"""aiohttp server for the Mini App: the page itself and a JSON API.

Every API call carries Telegram's signed init data (header "Authorization: tma <initData>"); it is
checked against the bot token, so only allowed Telegram users get their own data.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx
from aiogram.utils.web_app import safe_parse_webapp_init_data
from aiohttp import web

from app.db import Database
from app.deep_search import DeepSearch
from app.llm import LLMChain, LLMError
from app.poller import FeedPoller
from app.resume import MAX_FILE_BYTES, extract_text
from app.sources import stats
from app.vacancy import VacancyError
from app.web import deck, service
from app.web.searches import Searches
from app.web.service import NotFound

log = logging.getLogger(__name__)

STATIC = Path(__file__).parent / "static"
INIT_DATA_MAX_AGE = 7 * 24 * 3600
MAX_TEXT = 30_000
LLM_FAILED = "Нейросеть сейчас не ответила. Попробуй ещё раз через минуту."

DB = web.AppKey("db", Database)
LLM = web.AppKey("llm", LLMChain)
HTTP = web.AppKey("http", httpx.AsyncClient)
TOKEN = web.AppKey("token", str)
ALLOWED = web.AppKey("allowed", set)
MIN_SCORE = web.AppKey("min_score", int)
SEARCHES = web.AppKey("searches", Searches)
PAGE = web.AppKey("page", tuple)
DEEP = web.AppKey("deep", object)

CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline' https://telegram.org; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; "
    "frame-ancestors https://web.telegram.org https://*.telegram.org"
)


def user_from_init_data(init_data: str, token: str, allowed: set[int], now: float | None = None) -> int:
    """The Telegram user ID behind valid, fresh init data from an allowed user; raises HTTP errors otherwise."""
    try:
        data = safe_parse_webapp_init_data(token, init_data)
    except ValueError as exc:
        raise web.HTTPUnauthorized(text="bad init data") from exc
    if data.user is None:
        raise web.HTTPUnauthorized(text="no user")
    if (now or time.time()) - data.auth_date.timestamp() > INIT_DATA_MAX_AGE:
        raise web.HTTPUnauthorized(text="init data expired")
    if data.user.id not in allowed:
        raise web.HTTPForbidden(text=f"no access for {data.user.id}")
    return data.user.id


Handler = Callable[[web.Request, int], Awaitable[Any]]


def api(handler: Handler) -> Callable[[web.Request], Awaitable[web.Response]]:
    """Authenticate, run, and turn the result or a known failure into JSON."""

    async def wrapped(request: web.Request) -> web.Response:
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("tma "):
            return _error(401, "Открой приложение из Telegram.")
        try:
            user_id = user_from_init_data(auth[4:], request.app[TOKEN], request.app[ALLOWED])
        except web.HTTPForbidden:
            return _error(403, "Нет доступа. Попроси владельца бота добавить тебя.")
        except web.HTTPUnauthorized:
            return _error(401, "Сессия устарела. Закрой и открой приложение заново.")
        try:
            result = await handler(request, user_id)
        except NotFound:
            return _error(404, "Не найдено.")
        except VacancyError as exc:
            return _error(422, str(exc) or "Не получилось прочитать вакансию. Пришли её текст целиком.")
        except LLMError as exc:
            log.warning("llm failed in web app: %s", exc)
            return _error(503, LLM_FAILED)
        except ValueError:
            return _error(400, "Неверный запрос.")
        response = web.json_response(result if result is not None else {"ok": True}, dumps=_dumps)
        response.enable_compression()
        return response

    return wrapped


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False)


def _error(status: int, message: str) -> web.Response:
    return web.json_response({"error": message}, status=status, dumps=_dumps)


async def _body(request: web.Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except ValueError as exc:
        raise ValueError("json") from exc
    if not isinstance(data, dict):
        raise ValueError("json")
    return data


def _id(request: web.Request) -> int:
    return int(request.match_info["id"])


# --- handlers --------------------------------------------------------------------------------

async def get_summary(request: web.Request, user_id: int) -> Any:
    return await service.summary(request.app[DB], user_id)


async def get_vacancies(request: web.Request, user_id: int) -> Any:
    return await service.vacancy_list(request.app[DB], user_id)


async def get_vacancy(request: web.Request, user_id: int) -> Any:
    return await service.vacancy_detail(request.app[DB], user_id, _id(request))


async def post_vacancy(request: web.Request, user_id: int) -> Any:
    text = (await _body(request)).get("text")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("text")
    added = await service.add_vacancy(request.app[DB], request.app[HTTP], user_id, text[:MAX_TEXT])
    return {"id": added.vacancy_id, "duplicate": added.duplicate}


async def patch_vacancy(request: web.Request, user_id: int) -> Any:
    status = (await _body(request)).get("status")
    await service.set_status(request.app[DB], user_id, _id(request), str(status))
    return await service.vacancy_detail(request.app[DB], user_id, _id(request))


async def post_letter(request: web.Request, user_id: int) -> Any:
    action = str((await _body(request)).get("action") or "write")
    await service.write_letter(request.app[DB], request.app[LLM], user_id, _id(request), action)
    return await service.vacancy_detail(request.app[DB], user_id, _id(request))


async def post_chat(request: web.Request, user_id: int) -> Any:
    body = await _body(request)
    message = body.get("message")
    if body.get("quick") in service.QUICK_EDITS:
        message = service.QUICK_EDITS[body["quick"]]
    if not isinstance(message, str):
        raise ValueError("message")
    await service.chat(request.app[DB], request.app[LLM], user_id, _id(request), message[:2000])
    return await service.vacancy_detail(request.app[DB], user_id, _id(request))


async def put_letter(request: web.Request, user_id: int) -> Any:
    text = (await _body(request)).get("text")
    if not isinstance(text, str):
        raise ValueError("text")
    await service.save_letter(request.app[DB], user_id, _id(request), text)
    return await service.vacancy_detail(request.app[DB], user_id, _id(request))


async def restore_letter(request: web.Request, user_id: int) -> Any:
    letter_id = (await _body(request)).get("letter_id")
    if not isinstance(letter_id, int):
        raise ValueError("letter_id")
    await service.restore_letter(request.app[DB], user_id, _id(request), letter_id)
    return await service.vacancy_detail(request.app[DB], user_id, _id(request))


async def post_facts(request: web.Request, user_id: int) -> Any:
    save = (await _body(request)).get("save")
    if not isinstance(save, bool):
        raise ValueError("save")
    await service.decide_facts(request.app[DB], user_id, _id(request), int(request.match_info["mid"]), save)
    return await service.vacancy_detail(request.app[DB], user_id, _id(request))


async def post_rescore(request: web.Request, user_id: int) -> Any:
    await service.rescore(request.app[DB], request.app[LLM], user_id, _id(request))
    return await service.vacancy_detail(request.app[DB], user_id, _id(request))


async def put_vacancy_text(request: web.Request, user_id: int) -> Any:
    text = (await _body(request)).get("text")
    if not isinstance(text, str):
        raise ValueError("text")
    await service.set_text(request.app[DB], user_id, _id(request), text[:MAX_TEXT])
    return await service.vacancy_detail(request.app[DB], user_id, _id(request))


async def get_deck(request: web.Request, user_id: int) -> Any:
    return await deck.deck(request.app[DB], user_id, request.app[MIN_SCORE])


async def get_card(request: web.Request, user_id: int) -> Any:
    return await deck.card(request.app[DB], user_id, _id(request))


async def post_card(request: web.Request, user_id: int) -> Any:
    body, db, item_id = await _body(request), request.app[DB], _id(request)
    if body.get("action") == "take":
        return {"id": await deck.take(db, user_id, item_id)}
    if body.get("action") == "skip":
        await deck.skip(db, user_id, item_id)
    elif isinstance(body.get("reason"), str):
        await deck.give_reason(db, user_id, item_id, body["reason"])
    else:
        raise ValueError("action")
    return None


async def undo_card(request: web.Request, user_id: int) -> Any:
    try:
        return await deck.undo(request.app[DB], user_id)
    except deck.CannotUndo as exc:
        raise VacancyError(str(exc)) from exc


async def get_deep(request: web.Request, user_id: int) -> Any:
    deep = request.app[DEEP]
    return await deep.status(user_id) if deep else {"running": False, "available": False, "next_at": None, "last": None}


async def post_deep(request: web.Request, user_id: int) -> Any:
    if request.app[DEEP] is None:
        raise VacancyError("Глубокий поиск сейчас недоступен.")
    return await request.app[DEEP].start(user_id)


async def get_profile(request: web.Request, user_id: int) -> Any:
    return await service.profile_view(request.app[DB], user_id)


async def put_profile(request: web.Request, user_id: int) -> Any:
    body = await _body(request)
    await service.set_profile(request.app[DB], user_id, str(body.get("key")), body.get("value"))
    return await service.profile_view(request.app[DB], user_id)


async def post_resume_file(request: web.Request, user_id: int) -> Any:
    try:
        data = await request.clone(client_max_size=MAX_FILE_BYTES + 1).read()
    except web.HTTPRequestEntityTooLarge as exc:
        raise VacancyError("Файл больше 10 МБ. Нужен файл поменьше или текст.") from exc
    try:
        text = await asyncio.to_thread(extract_text, unquote(request.headers.get("X-File-Name", "")), data)
        await service.save_resume(request.app[DB], user_id, text[:MAX_TEXT])
    except ValueError as exc:
        raise VacancyError(str(exc)) from exc
    return await service.profile_view(request.app[DB], user_id)


async def put_resume(request: web.Request, user_id: int) -> Any:
    text = (await _body(request)).get("text")
    if not isinstance(text, str):
        raise ValueError("text")
    try:
        await service.save_resume(request.app[DB], user_id, text[:MAX_TEXT])
    except ValueError as exc:
        raise VacancyError(str(exc)) from exc  # shown to the user as is ("too short for a resume")
    return await service.summary(request.app[DB], user_id)


async def get_stats(request: web.Request, user_id: int) -> Any:
    return await stats(request.app[DB], user_id, request.app[MIN_SCORE])


async def get_searches(request: web.Request, user_id: int) -> Any:
    return await request.app[SEARCHES].overview(user_id)


async def post_search(request: web.Request, user_id: int) -> Any:
    body, searches = await _body(request), request.app[SEARCHES]
    if isinstance(body.get("presets"), list) and all(isinstance(k, str) for k in body["presets"]):
        added = await searches.add_presets(user_id, body["presets"])
    elif isinstance(body.get("finder"), str):
        added = await searches.add_finder(user_id, body["finder"])
    elif isinstance(body.get("query"), str):
        added = await searches.add_query(user_id, body["query"])
    elif isinstance(body.get("text"), str):
        added = await searches.add(user_id, body["text"][:2000])
    else:
        raise ValueError("search")
    return {"added": added, **await searches.overview(user_id)}


async def delete_search(request: web.Request, user_id: int) -> Any:
    await request.app[SEARCHES].delete(user_id, _id(request))
    return await request.app[SEARCHES].overview(user_id)


async def suggest_searches(request: web.Request, user_id: int) -> Any:
    return {"queries": await request.app[SEARCHES].suggest(user_id)}


async def put_where(request: web.Request, user_id: int) -> Any:
    await request.app[SEARCHES].set_where(user_id, await _body(request))
    return await request.app[SEARCHES].overview(user_id)


async def get_feed(request: web.Request, user_id: int) -> Any:
    return await service.feed(request.app[DB], user_id, request.app[MIN_SCORE])


async def get_feed_item(request: web.Request, user_id: int) -> Any:
    return await service.feed_detail(request.app[DB], request.app[HTTP], user_id, _id(request), request.app[MIN_SCORE])


async def rank_feed(request: web.Request, user_id: int) -> Any:
    scored = await service.rank_unscored(request.app[DB], request.app[LLM], user_id)
    return {"scored": scored, **await service.feed(request.app[DB], user_id, request.app[MIN_SCORE])}


async def hide_feed(request: web.Request, user_id: int) -> Any:
    await service.hide_feed_item(request.app[DB], user_id, _id(request))


async def take_feed(request: web.Request, user_id: int) -> Any:
    added = await service.take_feed_item(request.app[DB], request.app[HTTP], user_id, _id(request))
    return {"id": added.vacancy_id, "duplicate": added.duplicate}


def load_page() -> tuple[str, dict[str, tuple[bytes, str]]]:
    """The page and its files. Links carry a content hash, so phones keep the files until they really change."""
    types = {".css": "text/css", ".js": "text/javascript"}
    files = {f.name: (f.read_bytes(), types[f.suffix]) for f in sorted(STATIC.iterdir()) if f.suffix in types}
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    for name, (body, _) in files.items():
        page = page.replace(f"static/{name}", f"static/{name}?v={hashlib.sha256(body).hexdigest()[:12]}")
    return page, files


async def index(request: web.Request) -> web.Response:
    response = web.Response(text=request.app[PAGE][0], content_type="text/html", headers={"Cache-Control": "no-cache"})
    response.enable_compression()
    return response


async def static_file(request: web.Request) -> web.Response:
    found = request.app[PAGE][1].get(request.match_info["name"])
    if found is None:
        raise web.HTTPNotFound
    response = web.Response(body=found[0], content_type=found[1], charset="utf-8",
                            headers={"Cache-Control": "public, max-age=31536000, immutable"})
    response.enable_compression()
    return response


async def health(request: web.Request) -> web.Response:
    return web.Response(text="ok")


@web.middleware
async def security_headers(request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]):
    response = await handler(request)
    response.headers.setdefault("Content-Security-Policy", CSP)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


def build_app(db: Database, llm: LLMChain, http: httpx.AsyncClient, token: str, allowed: set[int],
              min_score: int = 6, poller: FeedPoller | None = None, deep: DeepSearch | None = None) -> web.Application:
    app = web.Application(middlewares=[security_headers], client_max_size=256 * 1024)
    app[DB], app[LLM], app[HTTP], app[TOKEN], app[ALLOWED] = db, llm, http, token, allowed
    app[MIN_SCORE] = min_score
    app[SEARCHES] = Searches(db, llm, http, poller)
    app[PAGE] = load_page()
    app[DEEP] = deep
    if deep:
        async def stop_deep(_: web.Application) -> None:
            tasks = list(deep.runs.tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        app.on_cleanup.append(stop_deep)
    app.router.add_get("/api/stats", api(get_stats))
    app.router.add_get("/api/deep", api(get_deep))
    app.router.add_post("/api/deep", api(post_deep))
    app.router.add_get("/", index)
    app.router.add_get("/static/{name}", static_file)
    app.router.add_get("/api/deck", api(get_deck))
    app.router.add_post("/api/deck/undo", api(undo_card))
    app.router.add_get(r"/api/deck/{id:\d+}", api(get_card))
    app.router.add_post(r"/api/deck/{id:\d+}", api(post_card))
    app.router.add_get("/api/profile", api(get_profile))
    app.router.add_put("/api/profile", api(put_profile))
    app.router.add_post("/api/profile/resume-file", api(post_resume_file))
    app.router.add_put(r"/api/vacancies/{id:\d+}/text", api(put_vacancy_text))
    app.router.add_get("/health", health)
    app.router.add_get("/api/summary", api(get_summary))
    app.router.add_get("/api/vacancies", api(get_vacancies))
    app.router.add_post("/api/vacancies", api(post_vacancy))
    app.router.add_get(r"/api/vacancies/{id:\d+}", api(get_vacancy))
    app.router.add_patch(r"/api/vacancies/{id:\d+}", api(patch_vacancy))
    app.router.add_post(r"/api/vacancies/{id:\d+}/letter", api(post_letter))
    app.router.add_put(r"/api/vacancies/{id:\d+}/letter", api(put_letter))
    app.router.add_post(r"/api/vacancies/{id:\d+}/letter/restore", api(restore_letter))
    app.router.add_post(r"/api/vacancies/{id:\d+}/chat", api(post_chat))
    app.router.add_post(r"/api/vacancies/{id:\d+}/chat/{mid:\d+}/facts", api(post_facts))
    app.router.add_post(r"/api/vacancies/{id:\d+}/rescore", api(post_rescore))
    app.router.add_put("/api/profile/resume", api(put_resume))
    app.router.add_put("/api/profile/where", api(put_where))
    app.router.add_get("/api/searches", api(get_searches))
    app.router.add_post("/api/searches", api(post_search))
    app.router.add_post("/api/searches/suggest", api(suggest_searches))
    app.router.add_delete(r"/api/searches/{id:\d+}", api(delete_search))
    app.router.add_get("/api/feed", api(get_feed))
    app.router.add_post("/api/feed/rank", api(rank_feed))
    app.router.add_get(r"/api/feed/{id:\d+}", api(get_feed_item))
    app.router.add_post(r"/api/feed/{id:\d+}/hide", api(hide_feed))
    app.router.add_post(r"/api/feed/{id:\d+}/take", api(take_feed))
    return app


async def start(app: web.Application, port: int) -> web.AppRunner:
    await service.ensure_schema(app[DB])
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    log.info("mini app listening on :%s", port)
    return runner
