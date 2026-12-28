"""The questionnaire: one registry drives both first-run onboarding and later edits."""

from __future__ import annotations

import re
from dataclasses import dataclass
from html import escape
from typing import Any, Literal

Kind = Literal["text", "choice", "multi", "number", "resume"]

MIN_RESUME_CHARS = 300


@dataclass(frozen=True)
class Field:
    key: str
    title: str
    question: str
    kind: Kind = "text"
    options: tuple[str, ...] = ()
    skippable: bool = False


FIELDS: tuple[Field, ...] = (
    Field("name", "Имя для подписи",
          "Как тебя зовут? Имя подставлю в подпись письма. В нейросеть оно не отправляется."),
    Field("grammar", "Род в письме",
          "Как писать о себе в письме?", "choice", ("«я работала»", "«я работал»")),
    Field("roles", "Должности",
          "Какие должности ищешь? Можно несколько через запятую.\n"
          "<i>Например: менеджер по продажам, аккаунт-менеджер</i>"),
    Field("directions", "Направления",
          "Какие направления подходят? Все выбранные оцениваю наравне.\n"
          "<i>Можно нажать кнопку или написать несколько через запятую.</i>", "multi",
          ("Поддержка", "Call-центр", "Продажи", "Все три"), skippable=True),
    Field("level", "Опыт",
          "Сколько у тебя опыта по этим должностям?", "choice",
          ("Без опыта", "До 1 года", "1–3 года", "3–6 лет", "Больше 6 лет")),
    Field("location", "Город", "В каком городе ищешь работу?"),
    Field("work_format", "Формат работы",
          "Какой формат работы подходит?", "choice", ("Офис", "Удалёнка", "Гибрид", "Неважно")),
    Field("salary_min", "Минимальная зарплата",
          "Минимальная зарплата на руки, в рублях?\n<i>Например: 60000 или 60к</i>", "number", skippable=True),
    Field("stop_words", "Стоп-слова",
          "Стоп-слова через запятую: если они есть в вакансии, я предупрежу.\n"
          "<i>Например: холодные звонки, без оформления, ИП</i>", skippable=True),
    Field("resume", "Резюме",
          "Пришли резюме: текстом, файлом PDF или DOCX.\n"
          "<i>Можно просто скопировать текст со своей страницы резюме на hh.</i>", "resume"),
    Field("tone", "Тон письма",
          "Какой тон письма тебе ближе?", "choice", ("Деловой", "Нейтральный", "Живой")),
    Field("length", "Длина письма",
          "Какой длины письма?", "choice", ("Короткое (4–6 предложений)", "Среднее (7–10 предложений)")),
    Field("sample_letter", "Пример своего письма",
          "Если есть своё удачное сопроводительное письмо — пришли его, я подстроюсь под твой стиль.",
          skippable=True),
    Field("extra", "Что ещё учесть",
          "Что ещё важно учесть в письмах? Например, чем хочешь заниматься, готовность к переезду.",
          skippable=True),
)

_BY_KEY = {f.key: f for f in FIELDS}
DIRECTIONS = ("Поддержка", "Call-центр", "Продажи")
ALL_DIRECTIONS = "Все три"


def directions(data: dict[str, Any]) -> list[str]:
    """The chosen job directions, in a fixed order. Stored as a comma-separated string."""
    parts = {p.strip().lower() for p in str(data.get("directions") or "").split(",")}
    if ALL_DIRECTIONS.lower() in parts:
        return list(DIRECTIONS)
    return [d for d in DIRECTIONS if d.lower() in parts]


def wanted_jobs(data: dict[str, Any]) -> str:
    """What the person is looking for, for prompts: directions (all equal) and their own job titles."""
    chosen = directions(data)
    lines = []
    if chosen:
        about = {"Поддержка": "поддержка клиентов и техподдержка (чаты, почта, звонки)",
                 "Call-центр": "оператор call-центра", "Продажи": "продажи и работа с клиентами"}
        lines.append("Направления, все подходят наравне: " + "; ".join(about[d] for d in chosen))
    if data.get("roles") or not chosen:
        lines.append(f"{'Также ищет' if chosen else 'Ищет'} должности: {data.get('roles') or '—'}")
    return "\n".join(lines)


def get_field(key: str) -> Field:
    return _BY_KEY[key]


# First run asks only these; the rest (resume included) is filled in later from the profile.
ONBOARDING: tuple[Field, ...] = tuple(f for f in FIELDS if f.key == "name")


def next_missing(data: dict[str, Any], fields: tuple[Field, ...] = ONBOARDING) -> Field | None:
    """The first field not yet answered. A skipped field is stored as "" and counts as answered."""
    for field in fields:
        if data.get(field.key) is None:
            return field
    return None


def parse_number(text: str) -> int:
    """'60000', '60 000', '60к', '60k', '60 тыс' -> 60000."""
    cleaned = text.lower().replace(" ", " ").strip()
    match = re.search(r"(\d[\d\s]*[.,]?\d*)\s*(к|k|тыс)?", cleaned)
    if not match:
        raise ValueError("Не вижу числа. Напиши сумму цифрами, например 60000.")
    number = float(match.group(1).replace(" ", "").replace(",", "."))
    if match.group(2):
        number *= 1000
    value = int(number)
    if value <= 0 or value > 10_000_000:
        raise ValueError("Сумма выглядит странно. Напиши, например, 60000.")
    return value


def parse_text_answer(field: Field, text: str) -> Any:
    text = text.strip()
    if field.kind == "number":
        return parse_number(text)
    if field.kind == "choice":
        for option in field.options:
            if text.lower() == option.lower():
                return option
        raise ValueError("Выбери вариант кнопкой ниже.")
    if field.kind == "multi":
        chosen = directions({"directions": text})
        if not chosen:
            raise ValueError("Выбери вариант кнопкой ниже или напиши несколько через запятую.")
        return ", ".join(chosen)
    if field.kind == "resume" and len(text) < MIN_RESUME_CHARS:
        raise ValueError(
            "Это слишком коротко для резюме. Пришли полный текст или файл PDF/DOCX."
        )
    if not text:
        raise ValueError("Пустой ответ. Напиши текстом.")
    return text[:20_000]


def format_value(field: Field, value: Any) -> str:
    if value is None:
        return "—"
    if value == "":
        return "не указано"
    if field.kind == "number":
        return f"{int(value):,}".replace(",", " ") + " ₽"
    if field.kind == "resume":
        return f"загружено, {len(str(value))} символов"
    text = str(value)
    return text if len(text) <= 80 else text[:77] + "…"


def profile_summary(data: dict[str, Any]) -> str:
    lines = ["<b>Твой профиль</b>"]
    for field in FIELDS:
        lines.append(f"• {escape(field.title)}: {escape(format_value(field, data.get(field.key)))}")
    return "\n".join(lines)
