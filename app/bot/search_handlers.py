"""Subscriptions: hh searches and Telegram channels; add, list, delete, ready-made sets, query suggestions."""

from __future__ import annotations

import contextlib
from html import escape

import httpx
from aiogram import F, Router
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from app.bot.ui import MENU_SEARCHES
from app.channels import channel_feed_url, channel_name_from_feed
from app.db import Database, Search
from app.feeds import FeedError, query_search_url, search_label, search_page_url, suggest_queries, to_rss_url
from app.letters import has_resume
from app.llm import LLMChain, LLMError
from app.poller import FeedPoller
from app.presets import PRESETS, find_area, get_preset, preset_search_url

router = Router(name="searches")

MAX_SEARCHES = 15

HOW_TO_ADD = (
    "<b>Поиск на hh</b>\n"
    "Открой hh.ru, введи запрос и выставь фильтры (город, зарплата, опыт, формат), скопируй адрес страницы "
    "с результатами (начинается с <code>hh.ru/search/vacancy</code>) и пришли сюда.\n\n"
    "<b>Telegram-канал с вакансиями</b>\n"
    "Пришли ссылку на канал (<code>t.me/имя</code>) или <code>@имя</code>. Подойдёт любой публичный канал. "
    "Можно просто переслать сюда пост из канала — под письмом будет кнопка подписки.\n\n"
    "Проверяю всё каждые полчаса и присылаю только то, что подходит под резюме."
)


class SearchCB(CallbackData, prefix="se"):
    action: str
    sid: int = 0


class ChannelCB(CallbackData, prefix="tg"):
    name: str


class PresetCB(CallbackData, prefix="pr"):
    key: str


def page_url(search: Search) -> str:
    if search.kind == "finder":
        return "https://finder.work/"
    if search.kind == "tg":
        return f"https://t.me/{channel_name_from_feed(search.rss_url)}"
    return search_page_url(search.rss_url)


def icon(search: Search) -> str:
    if search.kind == "finder":
        return "Finder ·"
    return "📣" if search.kind == "tg" else "🔎"


def searches_keyboard(searches: list[Search]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for s in searches:
        builder.button(text=f"🗑 {icon(s)} {s.label}"[:60], callback_data=SearchCB(action="del", sid=s.id))
    builder.button(text="📦 Готовые подборки", callback_data=SearchCB(action="presets"))
    builder.button(text="💡 Подсказать запросы по резюме", callback_data=SearchCB(action="suggest"))
    builder.adjust(1)
    return builder.as_markup()


def presets_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for preset in PRESETS:
        builder.button(text=preset.title, callback_data=PresetCB(key=preset.key))
    builder.button(text="✨ Все сразу", callback_data=PresetCB(key="all"))
    builder.adjust(1)
    return builder.as_markup()


async def _add(message: Message, user_id: int, db: Database, poller: FeedPoller, *, feed_url: str, label: str,
               kind: str, failed: str) -> None:
    if len(await db.list_searches(user_id)) >= MAX_SEARCHES:
        await message.answer(f"Уже {MAX_SEARCHES} подписок — удали лишнюю в «{MENU_SEARCHES}».")
        return
    search_id = await db.add_search(user_id, feed_url, label, kind)
    if search_id is None:
        await message.answer("Это уже есть в подписках 👌")
        return
    status = await message.answer("⏳ Проверяю и оцениваю вакансии по резюме…")
    await message.bot.send_chat_action(message.chat.id, ChatAction.TYPING)
    search = next(s for s in await db.list_searches(user_id) if s.id == search_id)
    try:
        sent = await poller.check_search(search, initial=True)
    except FeedError:
        await db.delete_search(user_id, search_id)
        await status.edit_text(failed)
        return
    tail = (f"Подходящих сейчас: {sent}. Читаю их целиком, лучшие пришлю сюда, остальные — в приложении." if sent
            else "Сейчас подходящего нет — пришлю, как появится.")
    await status.edit_text(
        f"✅ Подписка добавлена: «{escape(search.label)}».\n{tail}\n"
        "Поиски hh проверяю раз в 10 минут, каналы раз в полчаса. Ночью присылаю без звука."
    )


async def _add_quietly(db: Database, user_id: int, feed_url: str, label: str, kind: str) -> str:
    """Add without the first check (the poller picks it up within half an hour): 'added', 'exists' or 'full'."""
    if len(await db.list_searches(user_id)) >= MAX_SEARCHES:
        return "full"
    return "added" if await db.add_search(user_id, feed_url, label, kind) is not None else "exists"


async def subscribe(message: Message, url: str, db: Database, poller: FeedPoller) -> None:
    await _add(message, message.from_user.id, db, poller, feed_url=to_rss_url(url), label=search_label(url),
               kind="hh", failed="Не получилось открыть этот поиск на hh 😔 Проверь ссылку или попробуй позже.")


async def subscribe_channel(message: Message, user_id: int, name: str, db: Database, poller: FeedPoller) -> None:
    await _add(message, user_id, db, poller, feed_url=channel_feed_url(name), label=f"@{name}", kind="tg",
               failed=(f"Не получилось прочитать @{escape(name)} 😔 Канал должен быть публичным и с открытым "
                       "веб-просмотром. Проверь имя или попробуй другой канал."))


def channel_button(name: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text=f"📣 Подписаться на @{name}"[:60], callback_data=ChannelCB(name=name))
    return builder.as_markup()


@router.callback_query(ChannelCB.filter())
async def subscribe_from_button(callback: CallbackQuery, callback_data: ChannelCB, db: Database,
                                poller: FeedPoller) -> None:
    await callback.answer()
    with contextlib.suppress(TelegramBadRequest):
        await callback.message.edit_reply_markup(reply_markup=None)
    await subscribe_channel(callback.message, callback.from_user.id, callback_data.name, db, poller)


@router.message(Command("poiski"))
@router.message(F.text == MENU_SEARCHES)
async def list_searches(message: Message, state: FSMContext, db: Database) -> None:
    await state.clear()
    searches = await db.list_searches(message.from_user.id)
    if searches:
        lines = ["<b>Твои подписки</b>"]
        for s in searches:
            mark = " ⚠️ не отвечает" if s.errors >= 3 else ""
            lines.append(f'{icon(s)} <a href="{escape(page_url(s))}">{escape(s.label)}</a>{mark}')
        lines.append("\nНажми на подписку ниже, чтобы удалить её.\n")
        text = "\n".join(lines) + "\n" + HOW_TO_ADD
    else:
        text = "Подписок пока нет.\n\n" + HOW_TO_ADD
    await message.answer(text, reply_markup=searches_keyboard(searches), disable_web_page_preview=True)


@router.callback_query(SearchCB.filter(F.action == "del"))
async def delete_search(callback: CallbackQuery, callback_data: SearchCB, db: Database) -> None:
    await db.delete_search(callback.from_user.id, callback_data.sid)
    searches = await db.list_searches(callback.from_user.id)
    await callback.answer("Поиск удалён")
    await callback.message.edit_reply_markup(reply_markup=searches_keyboard(searches))


@router.callback_query(SearchCB.filter(F.action == "suggest"))
async def suggest(callback: CallbackQuery, db: Database, llm: LLMChain) -> None:
    await callback.answer("Думаю над запросами…")
    await callback.message.bot.send_chat_action(callback.message.chat.id, ChatAction.TYPING)
    profile = await db.get_profile(callback.from_user.id)
    if not has_resume(profile.data) and not (profile.data.get("roles") or "").strip():
        await callback.message.answer(
            "Чтобы подсказать запросы, мне нужно знать, кем ты хочешь работать: добавь резюме или должности "
            "в «⚙️ Профиль». А пока можно взять «📦 Готовые подборки»."
        )
        return
    try:
        queries = await suggest_queries(llm, profile.data)
    except LLMError:
        queries = []
    if not queries:
        await callback.message.answer("Нейросеть сейчас не ответила 😔 Попробуй через минуту.")
        return
    builder = InlineKeyboardBuilder()
    lines = ["<b>Запросы для поиска на hh</b>"]
    for i, (query, why) in enumerate(queries, 1):
        lines.append(f"\n{i}. <code>{escape(query)}</code>" + (f"\n<i>{escape(why)}</i>" if why else ""))
        builder.button(text=f"🔗 Открыть запрос {i} на hh", url=query_search_url(query))
    builder.adjust(1)
    lines.append(
        "\nОткрой запрос, добавь на hh свои фильтры (город, зарплата, опыт) и пришли мне адрес страницы — "
        "подпишусь на него."
    )
    await callback.message.answer("\n".join(lines), reply_markup=builder.as_markup())


@router.callback_query(SearchCB.filter(F.action == "presets"))
async def show_presets(callback: CallbackQuery) -> None:
    await callback.answer()
    lines = ["<b>Готовые подборки</b>", "Каждая — поиск на hh под твой город, формат и зарплату из профиля "
             "плюс проверенные Telegram-каналы с такими вакансиями:\n"]
    for preset in PRESETS:
        lines.append(f"{preset.title}: " + ", ".join(f"@{c}" for c in preset.channels))
    await callback.message.answer("\n".join(lines), reply_markup=presets_keyboard())


@router.callback_query(PresetCB.filter())
async def add_preset(callback: CallbackQuery, callback_data: PresetCB, db: Database, poller: FeedPoller,
                     http: httpx.AsyncClient) -> None:
    presets = list(PRESETS) if callback_data.key == "all" else [p for p in [get_preset(callback_data.key)] if p]
    if not presets:
        await callback.answer()
        return
    await callback.answer("Подключаю…")
    with contextlib.suppress(TelegramBadRequest):
        await callback.message.edit_reply_markup(reply_markup=None)
    user_id = callback.from_user.id
    profile = (await db.get_profile(user_id)).data
    area = None if profile.get("work_format") == "Удалёнка" else await find_area(http, profile.get("location") or "")

    for preset in presets:
        url, label = preset_search_url(preset, profile, area)
        await _add(callback.message, user_id, db, poller, feed_url=to_rss_url(url), label=label, kind="hh",
                   failed=f"Не получилось открыть поиск «{escape(label)}» на hh 😔 Попробую позже.")

    added, full = [], False
    for name in dict.fromkeys(c for p in presets for c in p.channels):
        result = await _add_quietly(db, user_id, channel_feed_url(name), f"@{name}", "tg")
        if result == "added":
            added.append(name)
        full = full or result == "full"
    if added:
        await callback.message.answer(
            "📣 Подписка на каналы: " + ", ".join(f"@{escape(n)}" for n in added)
            + ". Свежие посты оттуда оценю и пришлю в ближайшие полчаса."
        )
    if full:
        await callback.message.answer(f"Часть подписок не влезла: максимум {MAX_SEARCHES}. Лишние можно удалить "
                                      f"в «{MENU_SEARCHES}».")
    if not area and profile.get("work_format") != "Удалёнка":
        await callback.message.answer(
            "Город из профиля не нашёлся на hh, поэтому поиск идёт по всей России. Поправь город в «⚙️ Профиль» "
            "и подключи подборку заново, если нужно."
        )
