"""Callback data, keyboards and message texts."""

from __future__ import annotations

from html import escape

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from app.db import STATUSES, VacancyRow
from app.profile import FIELDS, Field

MENU_PROFILE = "⚙️ Профиль"
MENU_TRACKER = "📋 Отклики"
MENU_HELP = "❓ Помощь"
MENU_SEARCHES = "🔎 Поиски"
MENU_BUTTONS = {MENU_PROFILE, MENU_TRACKER, MENU_HELP, MENU_SEARCHES}


class ChoiceCB(CallbackData, prefix="ch"):
    field: str
    idx: int


class SkipCB(CallbackData, prefix="sk"):
    field: str


class EditCB(CallbackData, prefix="ed"):
    field: str


class LetterCB(CallbackData, prefix="lt"):
    action: str
    vid: int


class StatusCB(CallbackData, prefix="st"):
    vid: int
    status: str


class OpenCB(CallbackData, prefix="op"):
    vid: int


class UndoCB(CallbackData, prefix="un"):
    vid: int
    status: str


def main_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=MENU_SEARCHES), KeyboardButton(text=MENU_TRACKER)],
                  [KeyboardButton(text=MENU_PROFILE), KeyboardButton(text=MENU_HELP)]],
        resize_keyboard=True,
        input_field_placeholder="Пришли ссылку или текст вакансии",
    )


def field_keyboard(field: Field) -> InlineKeyboardMarkup | None:
    builder = InlineKeyboardBuilder()
    for i, option in enumerate(field.options):
        builder.button(text=option, callback_data=ChoiceCB(field=field.key, idx=i))
    if field.skippable:
        builder.button(text="Пропустить", callback_data=SkipCB(field=field.key))
    if not field.options and not field.skippable:
        return None
    builder.adjust(2 if len(field.options) > 3 else 1)
    return builder.as_markup()


def settings_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for field in FIELDS:
        builder.button(text=field.title, callback_data=EditCB(field=field.key))
    builder.adjust(2)
    return builder.as_markup()


def letter_keyboard(vid: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="✂️ Короче", callback_data=LetterCB(action="short", vid=vid))
    builder.button(text="👔 Официальнее", callback_data=LetterCB(action="formal", vid=vid))
    builder.button(text="😊 Живее", callback_data=LetterCB(action="lively", vid=vid))
    builder.button(text="🔄 Другой вариант", callback_data=LetterCB(action="regen", vid=vid))
    builder.button(text="✅ Отклик отправлен", callback_data=StatusCB(vid=vid, status="applied"))
    builder.adjust(3, 2)
    return builder.as_markup()


def card_keyboard(vacancy: VacancyRow, *, with_statuses: bool = False) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if vacancy.url:
        builder.button(text="🔗 Открыть вакансию", url=vacancy.url)
    if with_statuses:
        builder.button(text="✍️ Показать письмо", callback_data=LetterCB(action="show", vid=vacancy.id))
        for status, label in STATUSES.items():
            if status != vacancy.status:
                builder.button(text=label, callback_data=StatusCB(vid=vacancy.id, status=status))
        builder.adjust(1, 1, 2)
    else:
        builder.button(text="📋 Статус", callback_data=OpenCB(vid=vacancy.id))
        builder.button(text="🙈 Не подходит", callback_data=StatusCB(vid=vacancy.id, status="skipped"))
        builder.adjust(1, 2)
    return builder.as_markup()


def status_done_keyboard(vid: int, previous: str | None) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if previous:
        builder.button(text=f"↩️ Отменить ({STATUSES.get(previous, previous)})",
                       callback_data=UndoCB(vid=vid, status=previous))
    builder.button(text="📋 Все статусы", callback_data=OpenCB(vid=vid))
    builder.adjust(1)
    return builder.as_markup()


def tracker_keyboard(vacancies: list[VacancyRow]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for v in vacancies:
        emoji = STATUSES.get(v.status, "").split(" ")[0]
        label = v.title or "Без названия"
        if v.company:
            label += f" — {v.company}"
        builder.button(text=f"{emoji} {label}"[:60], callback_data=OpenCB(vid=v.id))
    builder.adjust(1)
    return builder.as_markup()


def vacancy_card(v: VacancyRow, stop_words: list[str] | None = None) -> str:
    lines = [f"<b>{escape(v.title or 'Вакансия')}</b>"]
    if v.company:
        lines.append(f"🏢 {escape(v.company)}")
    if v.salary:
        lines.append(f"💰 {escape(v.salary)}")
    lines.append(f"Статус: {STATUSES.get(v.status, v.status)}")
    if v.fit_score is not None:
        lines.append(f"\n<b>Подходит: {v.fit_score}/10</b>")
        if v.fit_summary:
            lines.append(escape(v.fit_summary))
    if v.gaps:
        lines.append("\n<b>Чего нет в резюме:</b>")
        lines.extend(f"• {escape(g)}" for g in v.gaps)
    if stop_words:
        lines.append(f"\n⚠️ <b>Стоп-слова:</b> {escape(', '.join(stop_words))}")
    text = "\n".join(lines)
    return text if len(text) < 3900 else text[:3900] + "…"


HELP = (
    "<b>Как пользоваться</b>\n\n"
    "<b>Вакансии сами:</b> настрой поиск на hh с фильтрами и пришли мне адрес страницы с результатами "
    "или пришли ссылку на Telegram-канал с вакансиями (<code>t.me/имя</code> или <code>@имя</code>). "
    "Я буду проверять их каждые полчаса и присылать подходящие вакансии с оценкой. "
    f"Подсказать запросы по резюме — в «{MENU_SEARCHES}».\n\n"
    "<b>Вакансия вручную:</b> пришли <b>ссылку</b> или <b>текст</b> (можно переслать пост из канала "
    "или нажать «Поделиться» в приложении hh).\n\n"
    "Я оценю, насколько вакансия подходит, и напишу письмо. Кнопки под письмом его перепишут. "
    "Скопируй письмо, откликнись на сайте и нажми «✅ Отклик отправлен».\n\n"
    f"{MENU_TRACKER} — все вакансии и статусы: пригласили, отказ, оффер.\n"
    f"{MENU_PROFILE} — поменять резюме, должности, тон писем и остальное.\n\n"
    "Если ссылка не открывается, просто скопируй текст вакансии и пришли сюда."
)
