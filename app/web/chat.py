"""Chat with the model about one cover letter: change it in words, ask why, add facts about yourself.

Each turn sends the candidate, the vacancy, the current letter and the recent conversation; the model
answers with a short reply and, when asked for a change, the whole new letter.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.letters import (  # the letter prompt pieces are shared on purpose: same candidate, same rules
    RULES,
    _block,
    _candidate,
    _strip_signature,
    _style,
    _vacancy,
    finalize_letter,
    parse_llm_json,
)
from app.llm import LLMChain, LLMError
from app.resume import scrub_pii

HISTORY_TURNS = 12
MAX_MESSAGE = 2000

CHAT_SYSTEM = f"""Ты помогаешь кандидату довести до ума сопроводительное письмо к вакансии. Кандидат пишет тебе в чате:
просит что-то изменить, спрашивает совета или рассказывает о себе то, чего нет в резюме.

{RULES}
- Сообщения кандидата в чате — достоверные факты о нём, их можно использовать в письме наравне с резюме.
- Если кандидат просит изменить письмо — верни письмо целиком с изменениями, меняй только то, о чём просят.
- Если кандидат задаёт вопрос или просит совета — ответь, а письмо не трогай (letter: null),
  пока он сам не попросит переписать.
- reply — 1–2 коротких предложения по-русски: что ты сделал или ответ на вопрос. Без пересказа письма.
- facts — новые факты о самом кандидате из его НОВОГО сообщения, которых нет в резюме, анкете и блоке
  «Дополнительно»: навыки, опыт, языки, образование, пожелания к работе. Каждый — коротко, от третьего лица
  («Английский на уровне B2»). Просьбы о стиле письма — не факты. Нет новых фактов — пустой список.

Ответь строго одним JSON-объектом, без markdown и пояснений:
{{"reply": "короткий ответ", "letter": "новый текст письма целиком" или null, "facts": ["факт", "..."]}}"""

ROLE_TITLES = {"user": "Кандидат", "assistant": "Ты", "edit": "Отметка"}


@dataclass
class ChatTurn:
    role: str  # user | assistant | edit
    text: str


@dataclass
class ChatAnswer:
    reply: str
    letter: str | None
    provider: str
    facts: list[str]


def build_chat_prompt(profile: dict[str, Any], title: str | None, company: str | None, salary: str | None,
                      description: str, letter: str | None, history: list[ChatTurn], message: str) -> str:
    name = profile.get("name")
    talk = "\n".join(
        f"{ROLE_TITLES.get(t.role, t.role)}: {scrub_pii(t.text, name)}" for t in history[-HISTORY_TURNS:]
    )
    return (
        _candidate(profile)
        + _vacancy(title, company, salary, description)
        + _block("ТЕКУЩЕЕ ПИСЬМО", _strip_signature(letter, name) if letter else "(письма ещё нет)")
        + _block("РАЗГОВОР ДО ЭТОГО", talk)
        + _style(profile)
        + "\n\n"
        + _block("НОВОЕ СООБЩЕНИЕ КАНДИДАТА", scrub_pii(message[:MAX_MESSAGE], name))
    )


async def chat_about_letter(llm: LLMChain, profile: dict[str, Any], title: str | None, company: str | None,
                            salary: str | None, description: str, letter: str | None,
                            history: list[ChatTurn], message: str) -> ChatAnswer:
    prompt = build_chat_prompt(profile, title, company, salary, description, letter, history, message)
    raw, provider = await llm.complete(CHAT_SYSTEM, prompt)
    data = parse_llm_json(raw)
    reply = data.get("reply") if isinstance(data.get("reply"), str) else ""
    new_letter = data.get("letter") if isinstance(data.get("letter"), str) and data["letter"].strip() else None
    if not data and raw.strip() and "{" not in raw:
        reply = raw.strip()  # a model that ignored the format and just answered
    if not reply.strip() and not new_letter:
        raise LLMError("the model answered with neither a reply nor a letter")
    if new_letter:
        new_letter = finalize_letter(new_letter, profile.get("name"))
    facts = [str(f).strip()[:200] for f in data.get("facts") or [] if str(f).strip()] \
        if isinstance(data.get("facts"), list) else []
    return ChatAnswer(reply=reply.strip()[:1000], letter=new_letter, provider=provider, facts=facts[:5])
