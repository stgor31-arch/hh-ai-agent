from config import MIN_SALARY_RUB, SEARCH_AREA, SEARCH_QUERIES, TARGET_RESUME_NAME
from vacancy_rules import SalaryData, is_salary_eligible


def test_candidate_search_configuration():
    assert SEARCH_AREA == 1
    assert MIN_SALARY_RUB == 290_000
    assert TARGET_RESUME_NAME == "Старший менеджер по работе с ключевыми клиентами"
    assert SEARCH_QUERIES == [
        "National KAM", "Group KAM", "Head of Key Accounts",
        "Commercial Development Manager",
        "Руководитель отдела по работе с ключевыми клиентами",
        "Старший менеджер по работе с ключевыми клиентами",
        "Директор по продажам", "Заместитель директора по продажам",
    ]


def test_salary_policy_uses_published_upper_bound():
    assert is_salary_eligible(None, 290_000)
    assert not is_salary_eligible(
        SalaryData(None, 289_999, "RUR", "до 289 999 ₽"), 290_000
    )
    assert is_salary_eligible(
        SalaryData(None, 290_000, "RUR", "до 290 000 ₽"), 290_000
    )
    assert is_salary_eligible(
        SalaryData(300_000, None, "RUR", "от 300 000 ₽"), 290_000
    )
    assert is_salary_eligible(
        SalaryData(250_000, None, "RUR", "от 250 000 ₽"), 290_000
    )


def test_unknown_currency_or_period_is_not_invented():
    assert is_salary_eligible(
        SalaryData(None, 4_000, "USD", "до 4 000 $"), 290_000
    )
    assert is_salary_eligible(SalaryData(None, 1, "KZT", "до 1 KZT"), 290_000)
    assert is_salary_eligible(SalaryData(None, 1, "BYN", "до 1 BYN"), 290_000)
    assert is_salary_eligible(SalaryData(None, 1, None, "до 1"), 290_000)
    assert is_salary_eligible(SalaryData(None, 1, "RUB", "до 1 ₽ в час", "unknown"), 290_000)
    assert is_salary_eligible(SalaryData(None, 1, "RUB", "до 1 ₽ в смену", "unknown"), 290_000)
    assert is_salary_eligible(SalaryData(None, 1, "RUB", "до 1 ₽ за смену", "unknown"), 290_000)
    assert is_salary_eligible(SalaryData(None, 1, "RUB", "до 1 ₽ за час", "unknown"), 290_000)
