"""Validated, local runtime filters shared by the searcher and Telegram UI."""

import json
import re
from pathlib import Path
from typing import Any, Dict, Optional

from config import MIN_SALARY_RUB, SEARCH_QUERIES


FILTERS_PATH = Path(__file__).with_name("filters.json")
DEFAULT_BLOCKED_MARKERS = [
    "электрик", "электромонтер", "маркетолог", "маркетинг", "smm", "seo",
    "бухгалтер", "юрист", "врач", "программист", "разработчик",
    "младший", "junior", "стажер", "intern",
]
DEFAULT_ALLOWED_MARKERS = [
    "продаж", "sales", "key account", "key-account", "ключев", "коммерчес",
    "business development", "развития бизнеса", "развитие клиентов",
    "national kam", "group kam", "kam", "account group",
]


def default_filters() -> dict[str, Any]:
    return {
        "search_queries": list(SEARCH_QUERIES),
        "min_salary_rub": int(MIN_SALARY_RUB),
        "allowed_markers": list(DEFAULT_ALLOWED_MARKERS),
        "blocked_markers": list(DEFAULT_BLOCKED_MARKERS),
    }


def _normalise_list(value: Any, fallback: list[str]) -> list[str]:
    if not isinstance(value, list):
        return list(fallback)
    result = []
    for item in value:
        text = str(item).strip()
        if text and text.lower() not in {entry.lower() for entry in result}:
            result.append(text[:120])
    return result or list(fallback)


def validate_filters(value: Any) -> dict[str, Any]:
    defaults = default_filters()
    data = value if isinstance(value, dict) else {}
    try:
        salary = int(data.get("min_salary_rub", defaults["min_salary_rub"]))
    except (TypeError, ValueError):
        salary = defaults["min_salary_rub"]
    salary = max(0, min(salary, 10_000_000))
    return {
        "search_queries": _normalise_list(data.get("search_queries"), defaults["search_queries"]),
        "min_salary_rub": salary,
        "allowed_markers": _normalise_list(data.get("allowed_markers"), defaults["allowed_markers"]),
        "blocked_markers": _normalise_list(data.get("blocked_markers"), defaults["blocked_markers"]),
    }


def load_filters() -> dict[str, Any]:
    try:
        data = json.loads(FILTERS_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return default_filters()
    return validate_filters(data)


def save_filters(value: Any) -> dict[str, Any]:
    data = validate_filters(value)
    FILTERS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return data


def reset_filters() -> dict[str, Any]:
    return save_filters(default_filters())


def is_title_relevant(title: str, filters: Optional[Dict[str, Any]] = None) -> bool:
    data = validate_filters(filters or load_filters())
    lowered = re.sub(r"\s+", " ", str(title or "").strip().lower())
    if not lowered:
        return False
    if any(marker.lower() in lowered for marker in data["blocked_markers"]):
        return False
    return any(marker.lower() in lowered for marker in data["allowed_markers"])


def format_filters(filters: Optional[Dict[str, Any]] = None) -> str:
    data = validate_filters(filters or load_filters())
    queries = "\n".join(f"• {item}" for item in data["search_queries"])
    allowed = ", ".join(data["allowed_markers"])
    blocked = ", ".join(data["blocked_markers"])
    return (
        "⚙️ <b>Активные фильтры</b>\n\n"
        f"<b>Минимальная зарплата:</b> {data['min_salary_rub']:,} руб.\n"
        f"<b>Поисковые запросы:</b>\n{queries}\n\n"
        f"<b>Разрешённые маркеры должности:</b> {allowed}\n"
        f"<b>Блокируемые маркеры:</b> {blocked}"
    )
