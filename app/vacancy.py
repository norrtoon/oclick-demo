"""Turning a link or pasted text into a vacancy: title, company, salary and description."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from app.resume import normalize

MAX_DESCRIPTION = 12_000
MAX_PAGE_BYTES = 3 * 1024 * 1024
MAX_REDIRECTS = 5
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)

_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.IGNORECASE)


class VacancyError(Exception):
    def __init__(self, message: str = "", status: int | None = None) -> None:
        super().__init__(message)
        self.status = status  # HTTP status when the site refused


@dataclass
class Vacancy:
    description: str
    url: str | None = None
    source: str | None = None
    title: str | None = None
    company: str | None = None
    salary: str | None = None


def find_url(text: str) -> str | None:
    match = _URL_RE.search(text or "")
    return match.group(0).rstrip(".,;:!?") if match else None


_HH_VACANCY = re.compile(r"^/vacancy/(\d+)")


def finder_id(url: str) -> int | None:
    parsed = urlparse(url)
    if parsed.hostname in ("finder.work", "www.finder.work"):
        match = re.fullmatch(r"/vacancies/([0-9]{1,15})/?", parsed.path)
        if match:
            return int(match[1])
    return None


def canonical_url(url: str) -> str:
    """One spelling per hh vacancy (spb.hh.ru/vacancy/1?from=x -> https://hh.ru/vacancy/1) so repeats are caught."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if key := finder_id(url):
        return f"https://finder.work/vacancies/{key}"
    match = _HH_VACANCY.match(parsed.path)
    if (host == "hh.ru" or host.endswith(".hh.ru")) and match:
        return f"https://hh.ru/vacancy/{match.group(1)}"
    return url


def source_of(url: str | None) -> str | None:
    if not url:
        return None
    host = (urlparse(url).hostname or "").lower()
    host = host.removeprefix("www.")
    if host.endswith("hh.ru") or host.endswith("headhunter.ru"):
        return "hh"
    return host or None


def vacancy_from_text(text: str, url: str | None = None) -> Vacancy:
    body = normalize(text)
    first_line = next((line.strip() for line in body.splitlines() if line.strip()), "")
    title = first_line[:120] if first_line else None
    return Vacancy(description=body[:MAX_DESCRIPTION], url=url, source=source_of(url) or "text", title=title)


# --- HTML parsing ----------------------------------------------------------------------------

def _html_to_text(html: str) -> str:
    soup = BeautifulSoup(html, "lxml")
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for block in soup.find_all(["p", "li", "div", "h1", "h2", "h3", "h4", "tr"]):
        block.insert_after("\n")
    for li in soup.find_all("li"):
        li.insert_before("• ")
    return normalize(soup.get_text())


def _format_salary(base: object) -> str | None:
    if not isinstance(base, dict):
        return None
    currency = base.get("currency") or ""
    value = base.get("value")
    lo = hi = None
    if isinstance(value, dict):
        lo, hi = value.get("minValue"), value.get("maxValue")
        if lo is None and hi is None:
            lo = value.get("value")
    elif isinstance(value, (int, float, str)):
        lo = value

    def fmt(v: object) -> str:
        try:
            return f"{int(float(v)):,}".replace(",", " ")
        except (TypeError, ValueError):
            return str(v)

    if lo is not None and hi is not None and lo != hi:
        text = f"{fmt(lo)} – {fmt(hi)}"
    elif lo is not None:
        text = f"от {fmt(lo)}"
    elif hi is not None:
        text = f"до {fmt(hi)}"
    else:
        return None
    currency = {"RUR": "₽", "RUB": "₽"}.get(str(currency).upper(), currency)
    return f"{text} {currency}".strip()


def _find_job_posting(soup: BeautifulSoup) -> dict | None:
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except (ValueError, TypeError):
            continue
        stack = [data]
        while stack:
            item = stack.pop()
            if isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, dict):
                kind = item.get("@type")
                if kind == "JobPosting" or (isinstance(kind, list) and "JobPosting" in kind):
                    return item
                if "@graph" in item:
                    stack.append(item["@graph"])
    return None


def _text_of(soup: BeautifulSoup, selector: str) -> str | None:
    node = soup.select_one(selector)
    if node is None:
        return None
    text = normalize(node.get_text(" "))
    return text or None


def parse_vacancy_html(html: str, url: str) -> Vacancy:
    soup = BeautifulSoup(html, "lxml")
    title = company = salary = description = None

    posting = _find_job_posting(soup)
    if posting:
        title = posting.get("title")
        org = posting.get("hiringOrganization")
        if isinstance(org, dict):
            company = org.get("name")
        salary = _format_salary(posting.get("baseSalary"))
        if posting.get("description"):
            description = _html_to_text(str(posting["description"]))

    # hh.ru marks the parts of a vacancy page with data-qa attributes.
    title = title or _text_of(soup, '[data-qa="vacancy-title"]')
    company = company or _text_of(soup, '[data-qa="vacancy-company-name"]')
    salary = salary or _text_of(soup, '[data-qa="vacancy-salary"]')
    if not description:
        node = soup.select_one('[data-qa="vacancy-description"]')
        if node is not None:
            description = _html_to_text(str(node))

    if not title:
        og = soup.find("meta", property="og:title")
        title = (og.get("content") if og else None) or (soup.title.string if soup.title else None)

    if not description:
        for tag in soup(["script", "style", "noscript", "header", "footer", "nav", "aside", "form", "svg"]):
            tag.decompose()
        main = soup.find("main") or soup.find("article") or soup.body or soup
        description = normalize(main.get_text("\n"))

    if not description or len(description) < 100:
        raise VacancyError("На странице не нашлось текста вакансии.")

    return Vacancy(
        description=description[:MAX_DESCRIPTION],
        url=url,
        source=source_of(url),
        title=normalize(title)[:200] if title else None,
        company=normalize(company)[:200] if company else None,
        salary=normalize(salary)[:100] if salary else None,
    )


# --- fetching -------------------------------------------------------------------------------

async def _check_public(url: str) -> None:
    """Refuse URLs that point at the server itself or a private network."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise VacancyError("Это не похоже на ссылку на сайт.")
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(parsed.hostname, None, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise VacancyError("Сайт по ссылке не найден.") from exc
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if not address.is_global:
            raise VacancyError("Эту ссылку открыть нельзя.")


async def fetch_vacancy(client: httpx.AsyncClient, url: str) -> Vacancy:
    if key := finder_id(url):
        from app.finder import details

        return await details(client, key)
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        await _check_public(current)
        try:
            response = await client.get(
                current,
                headers={"User-Agent": USER_AGENT, "Accept-Language": "ru-RU,ru;q=0.9"},
                follow_redirects=False,
                timeout=20,
            )
        except httpx.HTTPError as exc:
            raise VacancyError("Сайт не ответил.") from exc
        if response.is_redirect and response.headers.get("location"):
            current = urljoin(current, response.headers["location"])
            continue
        break
    else:
        raise VacancyError("Слишком много перенаправлений.")

    if response.status_code != 200:
        raise VacancyError(f"Сайт ответил ошибкой {response.status_code}.", response.status_code)
    if len(response.content) > MAX_PAGE_BYTES:
        raise VacancyError("Страница слишком большая.")
    content_type = response.headers.get("content-type", "")
    if "html" not in content_type and "text" not in content_type:
        raise VacancyError("По ссылке не веб-страница.")
    return parse_vacancy_html(response.text, url)
