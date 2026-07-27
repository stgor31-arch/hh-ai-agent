"""Add atomic card delivery and approval-only submission claims.

Revision ID: 0009_trial_approval
Revises: 0008_search_discovery
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0009_trial_approval"
down_revision = "0008_search_discovery"
branch_labels = None
depends_on = None


UUID = postgresql.UUID(as_uuid=True)


def _replace_check(table, name, expression):
    op.drop_constraint(name, table, type_="check")
    op.create_check_constraint(name, table, expression)


def upgrade():
    op.add_column(
        "users",
        sa.Column("identity_conflicted_at", sa.DateTime(timezone=True)),
    )
    op.drop_constraint(
        "uq_hh_accounts_identity_hash", "hh_accounts", type_="unique"
    )
    op.add_column(
        "hh_accounts", sa.Column("hh_identity_version", sa.String(length=16))
    )
    op.add_column(
        "hh_accounts",
        sa.Column("identity_conflicted_at", sa.DateTime(timezone=True)),
    )
    op.execute("UPDATE hh_accounts SET hh_identity_hash = NULL")
    op.create_check_constraint(
        "ck_hh_accounts_identity_fingerprint",
        "hh_accounts",
        "(hh_identity_hash IS NULL AND hh_identity_version IS NULL) OR "
        "(hh_identity_hash ~ '^[0-9a-f]{64}$' "
        "AND hh_identity_version ~ '^v[1-9][0-9]*$')",
    )
    op.create_table(
        "trial_identities",
        sa.Column("id", UUID, nullable=False),
        sa.Column("user_id", UUID),
        sa.Column("telegram_id", sa.BigInteger(), nullable=False),
        sa.Column("hh_identity_hash", sa.String(length=64)),
        sa.Column("hh_identity_version", sa.String(length=16)),
        sa.Column("identity_conflicted_at", sa.DateTime(timezone=True)),
        sa.Column("cards_delivered", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "responses_submitted", sa.Integer(), server_default="0", nullable=False
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(hh_identity_hash IS NULL AND hh_identity_version IS NULL) OR "
            "(hh_identity_hash ~ '^[0-9a-f]{64}$' "
            "AND hh_identity_version ~ '^v[1-9][0-9]*$')",
            name="ck_trial_identities_hh_fingerprint",
        ),
        sa.CheckConstraint(
            "cards_delivered BETWEEN 0 AND 3",
            name="ck_trial_identities_cards",
        ),
        sa.CheckConstraint(
            "responses_submitted BETWEEN 0 AND 3",
            name="ck_trial_identities_responses",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("telegram_id", name="uq_trial_identities_telegram"),
        sa.UniqueConstraint(
            "hh_identity_version",
            "hh_identity_hash",
            name="uq_trial_identities_hh",
        ),
    )
    op.execute(
        "INSERT INTO trial_identities "
        "(id, user_id, telegram_id, cards_delivered, "
        "responses_submitted) "
        "SELECT gen_random_uuid(), u.id, u.telegram_id, "
        "LEAST(u.trial_cards_delivered, 3), "
        "LEAST(u.trial_responses_submitted, 3) "
        "FROM users AS u"
    )
    op.add_column(
        "vacancies",
        sa.Column("delivery_reserved_at", sa.DateTime(timezone=True)),
    )
    op.add_column("notifications", sa.Column("claim_id", UUID))
    op.create_unique_constraint(
        "uq_notifications_claim", "notifications", ["claim_id"]
    )
    op.drop_constraint("notification_state", "notifications", type_="check")
    op.alter_column(
        "notifications",
        "status",
        existing_type=sa.String(length=7),
        type_=sa.String(length=18),
        existing_nullable=False,
    )
    op.create_check_constraint(
        "notification_state",
        "notifications",
        "status IN ('pending', 'sending', 'delivery_uncertain', 'sent', "
        "'failed', 'dead')",
    )
    op.add_column(
        "vacancies",
        sa.Column(
            "delivery_entitlement_kind",
            sa.Enum(
                "trial",
                "paid",
                name="vacancy_delivery_entitlement_kind",
                native_enum=False,
                create_constraint=True,
            ),
        ),
    )
    op.add_column(
        "vacancies",
        sa.Column("telegram_message_id", sa.BigInteger()),
    )
    op.drop_constraint("vacancy_state", "vacancies", type_="check")
    op.alter_column(
        "vacancies",
        "state",
        existing_type=sa.String(length=9),
        type_=sa.String(length=10),
        existing_nullable=False,
    )
    op.create_check_constraint(
        "vacancy_state",
        "vacancies",
        "state IN ('found', 'filtered', 'prepared', 'delivered', 'approved', "
        "'submitting', 'rejected', 'submitted', 'skipped', 'failed')",
    )
    _replace_check(
        "vacancy_events",
        "ck_vacancy_events_type",
        "event_type IN ('found', 'filtered', 'delivered', 'approved', "
        "'rejected', 'submitting', 'submitted', 'failure', "
        "'submission_failure')",
    )

    op.add_column("submission_attempts", sa.Column("claim_id", UUID))
    op.add_column(
        "submission_attempts",
        sa.Column("retry_classification", sa.String(length=64)),
    )
    op.create_unique_constraint(
        "uq_submission_attempts_claim", "submission_attempts", ["claim_id"]
    )
    op.alter_column(
        "submission_attempts", "claimed_at", existing_type=sa.DateTime(timezone=True),
        nullable=True, existing_nullable=False
    )
    op.drop_constraint(
        "submission_state", "submission_attempts", type_="check"
    )
    op.alter_column(
        "submission_attempts",
        "state",
        existing_type=sa.String(length=9),
        type_=sa.String(length=10),
        existing_nullable=False,
    )
    op.execute(
        "UPDATE submission_attempts "
        "SET state = 'submitting', "
        "claim_expires_at = COALESCE(claim_expires_at, clock_timestamp()) "
        "WHERE state = 'claimed'"
    )
    op.execute(
        "UPDATE vacancies AS v SET state = 'submitting' "
        "FROM submission_attempts AS s "
        "WHERE s.vacancy_id = v.id AND s.user_id = v.user_id "
        "AND s.state = 'submitting' AND v.state = 'approved'"
    )
    op.create_check_constraint(
        "submission_state",
        "submission_attempts",
        "state IN ('approved', 'submitting', 'claimed', 'submitted', "
        "'failed', 'cancelled')",
    )


def downgrade():
    op.execute(
        "UPDATE submission_attempts SET state = 'claimed', "
        "claimed_at = COALESCE(claimed_at, approved_at) "
        "WHERE state IN ('approved', 'submitting')"
    )
    op.drop_constraint(
        "submission_state", "submission_attempts", type_="check"
    )
    op.alter_column(
        "submission_attempts",
        "state",
        existing_type=sa.String(length=10),
        type_=sa.String(length=9),
        existing_nullable=False,
    )
    op.create_check_constraint(
        "submission_state",
        "submission_attempts",
        "state IN ('claimed', 'submitted', 'failed', 'cancelled')",
    )
    op.alter_column(
        "submission_attempts", "claimed_at", existing_type=sa.DateTime(timezone=True),
        nullable=False, existing_nullable=True
    )
    op.drop_constraint(
        "uq_submission_attempts_claim", "submission_attempts", type_="unique"
    )
    op.drop_column("submission_attempts", "retry_classification")
    op.drop_column("submission_attempts", "claim_id")

    op.execute(
        "UPDATE vacancies SET state = 'approved' WHERE state = 'submitting'"
    )
    op.drop_constraint("vacancy_state", "vacancies", type_="check")
    op.alter_column(
        "vacancies",
        "state",
        existing_type=sa.String(length=10),
        type_=sa.String(length=9),
        existing_nullable=False,
    )
    op.create_check_constraint(
        "vacancy_state",
        "vacancies",
        "state IN ('found', 'filtered', 'prepared', 'delivered', 'approved', "
        "'rejected', 'submitted', 'skipped', 'failed')",
    )
    op.execute(
        "DELETE FROM vacancy_events WHERE event_type NOT IN "
        "('found', 'filtered', 'delivered', 'failure')"
    )
    _replace_check(
        "vacancy_events",
        "ck_vacancy_events_type",
        "event_type IN ('found', 'filtered', 'delivered', 'failure')",
    )
    op.drop_column("vacancies", "telegram_message_id")
    op.drop_column("vacancies", "delivery_entitlement_kind")
    op.drop_column("vacancies", "delivery_reserved_at")
    op.drop_constraint(
        "uq_notifications_claim", "notifications", type_="unique"
    )
    op.drop_column("notifications", "claim_id")
    op.execute(
        "UPDATE notifications SET status = 'dead', "
        "last_error_code = COALESCE(last_error_code, 'delivery_uncertain') "
        "WHERE status = 'delivery_uncertain'"
    )
    op.drop_constraint("notification_state", "notifications", type_="check")
    op.alter_column(
        "notifications",
        "status",
        existing_type=sa.String(length=18),
        type_=sa.String(length=7),
        existing_nullable=False,
    )
    op.create_check_constraint(
        "notification_state",
        "notifications",
        "status IN ('pending', 'sending', 'sent', 'failed', 'dead')",
    )
    op.drop_table("trial_identities")
    op.drop_constraint(
        "ck_hh_accounts_identity_fingerprint", "hh_accounts", type_="check"
    )
    op.drop_column("hh_accounts", "identity_conflicted_at")
    op.drop_column("hh_accounts", "hh_identity_version")
    op.execute(
        "UPDATE hh_accounts AS h SET hh_identity_hash = NULL "
        "WHERE hh_identity_hash IS NOT NULL AND EXISTS ("
        "SELECT 1 FROM hh_accounts AS earlier "
        "WHERE earlier.hh_identity_hash = h.hh_identity_hash "
        "AND earlier.id::text < h.id::text)"
    )
    op.create_unique_constraint(
        "uq_hh_accounts_identity_hash",
        "hh_accounts",
        ["hh_identity_hash"],
    )
    op.drop_column("users", "identity_conflicted_at")
