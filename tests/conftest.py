import pytest

import database


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    path = tmp_path / "agent.db"
    monkeypatch.setattr(database, "DB_PATH", str(path))
    database.init_db()
    return path
