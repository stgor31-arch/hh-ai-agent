import json

import filter_store


def test_default_title_filter_rejects_irrelevant_roles_and_accepts_sales_leadership():
    assert not filter_store.is_title_relevant("Электрик в управляющую компанию")
    assert not filter_store.is_title_relevant("Маркетолог по продвижению")
    assert filter_store.is_title_relevant("Директор по продажам")
    assert filter_store.is_title_relevant("Senior Key Account Manager")


def test_filter_store_persists_valid_changes(tmp_path, monkeypatch):
    path = tmp_path / "filters.json"
    monkeypatch.setattr(filter_store, "FILTERS_PATH", path)

    current = filter_store.load_filters()
    current["min_salary_rub"] = 250_000
    current["search_queries"] = ["Директор по продажам"]
    filter_store.save_filters(current)

    saved = json.loads(path.read_text())
    assert saved["min_salary_rub"] == 250_000
    assert filter_store.load_filters()["search_queries"] == ["Директор по продажам"]
