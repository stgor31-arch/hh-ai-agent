import uuid

import pytest

import app.bot.vacancy_handlers as vacancy_handlers
from app.bot.vacancy_handlers import (
    VacancyController,
    parse_vacancy_callback,
    vacancy_callback_data,
)
from app.services.submissions import ApprovalResult, VacancyNotOwned
from app.workers.ai_jobs import (
    TelegramHTMLLetter,
    render_letter_for_telegram_html,
)
from app.services.notifications import AiogramTelegramSender, VacancyCard


def test_callback_contains_only_action_and_opaque_vacancy_uuid():
    vacancy_id = uuid.uuid4()

    payload = vacancy_callback_data("approve", vacancy_id)

    assert payload == "vacancy:approve:%s" % vacancy_id
    assert parse_vacancy_callback(payload) == ("approve", vacancy_id)
    assert "hh" not in payload.lower()
    assert len(payload.encode("utf-8")) <= 64


@pytest.mark.parametrize(
    "payload",
    (
        "vacancy:approve:42",
        "vacancy:approve:not-a-uuid",
        "vacancy:submit:00000000-0000-0000-0000-000000000000",
        "vacancy:approve:00000000-0000-0000-0000-000000000000:cookie",
    ),
)
def test_malformed_or_nonopaque_callback_is_rejected(payload):
    with pytest.raises(ValueError):
        parse_vacancy_callback(payload)


def test_vacancy_card_requires_typed_safe_telegram_html_letter():
    safe_letter = render_letter_for_telegram_html("Опыт <script> & результат")

    card = VacancyCard(
        text_html="<b>Вакансия</b>",
        letter=safe_letter,
        vacancy_id=uuid.uuid4(),
    )

    assert isinstance(card.letter, TelegramHTMLLetter)
    with pytest.raises(TypeError, match="TelegramHTMLLetter"):
        VacancyCard(
            text_html="<b>Вакансия</b>",
            letter="arbitrary <b>model html</b>",
            vacancy_id=uuid.uuid4(),
        )


class FakeBot:
    def __init__(self):
        self.calls = []

    async def send_message(self, **kwargs):
        self.calls.append(kwargs)
        return type(
            "Message",
            (),
            {
                "message_id": 44,
                "chat": type("Chat", (), {"id": kwargs["chat_id"]})(),
            },
        )()


@pytest.mark.asyncio
async def test_real_telegram_sender_renders_opaque_approval_keyboard():
    vacancy_id = uuid.uuid4()
    bot = FakeBot()
    sender = AiogramTelegramSender(bot)
    card = VacancyCard(
        text_html="<b>Вакансия</b>",
        letter=render_letter_for_telegram_html("Безопасное письмо"),
        vacancy_id=vacancy_id,
    )

    message = await sender.send_vacancy_card(12345, card)

    assert message.message_id == 44
    call = bot.calls[0]
    assert call["parse_mode"] == "HTML"
    assert [
        button.callback_data
        for button in call["reply_markup"].inline_keyboard[0]
    ] == [
        vacancy_callback_data("approve", vacancy_id),
        vacancy_callback_data("reject", vacancy_id),
    ]


class FakeSubmissionService:
    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.calls = []

    async def approve_vacancy(self, user_id, vacancy_id, callback_id=None):
        self.calls.append((user_id, vacancy_id, callback_id))
        if self.error is not None:
            raise self.error
        return self.result

    async def reject_vacancy(self, user_id, vacancy_id, callback_id=None):
        self.calls.append((user_id, vacancy_id, callback_id))
        if self.error is not None:
            raise self.error
        return self.result


@pytest.mark.asyncio
async def test_controller_passes_internal_owner_and_opaque_uuid_to_approval():
    user_id = uuid.uuid4()
    vacancy_id = uuid.uuid4()
    result = ApprovalResult(accepted=True, state="approved")
    service = FakeSubmissionService(result=result)
    controller = VacancyController(service)

    returned = await controller.decide(
        user_id,
        vacancy_callback_data("approve", vacancy_id),
        callback_id="telegram-callback-1",
    )

    assert returned is result
    assert service.calls == [(user_id, vacancy_id, "telegram-callback-1")]


@pytest.mark.asyncio
async def test_other_user_error_is_not_converted_into_an_approval():
    service = FakeSubmissionService(error=VacancyNotOwned("not owned"))
    controller = VacancyController(service)

    with pytest.raises(VacancyNotOwned):
        await controller.decide(
            uuid.uuid4(),
            vacancy_callback_data("approve", uuid.uuid4()),
            callback_id="telegram-callback-2",
        )


@pytest.mark.asyncio
async def test_replayed_callback_repairs_partial_durable_decision_ui():
    class Message:
        def __init__(self):
            self.edits = 0
            self.answers = 0

        async def edit_reply_markup(self, *, reply_markup):
            assert reply_markup is None
            self.edits += 1

        async def answer(self, text):
            self.answers += 1
            if self.answers == 1:
                raise RuntimeError("synthetic status delivery failure")
            assert text == "Отклик одобрен и поставлен в очередь"

    callback = type("Callback", (), {"message": Message()})()
    sync = getattr(vacancy_handlers, "sync_vacancy_decision_ui")

    with pytest.raises(RuntimeError, match="status delivery"):
        await sync(
            callback,
            ApprovalResult(accepted=True, state="approved"),
        )
    await sync(
        callback,
        ApprovalResult(accepted=False, state="approved"),
    )

    assert callback.message.edits == 2
    assert callback.message.answers == 2
