"""Create the tenant-aware multi-user core schema.

Revision ID: 0001_multi_user_core
Revises:
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0001_multi_user_core"
down_revision = None
branch_labels = None
depends_on = None


UUID = postgresql.UUID(as_uuid=True)
JSONB = postgresql.JSONB(astext_type=sa.Text())


def enum_type(*values, name):
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=True)


def timestamps(updated=False):
    columns = [
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        )
    ]
    if updated:
        columns.append(
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.text("now()"),
                nullable=False,
            )
        )
    return columns


def upgrade():
    op.create_table(
        "users",
        sa.Column("id", UUID, nullable=False),
        sa.Column("telegram_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "state",
            enum_type(
                "terms_pending",
                "hh_pending",
                "resume_pending",
                "profile_pending",
                "ready",
                "suspended",
                "deleted",
                name="user_state",
            ),
            server_default="terms_pending",
            nullable=False,
        ),
        sa.Column(
            "timezone", sa.String(length=64), server_default="Europe/Moscow", nullable=False
        ),
        sa.Column("offer_version", sa.String(length=64)),
        sa.Column("privacy_version", sa.String(length=64)),
        sa.Column("consent_version", sa.String(length=64)),
        sa.Column("consented_at", sa.DateTime(timezone=True)),
        sa.Column("trial_cards_delivered", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "trial_responses_submitted", sa.Integer(), server_default="0", nullable=False
        ),
        sa.Column("launch_eligible", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("suspended_at", sa.DateTime(timezone=True)),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
        *timestamps(updated=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("telegram_id", name="uq_users_telegram_id"),
    )

    op.create_table(
        "invitations",
        sa.Column("id", UUID, nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("issued_by_user_id", UUID, nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("redeemed_at", sa.DateTime(timezone=True)),
        sa.Column("redeemed_by_user_id", UUID),
        *timestamps(),
        sa.ForeignKeyConstraint(
            ["issued_by_user_id"], ["users.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["redeemed_by_user_id"], ["users.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash", name="uq_invitations_token_hash"),
    )

    op.create_table(
        "hh_accounts",
        sa.Column("id", UUID, nullable=False),
        sa.Column("user_id", UUID, nullable=False),
        sa.Column(
            "state",
            enum_type(
                "pending",
                "connected",
                "expired",
                "captcha",
                "reconnect_required",
                "deleted",
                name="hh_account_state",
            ),
            server_default="pending",
            nullable=False,
        ),
        sa.Column("hh_identity_hash", sa.String(length=64)),
        sa.Column("encrypted_session", sa.Text()),
        sa.Column("session_expires_at", sa.DateTime(timezone=True)),
        sa.Column("last_connected_at", sa.DateTime(timezone=True)),
        sa.Column("last_error_code", sa.String(length=64)),
        sa.Column("captcha_detected_at", sa.DateTime(timezone=True)),
        *timestamps(updated=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", name="uq_hh_accounts_user"),
        sa.UniqueConstraint("hh_identity_hash", name="uq_hh_accounts_identity_hash"),
    )

    op.create_table(
        "resumes",
        sa.Column("id", UUID, nullable=False),
        sa.Column("user_id", UUID, nullable=False),
        sa.Column("hh_resume_id", sa.String(length=128), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("hh_url", sa.Text()),
        sa.Column("encrypted_artifact", sa.Text()),
        sa.Column("candidate_summary_encrypted", sa.Text()),
        sa.Column("summary_confirmed_at", sa.DateTime(timezone=True)),
        sa.Column("archived_at", sa.DateTime(timezone=True)),
        *timestamps(updated=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "user_id", name="uq_resumes_id_user"),
        sa.UniqueConstraint("user_id", "hh_resume_id", name="uq_resumes_user_hh_id"),
    )

    op.create_table(
        "search_profiles",
        sa.Column("id", UUID, nullable=False),
        sa.Column("user_id", UUID, nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("current_version_id", UUID),
        sa.Column("next_run_at", sa.DateTime(timezone=True)),
        sa.Column("last_run_at", sa.DateTime(timezone=True)),
        sa.Column("archived_at", sa.DateTime(timezone=True)),
        *timestamps(updated=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "user_id", name="uq_search_profiles_id_user"),
    )
    op.create_index(
        "ix_search_profiles_due",
        "search_profiles",
        ["next_run_at"],
        unique=False,
        postgresql_where=sa.text("is_active"),
    )

    op.create_table(
        "search_profile_versions",
        sa.Column("id", UUID, nullable=False),
        sa.Column("user_id", UUID, nullable=False),
        sa.Column("profile_id", UUID, nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("queries", JSONB, nullable=False),
        sa.Column("target_titles", JSONB, nullable=False),
        sa.Column("hh_area_id", sa.String(length=64), nullable=False),
        sa.Column("hh_area_name", sa.String(length=255), nullable=False),
        sa.Column("minimum_salary_rub", sa.Integer()),
        sa.Column(
            "include_without_salary", sa.Boolean(), server_default="false", nullable=False
        ),
        sa.Column("work_formats", JSONB, nullable=False),
        sa.Column("resume_id", UUID, nullable=False),
        sa.Column("additional_preferences", sa.Text()),
        *timestamps(),
        sa.CheckConstraint(
            "minimum_salary_rub IS NULL OR minimum_salary_rub > 0",
            name="ck_search_profile_versions_salary_positive",
        ),
        sa.CheckConstraint(
            "version > 0", name="ck_search_profile_versions_positive"
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["profile_id", "user_id"],
            ["search_profiles.id", "search_profiles.user_id"],
            name="fk_search_profile_versions_profile_user",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["resume_id", "user_id"],
            ["resumes.id", "resumes.user_id"],
            name="fk_search_profile_versions_resume_user",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "id", "user_id", name="uq_search_profile_versions_id_user"
        ),
        sa.UniqueConstraint(
            "profile_id", "version", name="uq_search_profile_versions_number"
        ),
    )
    op.create_foreign_key(
        "fk_search_profiles_current_version_user",
        "search_profiles",
        "search_profile_versions",
        ["current_version_id", "user_id"],
        ["id", "user_id"],
        deferrable=True,
        initially="DEFERRED",
    )

    op.create_table(
        "search_profile_drafts",
        sa.Column("id", UUID, nullable=False),
        sa.Column("user_id", UUID, nullable=False),
        sa.Column("profile_id", UUID, nullable=False),
        sa.Column("draft_version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("values", JSONB, nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        *timestamps(updated=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["profile_id", "user_id"],
            ["search_profiles.id", "search_profiles.user_id"],
            name="fk_search_profile_drafts_profile_user",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("profile_id", name="uq_search_profile_drafts_profile"),
    )

    op.create_table(
        "vacancies",
        sa.Column("id", UUID, nullable=False),
        sa.Column("user_id", UUID, nullable=False),
        sa.Column("hh_vacancy_id", sa.String(length=128), nullable=False),
        sa.Column("resume_id", UUID, nullable=False),
        sa.Column("profile_version_id", UUID),
        sa.Column(
            "state",
            enum_type(
                "found",
                "filtered",
                "prepared",
                "delivered",
                "approved",
                "rejected",
                "submitted",
                "skipped",
                "failed",
                name="vacancy_state",
            ),
            server_default="found",
            nullable=False,
        ),
        sa.Column("title", sa.String(length=255)),
        sa.Column("employer_name", sa.String(length=255)),
        sa.Column("hh_url", sa.Text()),
        sa.Column("extracted_data_encrypted", sa.Text()),
        sa.Column("evaluation_encrypted", sa.Text()),
        sa.Column("letter_text_encrypted", sa.Text()),
        sa.Column(
            "found_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("delivered_at", sa.DateTime(timezone=True)),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.Column("decision_callback_id", sa.String(length=128)),
        sa.Column("failure_code", sa.String(length=64)),
        *timestamps(updated=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["resume_id", "user_id"],
            ["resumes.id", "resumes.user_id"],
            name="fk_vacancies_resume_user",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["profile_version_id", "user_id"],
            ["search_profile_versions.id", "search_profile_versions.user_id"],
            name="fk_vacancies_profile_version_user",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "user_id", name="uq_vacancies_id_user"),
        sa.UniqueConstraint(
            "user_id",
            "hh_vacancy_id",
            "resume_id",
            name="uq_user_vacancy_resume",
        ),
    )
    op.create_index(
        "ix_vacancies_user_state", "vacancies", ["user_id", "state"], unique=False
    )

    op.create_table(
        "submission_attempts",
        sa.Column("id", UUID, nullable=False),
        sa.Column("user_id", UUID, nullable=False),
        sa.Column("vacancy_id", UUID, nullable=False),
        sa.Column(
            "state",
            enum_type(
                "claimed",
                "submitted",
                "failed",
                "cancelled",
                name="submission_state",
            ),
            server_default="claimed",
            nullable=False,
        ),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "claimed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("claim_expires_at", sa.DateTime(timezone=True)),
        sa.Column("submitted_at", sa.DateTime(timezone=True)),
        sa.Column("hh_evidence", JSONB),
        sa.Column("error_class", sa.String(length=128)),
        sa.Column("error_detail", sa.Text()),
        sa.Column("attempt_count", sa.Integer(), server_default="0", nullable=False),
        *timestamps(updated=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["vacancy_id", "user_id"],
            ["vacancies.id", "vacancies.user_id"],
            name="fk_submission_attempts_vacancy_user",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "user_id", "vacancy_id", name="uq_submission_attempts_user_vacancy"
        ),
    )

    op.create_table(
        "subscriptions",
        sa.Column("id", UUID, nullable=False),
        sa.Column("user_id", UUID, nullable=False),
        sa.Column(
            "kind",
            enum_type("trial", "paid", name="entitlement_kind"),
            nullable=False,
        ),
        sa.Column(
            "state",
            enum_type(
                "active",
                "expired",
                "cancelled",
                "refunded",
                name="subscription_state",
            ),
            server_default="active",
            nullable=False,
        ),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "promotional_price", sa.Boolean(), server_default="false", nullable=False
        ),
        sa.Column("cancelled_at", sa.DateTime(timezone=True)),
        *timestamps(),
        sa.CheckConstraint(
            "ends_at > starts_at", name="ck_subscriptions_positive_period"
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "user_id", name="uq_subscriptions_id_user"),
    )
    op.create_index(
        "ix_subscriptions_user_ends",
        "subscriptions",
        ["user_id", "ends_at"],
        unique=False,
    )

    op.create_table(
        "payments",
        sa.Column("id", UUID, nullable=False),
        sa.Column("user_id", UUID, nullable=False),
        sa.Column("subscription_id", UUID),
        sa.Column(
            "provider",
            enum_type("telegram_stars", "robokassa", name="payment_provider"),
            nullable=False,
        ),
        sa.Column("provider_charge_id", sa.String(length=255)),
        sa.Column("order_id", sa.String(length=255)),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("gross_amount", sa.BigInteger(), nullable=False),
        sa.Column("invoice_payload_hash", sa.String(length=64)),
        sa.Column("provider_payload", JSONB),
        sa.Column("entitlement_starts_at", sa.DateTime(timezone=True)),
        sa.Column("entitlement_ends_at", sa.DateTime(timezone=True)),
        sa.Column("receipt_reference", sa.String(length=255)),
        sa.Column(
            "status",
            enum_type(
                "pending",
                "paid",
                "failed",
                "cancelled",
                "refunded",
                name="payment_state",
            ),
            server_default="pending",
            nullable=False,
        ),
        sa.Column("paid_at", sa.DateTime(timezone=True)),
        sa.Column("refunded_at", sa.DateTime(timezone=True)),
        *timestamps(updated=True),
        sa.CheckConstraint("gross_amount >= 0", name="ck_payments_nonnegative_amount"),
        sa.CheckConstraint(
            "invoice_payload_hash IS NULL OR "
            "invoice_payload_hash ~ '^[0-9a-f]{64}$'",
            name="ck_payments_invoice_payload_sha256",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["subscription_id", "user_id"],
            ["subscriptions.id", "subscriptions.user_id"],
            name="fk_payments_subscription_user",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("provider", "order_id", name="uq_payment_order"),
        sa.UniqueConstraint(
            "provider", "provider_charge_id", name="uq_payment_charge"
        ),
    )
    op.create_index(
        "ix_payments_user_created",
        "payments",
        ["user_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "audit_events",
        sa.Column("id", UUID, nullable=False),
        sa.Column("user_id", UUID, nullable=False),
        sa.Column("actor_user_id", UUID),
        sa.Column("event_type", sa.String(length=128), nullable=False),
        sa.Column("entity_type", sa.String(length=64)),
        sa.Column("entity_id", UUID),
        sa.Column("correlation_id", sa.String(length=128)),
        sa.Column("details", JSONB),
        *timestamps(),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["actor_user_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_audit_events_user_created",
        "audit_events",
        ["user_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "notifications",
        sa.Column("id", UUID, nullable=False),
        sa.Column("user_id", UUID, nullable=False),
        sa.Column("vacancy_id", UUID),
        sa.Column("kind", sa.String(length=64), nullable=False),
        sa.Column("deduplication_key", sa.String(length=255), nullable=False),
        sa.Column("telegram_message_id", sa.BigInteger()),
        sa.Column("payload_encrypted", sa.Text(), nullable=False),
        sa.Column(
            "status",
            enum_type(
                "pending",
                "sending",
                "sent",
                "failed",
                "dead",
                name="notification_state",
            ),
            server_default="pending",
            nullable=False,
        ),
        sa.Column("attempt_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("sent_at", sa.DateTime(timezone=True)),
        sa.Column("last_error_code", sa.String(length=64)),
        *timestamps(updated=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["vacancy_id", "user_id"],
            ["vacancies.id", "vacancies.user_id"],
            name="fk_notifications_vacancy_user",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "deduplication_key", name="uq_notifications_deduplication_key"
        ),
    )
    op.create_index(
        "ix_notifications_delivery_queue",
        "notifications",
        ["status", "next_attempt_at"],
        unique=False,
    )


def downgrade():
    op.drop_index("ix_notifications_delivery_queue", table_name="notifications")
    op.drop_table("notifications")
    op.drop_index("ix_audit_events_user_created", table_name="audit_events")
    op.drop_table("audit_events")
    op.drop_index("ix_payments_user_created", table_name="payments")
    op.drop_table("payments")
    op.drop_index("ix_subscriptions_user_ends", table_name="subscriptions")
    op.drop_table("subscriptions")
    op.drop_table("submission_attempts")
    op.drop_index("ix_vacancies_user_state", table_name="vacancies")
    op.drop_table("vacancies")
    op.drop_table("search_profile_drafts")
    op.drop_constraint(
        "fk_search_profiles_current_version_user",
        "search_profiles",
        type_="foreignkey",
    )
    op.drop_table("search_profile_versions")
    op.drop_index("ix_search_profiles_due", table_name="search_profiles")
    op.drop_table("search_profiles")
    op.drop_table("resumes")
    op.drop_table("hh_accounts")
    op.drop_table("invitations")
    op.drop_table("users")
