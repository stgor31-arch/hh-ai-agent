from types import SimpleNamespace
import uuid

import pytest

from app.bot.admin_handlers import AdminController, AdminUnavailable


class AdminRepository:
    def __init__(self):
        self.calls = []

    async def create_invitation(self, user_id, expires_at):
        self.calls.append(("invite", user_id))
        return "invite-secret"

    async def suspend_user(self, actor_user_id, target_user_id):
        self.calls.append(("suspend", actor_user_id, target_user_id))

    async def retry_failed_job(
        self, actor_user_id, target_user_id, job_id, idempotency_key
    ):
        self.calls.append(
            ("retry", actor_user_id, target_user_id, job_id, idempotency_key)
        )
        return True


@pytest.mark.asyncio
async def test_non_admin_cannot_create_invite():
    repository = AdminRepository()
    controller = AdminController(repository, administrator_telegram_ids=(100,))

    with pytest.raises(AdminUnavailable):
        await controller.create_invitation(
            actor=SimpleNamespace(id=uuid.uuid4(), telegram_id=101)
        )

    assert repository.calls == []


@pytest.mark.asyncio
async def test_admin_identity_uses_numeric_allowlist_only():
    repository = AdminRepository()
    controller = AdminController(repository, administrator_telegram_ids=(100,))
    actor = SimpleNamespace(id=uuid.uuid4(), telegram_id=100, username="not_admin")

    token = await controller.create_invitation(actor=actor)

    assert token == "invite-secret"
    assert repository.calls == [("invite", actor.id)]


def test_malformed_or_empty_admin_allowlist_fails_closed():
    for values in ((), ("100",), (True,), (0,), (100, 100)):
        with pytest.raises(ValueError):
            AdminController(AdminRepository(), administrator_telegram_ids=values)


@pytest.mark.asyncio
async def test_retry_requires_internal_target_and_nonempty_idempotency_key():
    repository = AdminRepository()
    controller = AdminController(repository, administrator_telegram_ids=(100,))
    actor = SimpleNamespace(id=uuid.uuid4(), telegram_id=100)

    with pytest.raises(ValueError):
        await controller.retry_failed_job(
            actor=actor,
            target_user_id=uuid.uuid4(),
            job_id=uuid.uuid4(),
            idempotency_key="",
        )

    assert repository.calls == []


def test_admin_status_renderer_never_serializes_sensitive_fields():
    repository = AdminRepository()
    controller = AdminController(repository, administrator_telegram_ids=(100,))
    view = SimpleNamespace(
        user_id=uuid.uuid4(),
        telegram_id=200,
        service_state="ready",
        entitlement_state="active",
        hh_health="reauth_required",
        error_codes=("HH_AUTH_EXPIRED",),
        encrypted_session="cookie-secret",
        resume_text="resume-secret",
        cover_letter="letter-secret",
    )

    rendered = controller.render_user_status(view)

    assert "ready" in rendered
    assert "HH_AUTH_EXPIRED" in rendered
    assert "cookie-secret" not in rendered
    assert "resume-secret" not in rendered
    assert "letter-secret" not in rendered
