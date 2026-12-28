"""A vacancy comes in (link or text) -> card with a fit score -> letter with rewrite buttons; the tracker."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from html import escape

import httpx
from aiogram import Bot, F, Router
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from app.bot.profile_handlers import continue_onboarding
from app.bot.search_handlers import channel_button, subscribe, subscribe_channel
from app.bot.ui import (
    HELP,
    MENU_HELP,
    MENU_TRACKER,
    LetterCB,
    OpenCB,
    StatusCB,
    UndoCB,
    card_keyboard,
    letter_keyboard,
    main_menu,
    status_done_keyboard,
    tracker_keyboard,
    vacancy_card,
)
from app.channels import channel_feed_url, fetch_post, parse_channel_ref, parse_post_ref
from app.db import STATUSES, Database, VacancyRow
from app.feeds import FeedError, is_hh_search_url
from app.letters import REWRITES, find_stop_words, generate_letter, rewrite_letter
from app.llm import LLMChain, LLMError
from app.poller import FeedCB, FeedPoller
from app.rater import fair_fit
from app.vacancy import Vacancy, VacancyError, canonical_url, fetch_vacancy, find_url, vacancy_from_text

log = logging.getLogger(__name__)
router = Router(name="vacancy")

MIN_VACANCY_TEXT = 150
LLM_FAILED = (
    "Нейросеть сейчас не ответила 😔 Попробуй ещё раз через минуту — кнопка «🔄 Другой вариант» "
    "или пришли вакансию заново."
)


@router.message(Command("help"))
@router.message(F.text == MENU_HELP)
async def help_(message: Message) -> None:
    await message.answer(HELP, reply_markup=main_menu())


# --- tracker --------------------------------------------------------------------------------

@router.message(Command("otkliki"))
@router.message(F.text == MENU_TRACKER)
async def tracker(message: Message, state: FSMContext, db: Database) -> None:
    await state.clear()
    vacancies = await db.list_vacancies(message.from_user.id, limit=20)
    if not vacancies:
        await message.answer("Пока пусто. Пришли ссылку или текст вакансии — и начнём.")
        return
    counts = await db.status_counts(message.from_user.id)
    summary = " · ".join(f"{label} {counts[s]}" for s, label in STATUSES.items() if counts.get(s))
    await message.answer(
        f"<b>Вакансии</b> (последние {len(vacancies)})\n{summary}\n\nНажми, чтобы открыть и поменять статус:",
        reply_markup=tracker_keyboard(vacancies),
    )


@router.callback_query(OpenCB.filter())
async def open_vacancy(callback: CallbackQuery, callback_data: OpenCB, db: Database) -> None:
    vacancy = await db.get_vacancy(callback.from_user.id, callback_data.vid)
    if vacancy is None:
        await callback.answer("Вакансия не найдена", show_alert=True)
        return
    await callback.message.answer(vacancy_card(vacancy), reply_markup=card_keyboard(vacancy, with_statuses=True))
    await callback.answer()


@router.callback_query(StatusCB.filter())
async def set_status(callback: CallbackQuery, callback_data: StatusCB, db: Database) -> None:
    if callback_data.status not in STATUSES:
        await callback.answer()
        return
    vacancy = await db.get_vacancy(callback.from_user.id, callback_data.vid)
    if vacancy is None:
        await callback.answer("Вакансия не найдена", show_alert=True)
        return
    previous = vacancy.status
    await db.set_status(callback.from_user.id, vacancy.id, callback_data.status)
    label = STATUSES[callback_data.status]
    await callback.answer(f"Статус: {label}")
    vacancy.status = callback_data.status
    title = escape(vacancy.title or "Вакансия")
    with contextlib.suppress(TelegramBadRequest):
        if (callback.message.text or "").startswith(vacancy.title or "Вакансия"):
            # The vacancy card itself: redraw it with every other status as a button.
            await callback.message.edit_text(
                vacancy_card(vacancy), reply_markup=card_keyboard(vacancy, with_statuses=True)
            )
            return
        # A letter or a feed card: keep its buttons and confirm with a way back.
        wish = " Удачи! 🤞" if callback_data.status == "applied" else ""
        await callback.message.answer(
            f"«{title}» — {label}.{wish}",
            reply_markup=status_done_keyboard(vacancy.id, previous if previous != vacancy.status else None),
        )


@router.callback_query(UndoCB.filter())
async def undo_status(callback: CallbackQuery, callback_data: UndoCB, db: Database) -> None:
    if callback_data.status not in STATUSES:
        await callback.answer()
        return
    vacancy = await db.get_vacancy(callback.from_user.id, callback_data.vid)
    if vacancy is None:
        await callback.answer("Вакансия не найдена", show_alert=True)
        return
    await db.set_status(callback.from_user.id, vacancy.id, callback_data.status)
    label = STATUSES[callback_data.status]
    await callback.answer("Отменено")
    with contextlib.suppress(TelegramBadRequest):
        await callback.message.edit_text(
            f"↩️ «{escape(vacancy.title or 'Вакансия')}» — статус возвращён: {label}.",
            reply_markup=status_done_keyboard(vacancy.id, None),
        )


# --- letters --------------------------------------------------------------------------------

async def _send_letter(message: Message, vacancy_id: int, letter: str) -> None:
    await message.answer(escape(letter), reply_markup=letter_keyboard(vacancy_id))


@router.callback_query(LetterCB.filter())
async def letter_action(
    callback: CallbackQuery, callback_data: LetterCB, db: Database, llm: LLMChain, bot: Bot
) -> None:
    user_id = callback.from_user.id
    vacancy = await db.get_vacancy(user_id, callback_data.vid)
    if vacancy is None:
        await callback.answer("Вакансия не найдена", show_alert=True)
        return
    letter = await db.latest_letter(vacancy.id)

    if callback_data.action == "show":
        await callback.answer()
        if letter:
            await _send_letter(callback.message, vacancy.id, letter)
        else:
            await callback.message.answer("Письма ещё нет — сейчас напишу.")
            await _write_letter(callback.message, bot, db, llm, user_id, vacancy)
        return

    if callback_data.action not in REWRITES:
        await callback.answer()
        return
    await callback.answer("Переписываю…")
    if not letter:
        await _write_letter(callback.message, bot, db, llm, user_id, vacancy)
        return
    await bot.send_chat_action(callback.message.chat.id, ChatAction.TYPING)
    profile = await db.get_profile(user_id)
    try:
        result = await rewrite_letter(
            llm, profile.data, vacancy.title, vacancy.company, vacancy.salary, vacancy.description,
            letter, callback_data.action,
        )
    except LLMError as exc:
        log.warning("rewrite failed: %s", exc)
        await callback.message.answer(LLM_FAILED)
        return
    await db.add_letter(vacancy.id, result.letter, result.provider)
    with contextlib.suppress(TelegramBadRequest):
        await callback.message.edit_reply_markup(reply_markup=None)
    await _send_letter(callback.message, vacancy.id, result.letter)


async def _write_letter(message: Message, bot: Bot, db: Database, llm: LLMChain, user_id: int,
                        vacancy: VacancyRow, status_message: Message | None = None) -> None:
    await bot.send_chat_action(message.chat.id, ChatAction.TYPING)
    profile = await db.get_profile(user_id)
    try:
        result, scored = await asyncio.gather(
            generate_letter(llm, profile.data, vacancy.title, vacancy.company, vacancy.salary, vacancy.description),
            fair_fit(db, llm, user_id, vacancy),
        )
    except LLMError as exc:
        log.warning("letter failed: %s", exc)
        text = vacancy_card(vacancy) + "\n\n" + LLM_FAILED
        if status_message:
            await status_message.edit_text(text, reply_markup=letter_keyboard(vacancy.id))
        else:
            await message.answer(LLM_FAILED, reply_markup=letter_keyboard(vacancy.id))
        return

    now = await db.get_vacancy(user_id, vacancy.id)
    score, summary = (now.fit_score, now.fit_summary) if scored and now else (result.fit_score, result.fit_summary)
    await db.set_fit(user_id, vacancy.id, score, summary, result.gaps)
    await db.add_letter(vacancy.id, result.letter, result.provider)
    vacancy.fit_score, vacancy.fit_summary, vacancy.gaps = score, summary, result.gaps

    stop = find_stop_words(vacancy.description, profile.data.get("stop_words"))
    card = vacancy_card(vacancy, stop)
    if status_message:
        await status_message.edit_text(card, reply_markup=card_keyboard(vacancy))
    else:
        await message.answer(card, reply_markup=card_keyboard(vacancy))
    await _send_letter(message, vacancy.id, result.letter)


# --- incoming vacancies ---------------------------------------------------------------------

async def _read_vacancy(text: str, http: httpx.AsyncClient) -> Vacancy:
    raw_url = find_url(text)
    rest = text.replace(raw_url, "") if raw_url else text
    url = canonical_url(raw_url) if raw_url else None
    if len(rest.strip()) >= 300:
        return vacancy_from_text(rest, url)  # a forwarded post: its text is the vacancy
    post = parse_post_ref(url)
    if post:
        try:
            post_text = await fetch_post(http, *post)
        except FeedError as exc:
            raise VacancyError(str(exc)) from exc
        vacancy = vacancy_from_text(post_text, url)
        vacancy.source = "telegram"
        return vacancy
    if url:
        return await fetch_vacancy(http, url)
    if len(text.strip()) >= MIN_VACANCY_TEXT:
        return vacancy_from_text(text)
    raise VacancyError("short")


@router.callback_query(FeedCB.filter())
async def feed_action(callback: CallbackQuery, callback_data: FeedCB, db: Database, llm: LLMChain,
                      http: httpx.AsyncClient, bot: Bot) -> None:
    user_id = callback.from_user.id
    item = await db.get_feed_item(user_id, callback_data.fid)
    if item is None:
        await callback.answer("Вакансия не найдена", show_alert=True)
        return
    if callback_data.action == "skip":
        await db.hide_feed_item(user_id, item.id)
        await callback.answer("Скрыто")
        with contextlib.suppress(TelegramBadRequest):
            await callback.message.edit_text(f"🙈 <s>{escape(item.title)}</s>")
        return
    if callback_data.action != "letter":
        await callback.answer()
        return

    await callback.answer("Открываю вакансию…")
    with contextlib.suppress(TelegramBadRequest):
        await callback.message.edit_reply_markup(reply_markup=None)
    existing = await db.find_vacancy_by_url(user_id, item.url)
    if existing:
        letter = await db.latest_letter(existing.id)
        await callback.message.answer(vacancy_card(existing), reply_markup=card_keyboard(existing))
        if letter:
            await _send_letter(callback.message, existing.id, letter)
        else:
            await _write_letter(callback.message, bot, db, llm, user_id, existing)
        return

    if item.text:  # a Telegram post: the vacancy text is already here
        vacancy_id = await db.add_vacancy(
            user_id, url=item.url, source="telegram", title=item.title, company=item.company, salary=item.salary,
            description=item.text,
        )
        row = await db.get_vacancy(user_id, vacancy_id)
        status = await callback.message.answer(vacancy_card(row) + "\n\n✍️ Пишу письмо…")
        await _write_letter(callback.message, bot, db, llm, user_id, row, status_message=status)
        return

    status = await callback.message.answer(f"⏳ Читаю вакансию «{escape(item.title)}»…")
    try:
        vacancy = await fetch_vacancy(http, item.url)
    except VacancyError as exc:
        log.info("feed vacancy not read from %s: %s", item.url, exc)
        await status.edit_text(
            "Не получилось открыть вакансию 😔 Открой её по ссылке, скопируй текст и пришли сюда.\n" + item.url
        )
        return
    vacancy_id = await db.add_vacancy(
        user_id, url=item.url, source=vacancy.source, title=vacancy.title or item.title,
        company=vacancy.company or item.company, salary=vacancy.salary or item.salary,
        description=vacancy.description,
    )
    row = await db.get_vacancy(user_id, vacancy_id)
    await status.edit_text(vacancy_card(row) + "\n\n✍️ Пишу письмо…")
    await _write_letter(callback.message, bot, db, llm, user_id, row, status_message=status)


@router.message(StateFilter(None), F.text | F.caption)
async def incoming(message: Message, state: FSMContext, db: Database, llm: LLMChain, http: httpx.AsyncClient,
                   bot: Bot, poller: FeedPoller) -> None:
    user_id = message.from_user.id
    profile = await db.get_profile(user_id)
    if not profile.onboarded:
        await continue_onboarding(message, state, db, user_id)
        return

    text = message.text or message.caption or ""
    url = find_url(text)
    if is_hh_search_url(url):
        await subscribe(message, url, db, poller)
        return
    channel = parse_channel_ref(text, url) if len(text) < 200 else None
    if channel:
        await subscribe_channel(message, user_id, channel, db, poller)
        return
    if url:
        url = canonical_url(url)
        existing = await db.find_vacancy_by_url(user_id, url)
        if existing:
            await message.answer("Эта вакансия уже была 👇")
            await message.answer(vacancy_card(existing), reply_markup=card_keyboard(existing, with_statuses=True))
            return
    elif len(text.strip()) < MIN_VACANCY_TEXT:
        await message.answer(
            "Пришли ссылку на вакансию или её полный текст — и я напишу письмо.\n"
            "Помощь — кнопка «❓ Помощь».",
            reply_markup=main_menu(),
        )
        return

    status = await message.answer("⏳ Читаю вакансию…")
    await bot.send_chat_action(message.chat.id, ChatAction.TYPING)
    try:
        vacancy = await _read_vacancy(text, http)
    except VacancyError as exc:
        log.info("vacancy not read from %s: %s", url, exc)
        await status.edit_text(
            "Не получилось открыть вакансию по ссылке 😔\nСкопируй текст вакансии целиком и пришли сюда."
        )
        return

    vacancy_id = await db.add_vacancy(
        user_id, url=vacancy.url, source=vacancy.source, title=vacancy.title, company=vacancy.company,
        salary=vacancy.salary, description=vacancy.description,
    )
    row = await db.get_vacancy(user_id, vacancy_id)
    await status.edit_text(vacancy_card(row) + "\n\n✍️ Пишу письмо…")
    await _write_letter(message, bot, db, llm, user_id, row, status_message=status)
    await _offer_channel(message, db, user_id)


async def _offer_channel(message: Message, db: Database, user_id: int) -> None:
    """A post forwarded from a public channel: offer to follow that channel."""
    origin = message.forward_origin
    chat = getattr(origin, "chat", None)
    name = getattr(chat, "username", None) if getattr(origin, "type", None) == "channel" else None
    if not name:
        return
    followed = {s.rss_url.lower() for s in await db.list_searches(user_id) if s.kind == "tg"}
    if channel_feed_url(name).lower() in followed:
        return
    await message.answer(
        f"Этот пост из канала @{escape(name)}. Подписаться, чтобы я сам присылал оттуда подходящие вакансии?",
        reply_markup=channel_button(name),
    )
