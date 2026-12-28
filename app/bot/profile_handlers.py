"""Onboarding and profile edits. Each answer is saved at once, so a restart loses nothing."""

from __future__ import annotations

from html import escape

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from app.bot.ui import (
    HELP,
    MENU_BUTTONS,
    MENU_PROFILE,
    ChoiceCB,
    EditCB,
    SkipCB,
    field_keyboard,
    main_menu,
    settings_keyboard,
)
from app.db import Database
from app.profile import Field, get_field, next_missing, parse_text_answer, profile_summary
from app.resume import ResumeError, extract_text

router = Router(name="profile")

NEEDS_RESUME = (
    "Чтобы оценки и письма были про тебя, добавь резюме: «⚙️ Профиль» → «Резюме» "
    "(текстом, PDF или DOCX). Пока его нет, письма будут общими, а оценки — примерными."
)


class ProfileForm(StatesGroup):
    answer = State()


async def ask_field(message: Message, state: FSMContext, field: Field, mode: str) -> None:
    await state.set_state(ProfileForm.answer)
    await state.update_data(field=field.key, mode=mode)
    await message.answer(field.question, reply_markup=field_keyboard(field))


async def continue_onboarding(message: Message, state: FSMContext, db: Database, user_id: int) -> None:
    profile = await db.get_profile(user_id)
    field = next_missing(profile.data)
    if field is not None:
        await ask_field(message, state, field, "onboarding")
        return
    await state.clear()
    if not profile.onboarded:
        await db.set_onboarded(user_id)
    await message.answer(
        f"Приятно познакомиться! 🎉\n\n{NEEDS_RESUME}\n\n" + HELP if not profile.data.get("resume")
        else "Готово, профиль заполнен! 🎉\n\n" + HELP,
        reply_markup=main_menu(),
    )


async def after_save(message: Message, state: FSMContext, db: Database, user_id: int, mode: str) -> None:
    if mode == "onboarding":
        await continue_onboarding(message, state, db, user_id)
        return
    await state.clear()
    profile = await db.get_profile(user_id)
    await message.answer("Сохранено ✅\n\n" + profile_summary(profile.data), reply_markup=settings_keyboard())


async def _mode(state: FSMContext, db: Database, user_id: int) -> str:
    data = await state.get_data()
    if data.get("mode"):
        return data["mode"]
    return "edit" if (await db.get_profile(user_id)).onboarded else "onboarding"


@router.message(CommandStart())
async def start(message: Message, state: FSMContext, db: Database) -> None:
    profile = await db.get_profile(message.from_user.id)
    if profile.onboarded:
        await state.clear()
        await message.answer("С возвращением! Пришли ссылку или текст вакансии.", reply_markup=main_menu())
        return
    if not profile.data:
        await message.answer(
            "Привет! Я помогаю с откликами: оцениваю вакансии и пишу сопроводительные письма "
            "под каждую.\n\nДавай познакомимся — остальное можно рассказать потом, в профиле."
        )
    await continue_onboarding(message, state, db, message.from_user.id)


@router.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext, db: Database) -> None:
    profile = await db.get_profile(message.from_user.id)
    if not profile.onboarded:
        await message.answer("Сначала нужно заполнить профиль — без него письма не получатся.")
        await continue_onboarding(message, state, db, message.from_user.id)
        return
    await state.clear()
    await message.answer("Отменено.", reply_markup=main_menu())


@router.message(Command("profile"))
@router.message(F.text == MENU_PROFILE)
async def show_profile(message: Message, state: FSMContext, db: Database) -> None:
    profile = await db.get_profile(message.from_user.id)
    if not profile.onboarded:
        await continue_onboarding(message, state, db, message.from_user.id)
        return
    await state.clear()
    await message.answer(
        profile_summary(profile.data) + "\n\nЧто поменять?", reply_markup=settings_keyboard()
    )


@router.callback_query(EditCB.filter())
async def edit_field(callback: CallbackQuery, callback_data: EditCB, state: FSMContext, db: Database) -> None:
    field = get_field(callback_data.field)
    profile = await db.get_profile(callback.from_user.id)
    current = profile.data.get(field.key)
    if current and field.kind == "text" and len(str(current)) < 1500:
        await callback.message.answer(f"Сейчас: <i>{escape(str(current))}</i>")
    await ask_field(callback.message, state, field, "edit")
    await callback.answer()


@router.callback_query(ChoiceCB.filter())
async def choice(callback: CallbackQuery, callback_data: ChoiceCB, state: FSMContext, db: Database) -> None:
    field = get_field(callback_data.field)
    if not 0 <= callback_data.idx < len(field.options):
        await callback.answer()
        return
    value = field.options[callback_data.idx]
    mode = await _mode(state, db, callback.from_user.id)
    await db.set_profile_field(callback.from_user.id, field.key, value)
    await callback.message.edit_text(f"{field.question}\n\n<b>{escape(value)}</b>")
    await callback.answer()
    await after_save(callback.message, state, db, callback.from_user.id, mode)


@router.callback_query(SkipCB.filter())
async def skip(callback: CallbackQuery, callback_data: SkipCB, state: FSMContext, db: Database) -> None:
    field = get_field(callback_data.field)
    if not field.skippable:
        await callback.answer()
        return
    mode = await _mode(state, db, callback.from_user.id)
    await db.set_profile_field(callback.from_user.id, field.key, "")
    await callback.message.edit_text(f"{field.question}\n\n<i>Пропущено</i>")
    await callback.answer()
    await after_save(callback.message, state, db, callback.from_user.id, mode)


@router.message(ProfileForm.answer, F.document)
async def answer_document(message: Message, state: FSMContext, db: Database, bot: Bot) -> None:
    data = await state.get_data()
    field = get_field(data["field"])
    if field.kind != "resume":
        await message.answer("Здесь нужен ответ текстом.")
        return
    buffer = await bot.download(message.document)
    try:
        text = extract_text(message.document.file_name or "", buffer.read())
        value = parse_text_answer(field, text)
    except (ResumeError, ValueError) as exc:
        await message.answer(str(exc))
        return
    await db.set_profile_field(message.from_user.id, field.key, value)
    await message.answer(f"Резюме прочитано: {len(value)} символов.")
    await after_save(message, state, db, message.from_user.id, data.get("mode", "onboarding"))


@router.message(ProfileForm.answer, F.text)
async def answer_text(message: Message, state: FSMContext, db: Database) -> None:
    data = await state.get_data()
    field = get_field(data["field"])
    if message.text in MENU_BUTTONS and data.get("mode") == "edit":
        await state.clear()
        await message.answer("Изменение профиля отменено. Нажми кнопку ещё раз.", reply_markup=main_menu())
        return
    try:
        value = parse_text_answer(field, message.text)
    except ValueError as exc:
        await message.answer(str(exc), reply_markup=field_keyboard(field))
        return
    await db.set_profile_field(message.from_user.id, field.key, value)
    await after_save(message, state, db, message.from_user.id, data.get("mode", "onboarding"))


@router.message(ProfileForm.answer)
async def answer_other(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    field = get_field(data["field"])
    await message.answer("Не понимаю такой ответ. " + field.question, reply_markup=field_keyboard(field))
