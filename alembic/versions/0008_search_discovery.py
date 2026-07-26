"""Add durable search leases and immutable discovery events.

Revision ID: 0008_search_discovery
Revises: 0007_pdf_leases_immutable
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0008_search_discovery"
down_revision = "0007_pdf_leases_immutable"
branch_labels = None
depends_on = None


UUID = postgresql.UUID(as_uuid=True)


def upgrade():
    op.create_table(
        "search_jobs",
        sa.Column("id", UUID, nullable=False),
        sa.Column("user_id", UUID, nullable=False),
        sa.Column("profile_id", UUID, nullable=False),
        sa.Column("profile_version_id", UUID, nullable=False),
        sa.Column("scheduled_slot", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "state",
            sa.Enum(
                "scheduled",
                "queued",
                "running",
                "succeeded",
                "failed",
                name="search_job_state",
                native_enum=False,
                create_constraint=True,
            ),
            server_default="scheduled",
            nullable=False,
        ),
        sa.Column("enqueued_at", sa.DateTime(timezone=True)),
        sa.Column("claim_id", UUID),
        sa.Column("claimed_at", sa.DateTime(timezone=True)),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("failure_code", sa.String(length=64)),
        sa.Column("attempt_count", sa.Integer(), server_default="0", nullable=False),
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
        sa.CheckConstraint("attempt_count >= 0", name="ck_search_jobs_attempts"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["profile_id", "user_id"],
            ["search_profiles.id", "search_profiles.user_id"],
            name="fk_search_jobs_profile_user",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["profile_version_id", "user_id"],
            ["search_profile_versions.id", "search_profile_versions.user_id"],
            name="fk_search_jobs_profile_version_user",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("claim_id", name="uq_search_jobs_claim"),
        sa.UniqueConstraint(
            "profile_version_id",
            "scheduled_slot",
            name="uq_search_jobs_version_slot",
        ),
    )
    op.create_index(
        "ix_search_jobs_dispatch",
        "search_jobs",
        ["state", "enqueued_at", "scheduled_slot"],
    )
    op.create_index(
        "ix_search_jobs_lease",
        "search_jobs",
        ["state", "lease_expires_at"],
    )

    op.add_column(
        "vacancies", sa.Column("filtered_at", sa.DateTime(timezone=True))
    )
    op.execute(
        "UPDATE vacancies SET filtered_at = found_at WHERE state = 'filtered'"
    )
    op.create_table(
        "vacancy_events",
        sa.Column("id", UUID, nullable=False),
        sa.Column("user_id", UUID, nullable=False),
        sa.Column("vacancy_id", UUID, nullable=False),
        sa.Column("profile_version_id", UUID, nullable=False),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("failure_code", sa.String(length=64)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "event_type IN ('found', 'filtered', 'delivered', 'failure')",
            name="ck_vacancy_events_type",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["vacancy_id", "user_id"],
            ["vacancies.id", "vacancies.user_id"],
            name="fk_vacancy_events_vacancy_user",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["profile_version_id", "user_id"],
            ["search_profile_versions.id", "search_profile_versions.user_id"],
            name="fk_vacancy_events_profile_version_user",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "vacancy_id", "event_type", name="uq_vacancy_events_type"
        ),
    )
    op.create_index(
        "ix_vacancy_events_user_time",
        "vacancy_events",
        ["user_id", "occurred_at"],
    )

    op.execute(
        """
        CREATE FUNCTION preserve_vacancy_discovery_timestamps()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                NEW.found_at := OLD.found_at;
                IF OLD.filtered_at IS NOT NULL THEN
                    NEW.filtered_at := OLD.filtered_at;
                END IF;
                IF OLD.delivered_at IS NOT NULL THEN
                    NEW.delivered_at := OLD.delivered_at;
                END IF;
            END IF;
            IF NEW.state = 'filtered' AND NEW.filtered_at IS NULL THEN
                NEW.filtered_at := clock_timestamp();
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_vacancy_discovery_timestamps
        BEFORE INSERT OR UPDATE ON vacancies
        FOR EACH ROW
        EXECUTE FUNCTION preserve_vacancy_discovery_timestamps()
        """
    )
    op.execute(
        """
        CREATE FUNCTION reject_vacancy_event_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'vacancy events are immutable'
                USING ERRCODE = '55000';
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_vacancy_events_immutable
        BEFORE UPDATE ON vacancy_events
        FOR EACH ROW
        EXECUTE FUNCTION reject_vacancy_event_mutation()
        """
    )


def downgrade():
    op.execute(
        "DROP TRIGGER trg_vacancy_events_immutable ON vacancy_events"
    )
    op.execute("DROP FUNCTION reject_vacancy_event_mutation()")
    op.execute(
        "DROP TRIGGER trg_vacancy_discovery_timestamps ON vacancies"
    )
    op.execute("DROP FUNCTION preserve_vacancy_discovery_timestamps()")
    op.drop_index("ix_vacancy_events_user_time", table_name="vacancy_events")
    op.drop_table("vacancy_events")
    op.drop_column("vacancies", "filtered_at")
    op.drop_index("ix_search_jobs_lease", table_name="search_jobs")
    op.drop_index("ix_search_jobs_dispatch", table_name="search_jobs")
    op.drop_table("search_jobs")
