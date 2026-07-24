import asyncio
import json
import unicodedata
from dataclasses import dataclass

import aiohttp

from config import MY_RESUME_SUMMARY, OLLAMA_MODEL, OLLAMA_URL


@dataclass(frozen=True)
class VacancyAnalysis:
    suitable: bool
    reason: str


class AIServiceError(RuntimeError):
    """The AI service did not produce a response that is safe to use."""


MODEL_TIMEOUT_SECONDS = 30
MAX_PROMPT_BYTES = 300_000
MAX_RESPONSE_BYTES = 256_000
MAX_VACANCY_TEXT_CHARS = 100_000


PROFILE_EVIDENCE = {
    "fmcg_leadership": "18 лет в продажах и FMCG",
    "key_accounts": "работа с федеральными ключевыми клиентами",
    "jbp": "Joint Business Planning и коммерческие переговоры",
    "sales_growth": "рост продаж клиентов более чем на 40% в 2023–2025 годах",
    "trade_budget": "управление трейд-маркетинговым бюджетом свыше 150 млн рублей",
}


def _bounded_input(value: str, label: str) -> str:
    if not isinstance(value, str):
        raise AIServiceError("%s должно быть строкой" % label)
    normalized = unicodedata.normalize("NFKC", value)
    normalized = "".join(
        character
        for character in normalized
        if character in "\n\t"
        or unicodedata.category(character) not in ("Cc", "Cf", "Cs")
    ).strip()
    if len(normalized) > MAX_VACANCY_TEXT_CHARS:
        raise AIServiceError("%s превышает безопасный размер" % label)
    return normalized


def build_analysis_prompt(vacancy_title: str, vacancy_description: str) -> str:
    vacancy_title = _bounded_input(vacancy_title, "Название вакансии")
    vacancy_description = _bounded_input(
        vacancy_description, "Описание вакансии"
    )
    return f"""
Ты оцениваешь вакансии для руководителя по ключевым клиентам и коммерческого
лидера. Целевые роли: senior key-account, National KAM, Group KAM, Head of Key
Accounts, Commercial Development Manager, директор или заместитель директора по
продажам. У кандидата сильная коммерческая экспертиза в FMCG, переговорах с
федеральными клиентами, Joint Business Planning, торговых инвестициях,
категорийных инициативах и управлении командами.

Профиль кандидата:
{MY_RESUME_SUMMARY}

Вакансия:
Название: {vacancy_title}
Описание: {vacancy_description}

Считай вакансию подходящей, если для неё релевантны коммерческое лидерство,
работа с ключевыми клиентами, продажи, переговоры, развитие клиентов или
управление коммерческой функцией. Не отклоняй вакансию только из-за другой
отрасли, если опыт кандидата переносим. Отклоняй нерелевантные функции и
отрасли, когда такой переносимый опыт не требуется.

Ответь только корректным JSON без Markdown и дополнительных полей:
{{"suitable": true, "reason": "Краткая причина на русском языке"}}
""".strip()


def build_cover_letter_prompt(vacancy_title: str, vacancy_description: str) -> str:
    vacancy_title = _bounded_input(vacancy_title, "Название вакансии")
    vacancy_description = _bounded_input(
        vacancy_description, "Описание вакансии"
    )
    return f"""
Напиши персональное сопроводительное письмо для отклика на вакансию.

Профиль кандидата:
{MY_RESUME_SUMMARY}

Вакансия:
Название: {vacancy_title}
Описание: {vacancy_description}

Строгие правила:
1. Пиши только на русском языке, живо, профессионально и без вводных фраз.
2. Выбери ровно две или три наиболее релевантные факта из профиля кандидата и
   свяжи их с требованиями вакансии.
3. Не придумывай опыт, достижения, компании, навыки, образование, ссылки или
   требования вакансии, которых нет в исходных данных.
4. Не упоминай нерелевантные технические проекты, стек разработки или ИИ.
5. Верни JSON: {{"evidence_ids":["ровно 2-3 id"],"letter":"текст"}}.
6. evidence_ids выбирай только из: {", ".join(PROFILE_EVIDENCE)}.
7. Последняя строка letter — «Станислав Городилов».
""".strip()


async def _call_ollama(prompt: str) -> str:
    if not isinstance(prompt, str) or not prompt.strip():
        raise AIServiceError("Пустой запрос к AI-сервису")
    if len(prompt.encode("utf-8")) > MAX_PROMPT_BYTES:
        raise AIServiceError("Запрос к AI-сервису превышает безопасный размер")
    payload = {"model": OLLAMA_MODEL, "prompt": prompt, "stream": False}
    timeout = aiohttp.ClientTimeout(total=MODEL_TIMEOUT_SECONDS)

    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(OLLAMA_URL, json=payload) as response:
                response.raise_for_status()
                if (
                    response.content_length is not None
                    and response.content_length > MAX_RESPONSE_BYTES
                ):
                    raise AIServiceError(
                        "Ответ AI-сервиса превышает безопасный размер"
                    )
                chunks = []
                total = 0
                async for chunk in response.content.iter_chunked(16_384):
                    total += len(chunk)
                    if total > MAX_RESPONSE_BYTES:
                        raise AIServiceError(
                            "Ответ AI-сервиса превышает безопасный размер"
                        )
                    chunks.append(chunk)
                data = json.loads(b"".join(chunks).decode("utf-8"))
    except AIServiceError:
        raise
    except Exception as exc:
        raise AIServiceError("Не удалось получить ответ от AI-сервиса") from exc

    text = data.get("response") if isinstance(data, dict) else None
    if not isinstance(text, str) or not text.strip():
        raise AIServiceError("AI-сервис вернул пустой или некорректный ответ")
    if len(text.encode("utf-8")) > MAX_RESPONSE_BYTES:
        raise AIServiceError("Ответ AI-сервиса превышает безопасный размер")
    return text.strip()


async def _request_model(prompt: str) -> str:
    try:
        return await asyncio.wait_for(
            _call_ollama(prompt), timeout=MODEL_TIMEOUT_SECONDS
        )
    except AIServiceError:
        raise
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError, TypeError) as exc:
        raise AIServiceError("Не удалось получить ответ от AI-сервиса") from exc


async def analyze_vacancy(vacancy_title: str, vacancy_description: str) -> VacancyAnalysis:
    raw = await _request_model(build_analysis_prompt(vacancy_title, vacancy_description))
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or set(data) != {"suitable", "reason"}:
            raise TypeError("Ответ модели должен быть JSON-объектом")

        suitable = data["suitable"]
        reason = data["reason"]
        if type(suitable) is not bool:
            raise TypeError("Поле suitable должно быть булевым")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("Поле reason должно быть непустой строкой")

        return VacancyAnalysis(suitable, reason.strip())
    except (ValueError, KeyError, TypeError) as exc:
        raise AIServiceError("Некорректный ответ модели при анализе вакансии") from exc


async def generate_cover_letter(vacancy_title: str, vacancy_description: str) -> str:
    raw = await _request_model(build_cover_letter_prompt(vacancy_title, vacancy_description))
    try:
        payload, _ = _parse_json_payload(raw)
        if set(payload) != {"evidence_ids", "letter"}:
            raise ValueError("unexpected fields")
        evidence_ids = payload["evidence_ids"]
        letter = payload["letter"]
        if not isinstance(evidence_ids, list) or not 2 <= len(evidence_ids) <= 3:
            raise ValueError("evidence IDs")
        if len(set(evidence_ids)) != len(evidence_ids) or not all(item in PROFILE_EVIDENCE for item in evidence_ids):
            raise ValueError("unknown evidence")
        if not isinstance(letter, str) or len(letter) > 3_000:
            raise TypeError("letter")
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise AIServiceError(
            "Некорректный или неподтвержденный ответ модели для письма"
        ) from exc
    rendered = render_evidenced_cover_letter(evidence_ids)
    validate_cover_letter(rendered)
    return rendered


def _parse_json_payload(raw: str) -> tuple[dict, bool]:
    """Parse one strict JSON object; prose wrappers fail closed."""

    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("empty JSON payload")
    if len(raw.encode("utf-8")) > MAX_RESPONSE_BYTES:
        raise ValueError("JSON payload exceeds the safe limit")
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise TypeError("JSON payload must be an object")
    return payload, False


def render_evidenced_cover_letter(evidence_ids: list[str]) -> str:
    """Render factual claims solely from approved evidence, never model prose."""
    facts = "; ".join(PROFILE_EVIDENCE[item] for item in evidence_ids)
    return (
        "Буду рад обсудить, как мой релевантный опыт может быть полезен вашей команде: "
        f"{facts}.\nСтанислав Городилов"
    )


def validate_cover_letter(letter: str) -> None:
    """Reject unsafe model output before it can be persisted or submitted."""
    text = str(letter or "").strip()
    if not text or len(text) > 3_000:
        raise AIServiceError("Некорректная длина сопроводительного письма")
    if not text.endswith("Станислав Городилов"):
        raise AIServiceError("Сопроводительное письмо не содержит обязательную подпись")
    alphabetic = [character for character in text if character.isalpha()]
    cyrillic = [
        character for character in alphabetic if "А" <= character.upper() <= "Я"
    ]
    if len(cyrillic) < 10 or len(cyrillic) * 2 < len(alphabetic):
        raise AIServiceError("Сопроводительное письмо должно быть на русском языке")
    lowered = text.lower()
    banned = ("developer", "разработчик", "visionforge", "github", "евгений", "google", "microsoft", "amazon", "python", "typescript")
    if any(marker in lowered for marker in banned):
        raise AIServiceError("Сопроводительное письмо содержит неподтвержденное утверждение")
    for claim in __import__("re").findall(r"\b\d{1,4}%", text):
        if claim not in {"40%", "3%"}:
            raise AIServiceError("Сопроводительное письмо содержит неподтвержденный показатель")
    if any(marker in lowered for marker in ("10 лет", "3x", "в три раза")):
        raise AIServiceError("Сопроводительное письмо содержит неподтвержденный факт")


async def is_vacancy_suitable(vacancy_title: str, vacancy_description: str) -> bool:
    """Compatibility wrapper for callers that only need the suitability flag."""
    return (await analyze_vacancy(vacancy_title, vacancy_description)).suitable
