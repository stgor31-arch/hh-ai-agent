"""Add durable resume summary history and vacancy AI claims.

Revision ID: 0006_resume_summary_ai_claims
Revises: 0005_hh_destroy_outbox
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0006_resume_summary_ai_claims"
down_revision = "0005_hh_destroy_outbox"
branch_labels = None
depends_on = None


UUID = postgresql.UUID(as_uuid=True)


def _proposal_state():
    return sa.Enum(
        "pending",
        "succeeded",
        "failed",
        name="resume_proposal_state",
        native_enum=False,
        create_constraint=True,
    )


def upgrade():
    op.add_column("resumes", sa.Column("artifact_digest", sa.String(length=64)))
    op.add_column("resumes", sa.Column("current_summary_version_id", UUID))
    op.create_check_constraint(
        "ck_resumes_artifact_digest_sha256",
        "resumes",
        "artifact_digest IS NULL OR artifact_digest ~ '^[0-9a-f]{64}$'",
    )

    op.create_table(
        "resume_summary_proposals",
        sa.Column("id", UUID, nullable=False),
        sa.Column("user_id", UUID, nullable=False),
        sa.Column("resume_id", UUID, nullable=False),
        sa.Column("source_digest", sa.String(length=64), nullable=False),
        sa.Column(
            "state", _proposal_state(), server_default="pending", nullable=False
        ),
        sa.Column("summary_encrypted", sa.Text()),
        sa.Column("model_provider", sa.String(length=64), nullable=False),
        sa.Column("model_name", sa.String(length=200), nullable=False),
        sa.Column("requested_by_user_id", UUID, nullable=False),
        sa.Column("idempotency_key_hash", sa.String(length=64), nullable=False),
        sa.Column("claim_id", UUID),
        sa.Column("claim_expires_at", sa.DateTime(timezone=True)),
        sa.Column("failure_code", sa.String(length=64)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "source_digest ~ '^[0-9a-f]{64}$'",
            name="ck_resume_summary_proposals_source_sha256",
        ),
        sa.CheckConstraint(
            "idempotency_key_hash ~ '^[0-9a-f]{64}$'",
            name="ck_resume_summary_proposals_idempotency_sha256",
        ),
        sa.CheckConstraint(
            "requested_by_user_id = user_id",
            name="ck_resume_summary_proposals_requester_owner",
        ),
        sa.CheckConstraint(
            "(state = 'pending' AND claim_id IS NOT NULL "
            "AND claim_expires_at IS NOT NULL AND summary_encrypted IS NULL "
            "AND failure_code IS NULL) OR "
            "(state = 'succeeded' AND claim_id IS NULL "
            "AND claim_expires_at IS NULL AND summary_encrypted IS NOT NULL "
            "AND failure_code IS NULL) OR "
            "(state = 'failed' AND claim_id IS NULL "
            "AND claim_expires_at IS NULL AND summary_encrypted IS NULL "
            "AND failure_code IS NOT NULL)",
            name="ck_resume_summary_proposals_state_payload",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["requested_by_user_id"], ["users.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["resume_id", "user_id"],
            ["resumes.id", "resumes.user_id"],
            name="fk_resume_summary_proposals_resume_user",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "id",
            "user_id",
            "resume_id",
            name="uq_resume_summary_proposals_id_user_resume",
        ),
        sa.UniqueConstraint(
            "resume_id",
            "idempotency_key_hash",
            name="uq_resume_summary_proposals_idempotency",
        ),
        sa.UniqueConstraint(
            "claim_id", name="uq_resume_summary_proposals_claim"
        ),
    )

    op.create_table(
        "resume_summary_versions",
        sa.Column("id", UUID, nullable=False),
        sa.Column("user_id", UUID, nullable=False),
        sa.Column("resume_id", UUID, nullable=False),
        sa.Column("proposal_id", UUID, nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("source_digest", sa.String(length=64), nullable=False),
        sa.Column("summary_encrypted", sa.Text(), nullable=False),
        sa.Column("confirmed_by_user_id", UUID, nullable=False),
        sa.Column(
            "confirmation_idempotency_hash", sa.String(length=64), nullable=False
        ),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "version > 0", name="ck_resume_summary_versions_positive"
        ),
        sa.CheckConstraint(
            "source_digest ~ '^[0-9a-f]{64}$'",
            name="ck_resume_summary_versions_source_sha256",
        ),
        sa.CheckConstraint(
            "confirmation_idempotency_hash ~ '^[0-9a-f]{64}$'",
            name="ck_resume_summary_versions_confirmation_sha256",
        ),
        sa.CheckConstraint(
            "confirmed_by_user_id = user_id",
            name="ck_resume_summary_versions_confirmer_owner",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["confirmed_by_user_id"], ["users.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["resume_id", "user_id"],
            ["resumes.id", "resumes.user_id"],
            name="fk_resume_summary_versions_resume_user",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["proposal_id", "user_id", "resume_id"],
            [
                "resume_summary_proposals.id",
                "resume_summary_proposals.user_id",
                "resume_summary_proposals.resume_id",
            ],
            name="fk_resume_summary_versions_proposal_user_resume",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "id",
            "user_id",
            "resume_id",
            name="uq_resume_summary_versions_id_user_resume",
        ),
        sa.UniqueConstraint(
            "resume_id",
            "version",
            name="uq_resume_summary_versions_resume_version",
        ),
        sa.UniqueConstraint(
            "proposal_id", name="uq_resume_summary_versions_proposal"
        ),
        sa.UniqueConstraint(
            "resume_id",
            "confirmation_idempotency_hash",
            name="uq_resume_summary_versions_confirmation_idempotency",
        ),
    )

    op.create_foreign_key(
        "fk_resumes_current_summary_version_user",
        "resumes",
        "resume_summary_versions",
        ["current_summary_version_id", "user_id", "id"],
        ["id", "user_id", "resume_id"],
        deferrable=True,
        initially="DEFERRED",
    )

    for name, column_type in (
        ("confirmed_summary_version_id", UUID),
        ("ai_claim_id", UUID),
        ("ai_claim_kind", sa.String(length=32)),
        ("ai_claim_source_state", sa.String(length=32)),
        ("ai_claim_expires_at", sa.DateTime(timezone=True)),
        ("ai_claim_summary_version_id", UUID),
        ("ai_claim_profile_version_id", UUID),
    ):
        op.add_column("vacancies", sa.Column(name, column_type))
    op.create_foreign_key(
        "fk_vacancies_confirmed_summary_user_resume",
        "vacancies",
        "resume_summary_versions",
        ["confirmed_summary_version_id", "user_id", "resume_id"],
        ["id", "user_id", "resume_id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_vacancies_ai_claim_summary_user_resume",
        "vacancies",
        "resume_summary_versions",
        ["ai_claim_summary_version_id", "user_id", "resume_id"],
        ["id", "user_id", "resume_id"],
        ondelete="RESTRICT",
    )
    op.create_unique_constraint(
        "uq_vacancies_ai_claim", "vacancies", ["ai_claim_id"]
    )
    op.create_check_constraint(
        "ck_vacancies_ai_claim_consistent",
        "vacancies",
        "(ai_claim_id IS NULL AND ai_claim_kind IS NULL "
        "AND ai_claim_source_state IS NULL "
        "AND ai_claim_expires_at IS NULL "
        "AND ai_claim_summary_version_id IS NULL "
        "AND ai_claim_profile_version_id IS NULL) OR "
        "(ai_claim_id IS NOT NULL "
        "AND ai_claim_kind IN ('relevance', 'letter') "
        "AND ai_claim_source_state = 'found' "
        "AND state = ai_claim_source_state "
        "AND ai_claim_expires_at IS NOT NULL "
        "AND ai_claim_summary_version_id = confirmed_summary_version_id "
        "AND ai_claim_profile_version_id IS NOT DISTINCT FROM profile_version_id)",
    )


def downgrade():
    op.drop_constraint(
        "ck_vacancies_ai_claim_consistent", "vacancies", type_="check"
    )
    op.drop_constraint("uq_vacancies_ai_claim", "vacancies", type_="unique")
    op.drop_constraint(
        "fk_vacancies_ai_claim_summary_user_resume",
        "vacancies",
        type_="foreignkey",
    )
    op.drop_constraint(
        "fk_vacancies_confirmed_summary_user_resume",
        "vacancies",
        type_="foreignkey",
    )
    for name in (
        "ai_claim_profile_version_id",
        "ai_claim_summary_version_id",
        "ai_claim_expires_at",
        "ai_claim_source_state",
        "ai_claim_kind",
        "ai_claim_id",
        "confirmed_summary_version_id",
    ):
        op.drop_column("vacancies", name)
    op.drop_constraint(
        "fk_resumes_current_summary_version_user",
        "resumes",
        type_="foreignkey",
    )
    op.drop_table("resume_summary_versions")
    op.drop_table("resume_summary_proposals")
    op.drop_constraint(
        "ck_resumes_artifact_digest_sha256", "resumes", type_="check"
    )
    op.drop_column("resumes", "current_summary_version_id")
    op.drop_column("resumes", "artifact_digest")
