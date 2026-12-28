import asyncio
import re

import pytest
from aiohttp.test_utils import TestClient, TestServer

from app.demo import create_demo


@pytest.fixture
async def browser():
    async with TestClient(TestServer(await create_demo())) as client:
        yield client


async def headers(client):
    page = await (await client.get("/")).text()
    assert "telegram.org" not in page
    data = re.search(r'initData: "([^"]+)"', page)[1]
    return {"Authorization": f"tma {data}"}


async def test_demo_isolated(browser):
    assert (await browser.get("/api/deck")).status == 401
    auth = await headers(browser)
    async with TestClient(TestServer(await create_demo())) as other:
        assert (await other.get("/api/deck", headers=auth)).status == 401
    assert (await browser.put("/api/profile", headers=auth, json={})).status == 422
    assert (await browser.post("/api/deep", headers=auth)).status == 422


async def test_demo_application(browser):
    auth = await headers(browser)
    deck = await (await browser.get("/api/deck", headers=auth)).json()
    card = deck["cards"][0]
    assert deck["left"] == 3 and deck["weak"] == 1 and len(card["criteria"]) == 6
    taken = await browser.post(f"/api/deck/{card['id']}", json={"action": "take"}, headers=auth)
    path = f"/api/vacancies/{(await taken.json())['id']}"
    async with asyncio.timeout(6):
        while True:
            rows = await (await browser.get("/api/vacancies", headers=auth)).json()
            if any(row["status"] == "new" and row["letter_state"] == "ready" for row in rows):
                break
            await asyncio.sleep(0.1)
    assert (await browser.patch(path, json={"status": "applied"}, headers=auth)).status == 200
