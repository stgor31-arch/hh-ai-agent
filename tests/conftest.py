import os

import pytest

os.environ.setdefault("SUBSCRIPTION_PRICE_STARS", "41")
os.environ.setdefault("REGULAR_PRICE_STARS", "83")
os.environ.setdefault("TRIAL_IDENTITY_RETENTION_DAYS", "365")
os.environ.setdefault(
    "HH_IDENTITY_HMAC_KEYS",
    "v1:aWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWlpaWk",
)
os.environ.setdefault("HH_IDENTITY_HMAC_ACTIVE_VERSION", "v1")

import database


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    path = tmp_path / "agent.db"
    monkeypatch.setattr(database, "DB_PATH", str(path))
    database.init_db()
    return path
