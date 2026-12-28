import json

import pytest

from app.letters import finalize_letter, find_stop_words, parse_llm_json
from app.llm import pick_gemini_model, pick_openrouter_models
from app.profile import FIELDS, get_field, next_missing, parse_number, parse_text_answer
from app.resume import scrub_pii
from app.vacancy import VacancyError, find_url, parse_vacancy_html, source_of, vacancy_from_text

# --- LLM answers ----------------------------------------------------------------------------


def test_parse_llm_json_plain():
    assert parse_llm_json('{"letter": "Привет", "fit_score": 7}') == {"letter": "Привет", "fit_score": 7}


def test_parse_llm_json_fenced_with_chatter():
    raw = 'Вот ответ:\n```json\n{"letter": "Текст"}\n```'
    assert parse_llm_json(raw) == {"letter": "Текст"}


def test_parse_llm_json_garbage():
    assert parse_llm_json("просто текст письма") == {}
    assert parse_llm_json("{не json}") == {}


def test_finalize_letter_strips_placeholders_and_signs():
    letter = "Хочу у вас работать.\n\nС уважением,\n[Ваше имя]"
    assert finalize_letter(letter, "Аня") == "Хочу у вас работать.\n\nС уважением,\nАня"


def test_finalize_letter_without_name():
    assert finalize_letter("Текст письма.\n\n", None) == "Текст письма."


def test_find_stop_words():
    text = "Обязанности: холодные звонки, работа с CRM"
    assert find_stop_words(text, "холодные звонки, ИП , ") == ["холодные звонки"]
    assert find_stop_words(text, "") == []


# --- model selection ------------------------------------------------------------------------


def _gm(name, methods=("generateContent",)):
    return {"name": f"models/{name}", "supportedGenerationMethods": list(methods)}


def test_pick_gemini_prefers_newest_stable_flash():
    models = [
        _gm("gemini-2.5-flash"),
        _gm("gemini-3-flash"),
        _gm("gemini-3.5-flash-preview-05"),
        _gm("gemini-3-flash-lite"),
        _gm("gemini-3-pro"),
        _gm("gemini-3-flash-image"),
        _gm("text-embedding-004", ("embedContent",)),
    ]
    assert pick_gemini_model(models) == "gemini-3-flash"


def test_pick_gemini_falls_back_to_preview():
    assert pick_gemini_model([_gm("gemini-4-flash-preview")]) == "gemini-4-flash-preview"
    assert pick_gemini_model([_gm("gemini-3-pro")]) is None


def test_pick_openrouter_only_free_and_preferred_first():
    models = [
        {"id": "openai/gpt-x", "context_length": 100000},
        {"id": "some/model:free", "context_length": 200000},
        {"id": "google/gemma-9-27b-it:free", "context_length": 32000},
        {"id": "deepseek/deepseek-v9:free", "context_length": 64000},
        {"id": "x/image-gen:free", "architecture": {"output_modalities": ["image"]}},
    ]
    assert pick_openrouter_models(models) == [
        "google/gemma-9-27b-it:free", "deepseek/deepseek-v9:free", "some/model:free"
    ]


# --- profile --------------------------------------------------------------------------------


@pytest.mark.parametrize("text,value", [("60000", 60000), ("60 000", 60000), ("60к", 60000),
                                        ("от 75k", 75000), ("1,5 тыс", 1500)])
def test_parse_number(text, value):
    assert parse_number(text) == value


def test_parse_number_rejects():
    with pytest.raises(ValueError):
        parse_number("много")


def test_choice_and_resume_validation():
    level = get_field("level")
    assert parse_text_answer(level, "без опыта") == "Без опыта"
    with pytest.raises(ValueError):
        parse_text_answer(level, "немного")
    with pytest.raises(ValueError):
        parse_text_answer(get_field("resume"), "коротко")


def test_next_missing_counts_skipped_as_answered():
    data = {f.key: "x" for f in FIELDS}
    assert next_missing(data, FIELDS) is None
    data["salary_min"] = ""
    assert next_missing(data, FIELDS) is None
    del data["tone"]
    assert next_missing(data, FIELDS).key == "tone"


def test_onboarding_asks_only_the_name():
    assert next_missing({}).key == "name"
    assert next_missing({"name": "Аня"}) is None  # resume and the rest come later, from the profile


# --- personal data --------------------------------------------------------------------------


def test_scrub_pii():
    text = (
        "Анна Смирнова\nТелефон: +7 (000) 345-67-89, 8 000 345 67 89\n"
        "Email: candidate@example.org, Telegram @demo_candidate\nhttps://hh.ru/resume/123\n"
        "Опыт: 2019–2023 2023–2025, продажи B2B. Смирновой Анне вручили грамоту."
    )
    out = scrub_pii(text, "Анна Смирнова")
    for leaked in ("000", "example.org", "@demo_candidate", "hh.ru/resume", "Анна", "Смирнов", "Анне"):
        assert leaked not in out
    assert "2019–2023 2023–2025" in out
    assert "продажи B2B" in out


# --- vacancies ------------------------------------------------------------------------------


def test_find_url_and_source():
    assert find_url("Смотри https://hh.ru/vacancy/123456?from=x, классная") == "https://hh.ru/vacancy/123456?from=x"
    assert find_url("без ссылки") is None
    assert source_of("https://spb.hh.ru/vacancy/1") == "hh"
    assert source_of("https://www.superjob.ru/vakansii/x.html") == "superjob.ru"


def test_parse_json_ld_job_posting():
    posting = {
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "title": "Менеджер по продажам",
        "hiringOrganization": {"@type": "Organization", "name": "ООО Ромашка"},
        "baseSalary": {"@type": "MonetaryAmount", "currency": "RUR",
                       "value": {"@type": "QuantitativeValue", "minValue": 80000, "maxValue": 120000}},
        "description": "<p>Ищем менеджера.</p><ul><li>Работа с клиентами</li><li>CRM</li></ul>" + "<p>x</p>" * 30,
    }
    html = f'<html><head><script type="application/ld+json">{json.dumps(posting)}</script></head><body></body></html>'
    v = parse_vacancy_html(html, "https://hh.ru/vacancy/1")
    assert v.title == "Менеджер по продажам"
    assert v.company == "ООО Ромашка"
    assert v.salary == "80 000 – 120 000 ₽"
    assert "• Работа с клиентами" in v.description
    assert v.source == "hh"


def test_parse_hh_data_qa():
    description = "Обязанности: звонить клиентам и вести сделки в CRM. " * 5
    html = (
        '<html><body><h1 data-qa="vacancy-title">Аккаунт-менеджер</h1>'
        '<a data-qa="vacancy-company-name">Компания Икс</a>'
        '<span data-qa="vacancy-salary">от 90 000 ₽ на руки</span>'
        f'<div data-qa="vacancy-description"><p>{description}</p></div></body></html>'
    )
    v = parse_vacancy_html(html, "https://hh.ru/vacancy/2")
    assert (v.title, v.company, v.salary) == ("Аккаунт-менеджер", "Компания Икс", "от 90 000 ₽ на руки")
    assert v.description.startswith("Обязанности")


def test_parse_generic_page_and_empty_page():
    body = "Требуется бариста в кофейню. График 2/2, обучение, дружная команда. " * 4
    html = f"<html><head><title>Бариста</title><script>var x=1</script></head><body><main>{body}</main></body></html>"
    v = parse_vacancy_html(html, "https://example.com/job")
    assert v.title == "Бариста"
    assert "var x" not in v.description
    with pytest.raises(VacancyError):
        parse_vacancy_html("<html><body>Нет</body></html>", "https://example.com/")


def test_vacancy_from_text():
    v = vacancy_from_text("Менеджер по продажам\n\nОписание вакансии...", url=None)
    assert v.title == "Менеджер по продажам"
    assert v.source == "text"
