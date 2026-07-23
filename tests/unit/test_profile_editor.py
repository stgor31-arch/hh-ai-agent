import pytest

from app.services.profile_editor import normalize_queries, resolve_hh_area, validate_salary


def test_validate_salary_accepts_product_threshold_and_rejects_non_positive_values():
    assert validate_salary("290 000 ₽") == 290000
    with pytest.raises(ValueError):
        validate_salary("0")


def test_normalize_queries_deduplicates_whitespace_and_case_insensitively():
    assert normalize_queries(" Sales Director \n sales   director\nB2B ") == [
        "Sales Director",
        "B2B",
    ]


@pytest.mark.asyncio
async def test_resolve_hh_area_accepts_only_a_verified_result():
    async def find_areas(query):
        assert query == "Москва"
        return [{"id": "1", "name": "Москва"}]

    assert await resolve_hh_area("Москва", find_areas) == ("1", "Москва")

    with pytest.raises(ValueError):
        await resolve_hh_area("Неизвестно", lambda query: [])
