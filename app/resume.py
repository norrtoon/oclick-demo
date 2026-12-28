"""Resume files to text, and scrubbing personal data before anything goes to a language model."""

from __future__ import annotations

import io
import re

from docx import Document
from pypdf import PdfReader

MAX_FILE_BYTES = 10 * 1024 * 1024


class ResumeError(ValueError):
    pass


def extract_text(filename: str, data: bytes) -> str:
    if len(data) > MAX_FILE_BYTES:
        raise ResumeError("Файл больше 10 МБ. Пришли файл поменьше или текст.")
    name = (filename or "").lower()
    try:
        if name.endswith(".pdf"):
            reader = PdfReader(io.BytesIO(data))
            text = "\n".join(page.extract_text() or "" for page in reader.pages)
        elif name.endswith(".docx"):
            doc = Document(io.BytesIO(data))
            parts = [p.text for p in doc.paragraphs]
            for table in doc.tables:
                for row in table.rows:
                    parts.append(" | ".join(cell.text for cell in row.cells))
            text = "\n".join(parts)
        elif name.endswith((".txt", ".md")):
            text = data.decode("utf-8", errors="replace")
        else:
            raise ResumeError("Поддерживаются PDF, DOCX и TXT. Или пришли резюме текстом.")
    except ResumeError:
        raise
    except Exception as exc:  # broken or encrypted files
        raise ResumeError("Не получилось прочитать файл. Пришли другой файл или текст.") from exc
    text = normalize(text)
    if not text:
        raise ResumeError(
            "В файле не нашлось текста — возможно, это скан. Пришли резюме текстом или DOCX."
        )
    return text


def normalize(text: str) -> str:
    text = text.replace("\r\n", "\n").replace(" ", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text)
    return text.strip()


_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_URL = re.compile(r"(?:https?://|www\.)\S+|\b(?:t\.me|vk\.com|wa\.me)/\S+", re.IGNORECASE)
_HANDLE = re.compile(r"(?<![\w@])@[A-Za-z0-9_]{4,}")
_PHONE_RU = re.compile(r"(?<!\d)(?:\+7|8|7)[\s\-(]*\d{3}[\s\-)]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}(?!\d)")
_PHONE_INTL = re.compile(r"(?<!\d)\+\d[\d\s\-()]{8,16}\d(?!\d)")
# A resume usually opens with the full name: two or three capitalised words alone on a line.
_NAME_LINE = re.compile(r"^\s*(?:[A-ZА-ЯЁ][a-zа-яё]+(?:-[A-ZА-ЯЁ][a-zа-яё]+)?\s+){1,2}[A-ZА-ЯЁ][a-zа-яё]+\s*$")


def _drop_name_line(text: str) -> str:
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if line.strip():
            if _NAME_LINE.match(line):
                lines[i] = "[имя]"
            break
    return "\n".join(lines)


def scrub_pii(text: str, name: str | None = None) -> str:
    """Remove contacts and the person's name. Kept text is enough to write a letter."""
    text = _drop_name_line(text)
    text = _EMAIL.sub("[email]", text)
    text = _URL.sub("[ссылка]", text)
    text = _PHONE_RU.sub("[телефон]", text)
    text = _PHONE_INTL.sub("[телефон]", text)
    text = _HANDLE.sub("[контакт]", text)
    if name:
        for token in re.findall(r"[\wЁё-]{2,}", name):
            # Cut the ending so other cases match too: Анна -> Анн(а|е|ой), Смирнова -> Смирнов(ой).
            stem = token[:-1] if len(token) >= 4 else token
            text = re.sub(rf"(?<![\w]){re.escape(stem)}\w{{0,3}}(?![\w])", "[имя]", text, flags=re.IGNORECASE)
    return text
