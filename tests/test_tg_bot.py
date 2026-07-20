import os
from types import SimpleNamespace

import pytest

os.environ["TG_BOT_TOKEN"] = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
os.environ["TG_USER_ID"] = "123"

import config
import database

config.TG_BOT_TOKEN = os.environ["TG_BOT_TOKEN"]
config.TG_USER_ID = os.environ["TG_USER_ID"]

import tg_bot


def pending(**overrides):
    values = {
        "job_id": "42",
        "title": "National KAM",
        "url": "https://hh.ru/vacancy/42",
        "employer": "Example",
        "salary_text": "Зарплата не указана",
        "location": "Москва",
        "description": "JBP",
        "relevance": "Релевантный опыт JBP",
        "cover_letter": "Письмо",
    }
    values.update(overrides)
    return values


async def _done(*args, **kwargs):
    return None


class CallbackMessage:
    def __init__(self):
        self.reply_markup = object()
        self.edited_to = None
        self.edits = 0
        self.text_edits = []

    async def edit_text(self, text, **kwargs):
        self.text_edits.append((text, kwargs))

    async def edit_reply_markup(self, *, reply_markup):
        self.edited_to = reply_markup
        self.edits += 1


def test_card_contains_escaped_vacancy_data_and_decision_buttons(isolated_db):
    database.save_pending_vacancy(
        **pending(title="National <KAM>", employer="AT&T", description="<script>")
    )

    text, markup = tg_bot.build_vacancy_card(database.get_vacancy("42"))

    assert "National &lt;KAM&gt;" in text
    assert "AT&amp;T" in text
    assert "<script>" not in text
    assert len(text) <= tg_bot.TELEGRAM_MESSAGE_LIMIT
    assert [button.callback_data for button in markup.inline_keyboard[0]] == [
        "vacancy:approve:42",
        "vacancy:reject:42",
    ]


@pytest.mark.asyncio
async def test_unauthorized_callback_cannot_decide(isolated_db):
    database.save_pending_vacancy(**pending())
    answers = []

    async def answer(*args, **kwargs):
        answers.append((args, kwargs))

    callback = SimpleNamespace(
        from_user=SimpleNamespace(id=999),
        data="vacancy:approve:42",
        answer=answer,
    )

    await tg_bot.handle_vacancy_decision(callback)

    assert database.get_vacancy("42").status == "pending"
    assert answers == [(("Нет доступа",), {"show_alert": True})]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "expected_status", "status_text"),
    [("approve", "approved", "Одобрено"), ("reject", "rejected", "Пропущено")],
)
async def test_authorized_decision_updates_card_status_and_removes_buttons(
    isolated_db, monkeypatch, action, expected_status, status_text
):
    database.save_pending_vacancy(**pending())
    monkeypatch.setattr(tg_bot, "TG_USER_ID", "123")
    message = CallbackMessage()
    answers = []

    async def answer(*args, **kwargs):
        answers.append((args, kwargs))

    callback = SimpleNamespace(
        from_user=SimpleNamespace(id=123),
        data=f"vacancy:{action}:42",
        answer=answer,
        message=message,
    )

    await tg_bot.handle_vacancy_decision(callback)

    assert database.get_vacancy("42").status == expected_status
    assert answers == [(("Отклик поставлен в очередь" if action == "approve" else "Вакансия пропущена",), {})]
    assert len(message.text_edits) == 1
    assert status_text in message.text_edits[0][0]
    assert "National KAM" in message.text_edits[0][0]
    assert message.text_edits[0][1] == {"parse_mode": "HTML", "disable_web_page_preview": True}
    assert message.edited_to is None
    assert message.edits == 1


@pytest.mark.asyncio
async def test_repeated_callback_is_inert(isolated_db, monkeypatch):
    database.save_pending_vacancy(**pending())
    monkeypatch.setattr(tg_bot, "TG_USER_ID", "123")
    message = CallbackMessage()
    answers = []

    async def answer(*args, **kwargs):
        answers.append((args, kwargs))

    callback = SimpleNamespace(
        from_user=SimpleNamespace(id=123),
        data="vacancy:approve:42",
        answer=answer,
        message=message,
    )
    await tg_bot.handle_vacancy_decision(callback)
    await tg_bot.handle_vacancy_decision(callback)

    assert database.get_vacancy("42").status == "approved"
    assert answers[-1] == (("Решение уже обработано",), {"show_alert": True})
    assert len(message.text_edits) == 1
    assert "Одобрено" in message.text_edits[0][0]
    assert message.edited_to is None
    assert message.edits == 1


@pytest.mark.asyncio
async def test_long_cover_letter_is_sent_in_safe_sized_messages_and_card_is_stored(
    isolated_db, monkeypatch
):
    database.save_pending_vacancy(**pending(cover_letter="<&>" * 5_000))
    monkeypatch.setattr(tg_bot, "TG_USER_ID", "123")
    calls = []

    async def send_message(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(chat=SimpleNamespace(id=123), message_id=777)

    monkeypatch.setattr(tg_bot.bot, "send_message", send_message)

    await tg_bot.send_vacancy_for_approval(database.get_vacancy("42"))

    assert len(calls) > 1
    assert all(len(call["text"]) <= tg_bot.TELEGRAM_MESSAGE_LIMIT for call in calls)
    assert calls[0]["reply_markup"].inline_keyboard[0][0].callback_data == "vacancy:approve:42"
    assert all("<&>" not in call["text"] for call in calls)

    with database.sqlite3.connect(isolated_db) as conn:
        metadata = conn.execute(
            "SELECT telegram_chat_id, telegram_message_id FROM vacancies WHERE job_id='42'"
        ).fetchone()
    assert metadata == ("123", 777)


@pytest.mark.asyncio
async def test_later_cover_chunk_failure_leaves_card_retryable(isolated_db, monkeypatch):
    database.save_pending_vacancy(**pending(cover_letter="Письмо " * 5_000))
    monkeypatch.setattr(tg_bot, "TG_USER_ID", "123")
    calls = []

    async def fail_second(**kwargs):
        calls.append(kwargs)
        if len(calls) == 2:
            raise RuntimeError("telegram unavailable")
        return SimpleNamespace(chat=SimpleNamespace(id=123), message_id=777)

    monkeypatch.setattr(tg_bot.bot, "send_message", fail_second)
    with pytest.raises(RuntimeError, match="telegram unavailable"):
        await tg_bot.send_vacancy_for_approval(database.get_vacancy("42"))

    with database.sqlite3.connect(isolated_db) as conn:
        assert conn.execute("SELECT telegram_message_id FROM vacancies WHERE job_id='42'").fetchone() == (None,)


@pytest.mark.asyncio
async def test_telegram_preflight_requires_owner_chat(monkeypatch):
    async def get_me():
        return SimpleNamespace(id=1)

    async def get_chat(_chat_id):
        return SimpleNamespace(id=123)

    monkeypatch.setattr(tg_bot, "TG_USER_ID", "123")
    monkeypatch.setattr(tg_bot.bot, "get_me", get_me)
    monkeypatch.setattr(tg_bot.bot, "get_chat", get_chat)
    await tg_bot.validate_telegram_delivery()


@pytest.mark.asyncio
async def test_pending_decision_ui_sync_retries_after_edit_failure(isolated_db, monkeypatch):
    database.save_pending_vacancy(**pending())
    assert database.record_decision("42", "approved")
    database.mark_telegram_status_pending("42", "approved", "123", 777)
    calls = []

    async def edit_text(**kwargs):
        calls.append(("text", kwargs))

    async def edit_markup(**kwargs):
        calls.append(("markup", kwargs))

    monkeypatch.setattr(tg_bot.bot, "edit_message_text", edit_text)
    monkeypatch.setattr(tg_bot.bot, "edit_message_reply_markup", edit_markup)

    await tg_bot.retry_pending_telegram_sync()

    assert [kind for kind, _ in calls] == ["text", "markup"]
    assert not database.has_telegram_status_pending("42")
