from dataclasses import dataclass
import re
import unicodedata
from typing import Iterable, Optional, Tuple


RETRYABLE_DISCOVERY_FAILURE_CODES = frozenset(
    {
        "hh_detail_failed",
        "hh_detail_retryable",
        "hh_detail_timeout",
        "hh_detail_transport",
        "hh_request_limited",
    }
)


@dataclass(frozen=True)
class SalaryData:
    lower: Optional[int]
    upper: Optional[int]
    currency: Optional[str]
    display: str
    period: Optional[str] = "monthly"


@dataclass(frozen=True)
class VacancyData:
    job_id: str
    title: str
    url: str
    employer: str
    salary: Optional[SalaryData]
    location: str
    description: str
    work_format: Optional[str] = None


@dataclass(frozen=True)
class VacancyDiscoveryFailure:
    job_id: str
    title: str
    url: str
    failure_code: str


@dataclass(frozen=True)
class VacancyDiscoveryBatch:
    records: Tuple[VacancyData, ...]
    failures: Tuple[VacancyDiscoveryFailure, ...] = ()


def is_retryable_discovery_failure_code(value: str) -> bool:
    return value in RETRYABLE_DISCOVERY_FAILURE_CODES


def is_salary_eligible(
    salary: Optional[SalaryData],
    minimum_rub: int,
    *,
    include_without_salary: bool = True,
) -> bool:
    """Apply only comparable monthly RUB salary, honoring the explicit null policy."""

    if salary is None:
        return include_without_salary
    if salary.currency not in ("RUR", "RUB") or salary.period != "monthly":
        return True
    if salary.upper is not None:
        return salary.upper >= minimum_rub
    return True


def _normalized_words(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold()
    return " ".join(re.findall(r"[^\W_]+", value, flags=re.UNICODE))


def is_title_eligible(title: str, target_titles: Iterable[str]) -> bool:
    """Match tenant-configured generic role phrases without global role constants."""

    normalized_title = _normalized_words(title)
    targets = tuple(
        normalized
        for normalized in (_normalized_words(value) for value in target_titles)
        if normalized
    )
    if not targets:
        return True
    padded = " %s " % normalized_title
    return any(" %s " % target in padded for target in targets)


def is_work_format_eligible(
    work_format: Optional[str], allowed_formats: Iterable[str]
) -> bool:
    """Fail closed when a profile restricts work format and HH has no match."""

    allowed = {value.casefold() for value in allowed_formats if value}
    if not allowed:
        return True
    return (
        isinstance(work_format, str)
        and work_format.casefold() in allowed
    )
