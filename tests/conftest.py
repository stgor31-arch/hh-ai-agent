import os

import pytest

import database


os.environ.setdefault("SUBSCRIPTION_PRICE_STARS", "41")
os.environ.setdefault("REGULAR_PRICE_STARS", "83")


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    path = tmp_path / "agent.db"
    monkeypatch.setattr(database, "DB_PATH", str(path))
    database.init_db()
    return path
