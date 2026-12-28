"""Local, single-user Mini App showcase with an ephemeral database and offline adapters."""

import asyncio
import hashlib
import hmac
import json
import secrets
import sys
import time
from pathlib import Path
from urllib.parse import urlencode

import httpx
from aiohttp import web

from app.db import Database
from app.letter_queue import LetterQueue
from app.scoring import evaluate
from app.web import deck, server, service

PROFILE = {
    "name": "Анна", "grammar": "«я работала»", "roles": "Специалист поддержки",
    "work_format": "Удалёнка", "salary_min": 70000, "extra": "Дневные смены, без холодных звонков",
    "resume": (
        "Два года работала в поддержке интернет-магазина. Отвечала в чате и по почте, помогала "
        "с возвратами и оплатой. Собирала примеры ошибок для разработчиков, проверяла исправления. "
        "Вела базу знаний и обновляла инструкции после релизов. Готовила шаблоны ответов, "
        "помогала стажёрам разбирать сложные обращения. Работала в CRM."
    ),
}
JOBS = [
    ("Поддержка в чате", "Линия света", "80 000 – 95 000 ₽", 10, "Чаты и почта, как на прошлой работе."),
    ("Специалист поддержки", "Маяк Плюс", "75 000 ₽", 8, "Знакомые задачи, потребуется изучить продукт."),
    ("Редактор базы знаний", "Лист и точка", "85 000 ₽", 6, "Пригодится опыт работы с инструкциями."),
    ("Менеджер продаж", "Полдень", "90 000 ₽", 2, "Нужно звонить по холодной базе."),
    ("Консультант сервиса", "Тёплый круг", "78 000 ₽", 8, "Знакомые задачи в поддержке."),
    ("Оператор чата", "Парус Онлайн", "72 000 ₽", 9, "Подходит опыт работы в чате."),
]
LETTER = (
    "Здравствуйте! Два года я помогала покупателям интернет-магазина в чате и по почте. "
    "Разбирала вопросы об оплате и возвратах, передавала разработчикам примеры ошибок.\n\n"
    "Когда вопросы повторялись, я обновляла инструкции и готовила шаблоны для команды. "
    "Буду рада обсудить, как у вас устроена работа с обращениями."
)


def assessment(role):
    sales = role == 2
    return {
        "role": {"score": role, "note": "Продажи" if sales else "Работа с обращениями"},
        "experience": {"score": 8, "note": "Два года в поддержке"},
        "format": {"value": "remote", "note": "Полностью удалённо"},
        "calls": {"value": "cold" if sales else "none", "note": "Холодные" if sales else "Без звонков"},
        "schedule": {"score": 10, "note": "Дневные смены"},
    }


class SampleModel:
    async def complete(self, system, user, *, json_mode=True, fast=False):
        letter = LETTER
        if "НОВОЕ СООБЩЕНИЕ" in user or "редактируешь" in system:
            letter = LETTER.split("\n")[0]
        return json.dumps({
            **assessment(9), "letter": letter, "gaps": [], "summary": "Есть опыт в поддержке.",
            "reply": "В демо доступен пример короткой версии письма.", "facts": [],
        }), "demo"


async def seed(db, queue):
    for key, value in PROFILE.items():
        await db.set_profile_field(1, key, value)
    search = await db.add_search(1, "https://example.org/search", "Поддержка")
    for i, (title, company, salary, role, reason) in enumerate(JOBS):
        result = evaluate(assessment(role), PROFILE, salary)
        tasks = {
            2: "Звоните новым клиентам и предлагайте подписку.",
            6: "Обновляйте статьи по обращениям клиентов и проверяйте инструкции после релизов.",
        }.get(role, "Помогайте покупателям в чате и по почте. Разбирайте вопросы об оплате и доставке, "
                    "передавайте сложные случаи разработчикам и пополняйте базу знаний.")
        item = await db.add_feed_item(
            1, search, url=f"https://example.org/jobs/{i}", title=title, company=company, region=None,
            salary=salary, score=result["score"], reason=reason, notified=False, remote=True,
            text=f"{tasks}\n\nРабота из дома, график 5/2 с 9 до 18. Обучение оплачивается.",
        )
        await db.conn.execute("UPDATE feed_items SET criteria=?, rating='full' WHERE id=?",
                              (json.dumps(result["criteria"]), item))
        await db.conn.commit()
        if i >= 4:
            vacancy = await deck.take(db, 1, item)
            await queue.step()
            await db.set_status(1, vacancy, "applied" if i == 4 else "interview")


def sample_data(token):
    fields = {"auth_date": str(int(time.time())), "user": json.dumps({"id": 1, "first_name": "Anna"})}
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    key = hmac.digest(b"WebAppData", token.encode(), hashlib.sha256)
    return urlencode({**fields, "hash": hmac.digest(key, check.encode(), hashlib.sha256).hex()})


@web.middleware
async def offline(request, handler):
    if request.method != "GET" and request.path.startswith(("/api/profile", "/api/searches", "/api/deep")):
        return web.json_response({"error": "В демо профиль и источники доступны только для просмотра."}, status=422)
    return await handler(request)


async def create_demo():
    db = Database(":memory:")
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(404)))
    token = secrets.token_hex(32)
    model = SampleModel()
    app = server.build_app(db, model, http, token, {1})
    app.middlewares.append(offline)
    page, files = app[server.PAGE]
    script = Path(__file__).with_name("demo.js").read_text(encoding="utf-8")
    sdk = '<script src="https://telegram.org/js/telegram-web-app.js?59"></script>'
    app[server.PAGE] = page.replace(sdk, f"<script>{script.replace('INIT_DATA', sample_data(token))}</script>"), files

    async def resources(_):
        await db.connect()
        try:
            await service.ensure_schema(db)
            queue = LetterQueue(db, model, http)
            await seed(db, queue)
            worker = asyncio.create_task(queue.run())
            try:
                yield
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
        finally:
            await http.aclose()
            await db.close()

    app.cleanup_ctx.append(resources)
    return app


if __name__ == "__main__":
    web.run_app(create_demo(), host="0.0.0.0" if "--container" in sys.argv else "127.0.0.1", port=8765)
