import pytest

from app.services.profile_editor import (
    HHAreaResolver,
    ProfileEditor,
    normalize_queries,
    resolve_hh_area,
    validate_salary,
)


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


@pytest.mark.asyncio
async def test_hh_area_resolver_uses_bounded_injected_transport_without_network():
    received = {}

    async def fetch_json(url, timeout_seconds):
        received["url"] = url
        received["timeout"] = timeout_seconds
        return {
            "items": [
                {"id": "1", "text": "Москва"},
                {"id": "2", "text": "Санкт-Петербург"},
                {"id": "3", "text": "Казань"},
            ]
        }

    resolver = HHAreaResolver(fetch_json=fetch_json, timeout_seconds=2, max_results=2)

    assert await resolver("Москва") == [
        {"id": "1", "name": "Москва"},
        {"id": "2", "name": "Санкт-Петербург"},
    ]
    assert "text=%D0%9C%D0%BE%D1%81%D0%BA%D0%B2%D0%B0" in received["url"]
    assert received["timeout"] == 2


@pytest.mark.asyncio
async def test_hh_area_resolver_fails_with_a_clear_validation_error():
    async def unavailable(url, timeout_seconds):
        raise OSError("offline")

    with pytest.raises(ValueError, match="HH.ru"):
        await HHAreaResolver(fetch_json=unavailable)("Москва")


@pytest.mark.asyncio
async def test_boolean_salaryless_input_accepts_only_explicit_yes_or_no():
    editor = ProfileEditor(object())

    assert await editor._changes("include_without_salary", "нет") == {
        "include_without_salary": False
    }
    with pytest.raises(ValueError):
        await editor._changes("include_without_salary", "возможно")
