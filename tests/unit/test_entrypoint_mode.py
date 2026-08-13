import pytest

import main as legacy_entrypoint


@pytest.mark.asyncio
async def test_multi_user_mode_invokes_new_bot_without_starting_legacy(monkeypatch):
    calls = []

    async def legacy():
        calls.append("legacy")

    async def multi_user():
        calls.append("multi_user")

    monkeypatch.setenv("APP_MODE", "multi_user")
    selected = await legacy_entrypoint.run_selected_mode(
        legacy_runner=legacy,
        multi_user_runner=multi_user,
    )

    assert selected == "multi_user"
    assert calls == ["multi_user"]


@pytest.mark.asyncio
async def test_legacy_mode_remains_explicitly_available(monkeypatch):
    calls = []

    async def legacy():
        calls.append("legacy")

    async def multi_user():
        calls.append("multi_user")

    monkeypatch.setenv("APP_MODE", "legacy")
    selected = await legacy_entrypoint.run_selected_mode(
        legacy_runner=legacy,
        multi_user_runner=multi_user,
    )

    assert selected == "legacy"
    assert calls == ["legacy"]


@pytest.mark.asyncio
async def test_unknown_app_mode_fails_closed(monkeypatch):
    monkeypatch.setenv("APP_MODE", "surprise")

    with pytest.raises(RuntimeError, match="APP_MODE"):
        await legacy_entrypoint.run_selected_mode()
