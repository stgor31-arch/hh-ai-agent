import asyncio
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ["TG_BOT_TOKEN"] = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
os.environ["TG_USER_ID"] = "123"

import config

config.TG_BOT_TOKEN = os.environ["TG_BOT_TOKEN"]
config.TG_USER_ID = os.environ["TG_USER_ID"]

import main


def test_import_with_placeholder_settings_reaches_startup_validation(tmp_path):
    environment = os.environ.copy()
    environment.pop("TG_BOT_TOKEN", None)
    environment.pop("TG_USER_ID", None)
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import dotenv; dotenv.load_dotenv = lambda: False; import main; main.validate_startup()",
        ],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert "Telegram bot token is not configured" in result.stderr


def test_placeholder_telegram_configuration_is_rejected(monkeypatch):
    monkeypatch.setattr(main, "TG_BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
    monkeypatch.setattr(main, "TG_USER_ID", "YOUR_USER_ID_HERE")

    with pytest.raises(RuntimeError, match="Telegram"):
        main.validate_startup()


def _ollama_module(models):
    class Response:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def json(self):
            return {"models": [{"name": model} for model in models]}

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def get(self, _url):
            return Response()

    return SimpleNamespace(
        ClientTimeout=lambda **_kwargs: object(),
        ClientSession=lambda **_kwargs: Session(),
    )


@pytest.mark.asyncio
async def test_runtime_preflight_rejects_unavailable_ollama(monkeypatch):
    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def get(self, _url):
            raise OSError("connection refused")

    ollama = SimpleNamespace(
        ClientTimeout=lambda **_kwargs: object(),
        ClientSession=lambda **_kwargs: Session(),
    )
    launched = []

    monkeypatch.setattr(main, "aiohttp", ollama, raising=False)
    monkeypatch.setattr(
        main,
        "async_playwright",
        lambda: launched.append("chromium"),
        raising=False,
    )

    with pytest.raises(RuntimeError, match="Ollama"):
        await main.validate_runtime_dependencies()

    assert launched == []


@pytest.mark.asyncio
async def test_runtime_preflight_rejects_chromium_launch_failure(monkeypatch):
    events = []

    class Chromium:
        async def launch(self, **_kwargs):
            events.append("launch")
            raise OSError("browser missing")

    class Playwright:
        chromium = Chromium()

        async def stop(self):
            events.append("playwright-stop")

    class PlaywrightManager:
        async def start(self):
            events.append("playwright-start")
            return Playwright()

    monkeypatch.setattr(main, "aiohttp", _ollama_module([main.OLLAMA_MODEL]), raising=False)
    monkeypatch.setattr(
        main,
        "async_playwright",
        lambda: PlaywrightManager(),
        raising=False,
    )

    with pytest.raises(RuntimeError, match="Chromium"):
        await main.validate_runtime_dependencies()

    assert events == ["playwright-start", "launch", "playwright-stop"]


@pytest.mark.asyncio
async def test_runtime_preflight_accepts_ready_ollama_and_chromium(monkeypatch):
    events = []

    class Browser:
        async def close(self):
            events.append("browser-close")

    class Chromium:
        async def launch(self, **_kwargs):
            events.append("launch")
            return Browser()

    class Playwright:
        chromium = Chromium()

        async def stop(self):
            events.append("playwright-stop")

    class PlaywrightManager:
        async def start(self):
            events.append("playwright-start")
            return Playwright()

    monkeypatch.setattr(main, "aiohttp", _ollama_module([main.OLLAMA_MODEL]), raising=False)
    monkeypatch.setattr(
        main,
        "async_playwright",
        lambda: PlaywrightManager(),
        raising=False,
    )

    await main.validate_runtime_dependencies()

    assert events == ["playwright-start", "launch", "browser-close", "playwright-stop"]


@pytest.mark.asyncio
async def test_main_does_not_start_hh_client_when_runtime_preflight_fails(monkeypatch):
    started = []

    class Client:
        def __init__(self):
            started.append("client-created")

    async def failed_preflight():
        raise RuntimeError("Ollama is unavailable or not ready")

    monkeypatch.setattr(main, "validate_startup", lambda: None)
    monkeypatch.setattr(main, "validate_runtime_dependencies", failed_preflight)
    monkeypatch.setattr(main, "HHClient", Client)

    with pytest.raises(RuntimeError, match="Ollama"):
        await main.main()

    assert started == []


@pytest.mark.asyncio
async def test_search_loop_only_collects(monkeypatch):
    calls = []

    class Client:
        async def collect_vacancies(self, callback):
            calls.append(("collect", callback))

        async def process_approved(self, job_id):
            calls.append(("process", job_id))

    async def stop_after_first(_):
        raise asyncio.CancelledError

    monkeypatch.setattr(main.asyncio, "sleep", stop_after_first)

    with pytest.raises(asyncio.CancelledError):
        await main.search_loop(Client())

    assert calls == [("collect", main.send_vacancy_for_approval)]


@pytest.mark.asyncio
async def test_submission_loop_processes_approved_queue_record(monkeypatch):
    record = SimpleNamespace(job_id="42", title="National KAM")
    monkeypatch.setattr(main, "HH_SUBMISSIONS_ENABLED", True)
    processed = []
    notifications = []

    class Client:
        async def process_approved(self, job_id):
            processed.append(job_id)
            return True

    async def notify(message):
        notifications.append(message)

    async def stop_after_first(_):
        raise asyncio.CancelledError

    monkeypatch.setattr(main.database, "list_approved_vacancies", lambda: [record])
    monkeypatch.setattr(main, "send_notification", notify)
    monkeypatch.setattr(main.asyncio, "sleep", stop_after_first)

    with pytest.raises(asyncio.CancelledError):
        await main.submission_loop(Client())

    assert processed == ["42"]
    assert notifications == ["✅ Отклик отправлен: National KAM"]


@pytest.mark.asyncio
async def test_submission_loop_does_not_process_pending_record(monkeypatch, isolated_db):
    processed = []

    class Client:
        async def process_approved(self, job_id):
            processed.append(job_id)
            return True

    async def stop_after_first(_):
        raise asyncio.CancelledError

    main.database.save_pending_vacancy(
        job_id="42",
        title="National KAM",
        url="https://hh.ru/vacancy/42",
        employer="Example",
        salary_text="от 300 000 ₽",
        location="Москва",
        description="JBP",
        relevance="Relevant experience",
        cover_letter="Письмо",
    )
    monkeypatch.setattr(main.asyncio, "sleep", stop_after_first)

    with pytest.raises(asyncio.CancelledError):
        await main.submission_loop(Client())

    assert processed == []


@pytest.mark.asyncio
async def test_submission_loop_retries_when_the_approved_queue_is_unavailable(monkeypatch):
    class Client:
        async def process_approved(self, job_id):
            raise AssertionError(f"unexpected submission: {job_id}")

    async def stop_after_first(_):
        raise asyncio.CancelledError

    def unavailable_queue():
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(main.database, "list_approved_vacancies", unavailable_queue)
    monkeypatch.setattr(main.asyncio, "sleep", stop_after_first)

    with pytest.raises(asyncio.CancelledError):
        await main.submission_loop(Client())


@pytest.mark.asyncio
async def test_main_closes_telegram_session_when_browser_shutdown_fails(monkeypatch):
    events = []

    class Client:
        async def start(self):
            events.append("browser-start")

        async def login_if_needed(self):
            events.append("login")
            return True

        async def reconcile_interrupted_submissions(self):
            events.append("reconcile")

        async def stop(self):
            events.append("browser-stop")
            raise RuntimeError("browser close failed")

    class Session:
        async def close(self):
            events.append("telegram-close")

    async def no_op(*_args):
        events.append("task")

    async def preflight():
        events.append("preflight")

    async def telegram_preflight():
        events.append("telegram-preflight")

    monkeypatch.setattr(main, "validate_startup", lambda: events.append("validate"))
    monkeypatch.setattr(main, "validate_runtime_dependencies", preflight, raising=False)
    monkeypatch.setattr(main, "validate_telegram_delivery", telegram_preflight, raising=False)
    monkeypatch.setattr(main.database, "init_db", lambda: events.append("database"))
    monkeypatch.setattr(main.database, "reconcile_interrupted_submissions", lambda: None)
    monkeypatch.setattr(main, "HHClient", Client)
    monkeypatch.setattr(main, "send_notification", no_op)
    monkeypatch.setattr(main, "start_bot", no_op)
    monkeypatch.setattr(main, "search_loop", no_op)
    monkeypatch.setattr(main, "submission_loop", no_op)
    import tg_bot

    monkeypatch.setattr(tg_bot, "bot", SimpleNamespace(session=Session()))

    with pytest.raises(RuntimeError, match="browser close failed"):
        await main.main()

    assert events[:6] == ["validate", "preflight", "telegram-preflight", "database", "browser-start", "login"]
    assert events[-2:] == ["browser-stop", "telegram-close"]
