from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class SalaryData:
    lower: Optional[int]
    upper: Optional[int]
    currency: Optional[str]
    display: str


@dataclass(frozen=True)
class VacancyData:
    job_id: str
    title: str
    url: str
    employer: str
    salary: Optional[SalaryData]
    location: str
    description: str


def is_salary_eligible(salary: Optional[SalaryData], minimum_rub: int) -> bool:
    if salary is None or salary.currency not in ("RUR", "RUB"):
        return True
    if any(marker in salary.display.lower() for marker in ("в неделю", "в год", "за год", "weekly", "yearly", "per week", "per year")):
        return True
    if salary.upper is not None:
        return salary.upper >= minimum_rub
    return True
