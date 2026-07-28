"""Add immutable billing quotes/events and Telegram Stars metadata.

Revision ID: 0010_subscriptions_stars
Revises: 0009_trial_approval
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID


revision = "0010_subscriptions_stars"
down_revision = "0009_trial_approval"
branch_labels = None
depends_on = None


def enum_type(*values, name):
    return sa.Enum(
        *values,
        name=name,
        native_enum=False,
        create_constraint=True,
    )


def upgrade():
    op.add_column("users", sa.Column("launch_slot", sa.SmallInteger()))
    op.create_unique_constraint("uq_users_launch_slot", "users", ["launch_slot"])
    op.create_check_constraint(
        "ck_users_launch_slot",
        "users",
        "launch_slot IS NULL OR launch_slot BETWEEN 1 AND 100",
    )
    op.alter_column(
        "users",
        "launch_eligible",
        existing_type=sa.Boolean(),
        existing_nullable=False,
        server_default=sa.text("false"),
    )
    op.drop_constraint("payment_state", "payments", type_="check")
    op.alter_column(
        "payments",
        "status",
        existing_type=sa.String(length=9),
        type_=sa.String(length=14),
        existing_nullable=False,
        existing_server_default="pending",
    )
    op.create_check_constraint(
        "payment_state",
        "payments",
        "status IN ('pending', 'paid', 'refund_pending', 'failed', "
        "'cancelled', 'refunded')",
    )

    op.create_table(
        "billing_quotes",
        sa.Column("id", UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", UUID(as_uuid=True), nullable=False),
        sa.Column(
            "provider",
            enum_type(
                "telegram_stars",
                "robokassa",
                name="billing_quote_provider",
            ),
            nullable=False,
        ),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("gross_amount", sa.BigInteger(), nullable=False),
        sa.Column(
            "quoted_starts_at", sa.DateTime(timezone=True), nullable=False
        ),
        sa.Column(
            "quoted_ends_at", sa.DateTime(timezone=True), nullable=False
        ),
        sa.Column(
            "promotional_price",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "regular_reference_rub",
            sa.Integer(),
            server_default="700",
            nullable=False,
        ),
        sa.Column(
            "launch_reference_rub",
            sa.Integer(),
            server_default="290",
            nullable=False,
        ),
        sa.Column("subscription_price_stars", sa.BigInteger(), nullable=False),
        sa.Column("regular_price_stars", sa.BigInteger(), nullable=False),
        sa.Column(
            "invoice_payload_hash", sa.String(length=64), nullable=False
        ),
        sa.Column("expected_telegram_id", sa.BigInteger()),
        sa.Column("expected_bot_id", sa.BigInteger()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True)),
        sa.Column("promotion_reserved_at", sa.DateTime(timezone=True)),
        sa.Column(
            "promotion_reservation_expires_at",
            sa.DateTime(timezone=True),
        ),
        sa.Column("pre_checkout_query_id", sa.String(length=255)),
        sa.Column("pre_checkout_accepted_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "gross_amount > 0", name="ck_billing_quotes_positive_amount"
        ),
        sa.CheckConstraint(
            "quoted_ends_at > quoted_starts_at",
            name="ck_billing_quotes_positive_period",
        ),
        sa.CheckConstraint(
            "invoice_payload_hash ~ '^[0-9a-f]{64}$'",
            name="ck_billing_quotes_invoice_payload_sha256",
        ),
        sa.CheckConstraint(
            "regular_reference_rub = 700 AND launch_reference_rub = 290",
            name="ck_billing_quotes_launch_reference",
        ),
        sa.CheckConstraint(
            "(promotion_reserved_at IS NULL AND "
            "promotion_reservation_expires_at IS NULL) OR "
            "(promotion_reserved_at IS NOT NULL AND "
            "promotion_reservation_expires_at > promotion_reserved_at)",
            name="ck_billing_quotes_promotion_reservation",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "id", "user_id", name="uq_billing_quotes_id_user"
        ),
        sa.UniqueConstraint(
            "invoice_payload_hash",
            name="uq_billing_quotes_invoice_payload_hash",
        ),
        sa.UniqueConstraint(
            "pre_checkout_query_id",
            name="uq_billing_quotes_pre_checkout_query",
        ),
    )
    op.create_index(
        "ix_billing_quotes_user_created",
        "billing_quotes",
        ["user_id", "created_at"],
        unique=False,
    )

    op.add_column(
        "payments", sa.Column("quote_id", UUID(as_uuid=True), nullable=True)
    )
    op.add_column(
        "payments",
        sa.Column("provider_payment_charge_id", sa.String(length=255)),
    )
    op.create_unique_constraint("uq_payments_id_user", "payments", ["id", "user_id"])
    op.create_unique_constraint(
        "uq_payment_provider_charge",
        "payments",
        ["provider", "provider_payment_charge_id"],
    )
    op.create_foreign_key(
        "fk_payments_quote_user",
        "payments",
        "billing_quotes",
        ["quote_id", "user_id"],
        ["id", "user_id"],
        ondelete="RESTRICT",
    )

    op.create_table(
        "payment_event_records",
        sa.Column("id", UUID(as_uuid=True), nullable=False),
        sa.Column("payment_id", UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", UUID(as_uuid=True), nullable=False),
        sa.Column(
            "provider",
            enum_type(
                "telegram_stars",
                "robokassa",
                name="payment_event_provider",
            ),
            nullable=False,
        ),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("provider_charge_id", sa.String(length=255), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("details", JSONB()),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "event_type IN "
            "('successful_payment', 'refund_requested', 'refunded')",
            name="ck_payment_events_type",
        ),
        sa.ForeignKeyConstraint(
            ["payment_id", "user_id"],
            ["payments.id", "payments.user_id"],
            name="fk_payment_events_payment_user",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "provider",
            "event_type",
            "provider_charge_id",
            name="uq_payment_event_provider_type_charge",
        ),
    )
    op.create_index(
        "ix_payment_events_user_created",
        "payment_event_records",
        ["user_id", "created_at"],
        unique=False,
    )

    op.execute(
        """
        CREATE FUNCTION reject_billing_quote_input_update()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF ROW(
                NEW.id, NEW.user_id, NEW.provider, NEW.currency,
                NEW.gross_amount, NEW.quoted_starts_at, NEW.quoted_ends_at,
                NEW.promotional_price, NEW.regular_reference_rub,
                NEW.launch_reference_rub, NEW.subscription_price_stars,
                NEW.regular_price_stars, NEW.invoice_payload_hash,
                NEW.expected_telegram_id, NEW.expected_bot_id,
                NEW.expires_at, NEW.created_at
            ) IS DISTINCT FROM ROW(
                OLD.id, OLD.user_id, OLD.provider, OLD.currency,
                OLD.gross_amount, OLD.quoted_starts_at, OLD.quoted_ends_at,
                OLD.promotional_price, OLD.regular_reference_rub,
                OLD.launch_reference_rub, OLD.subscription_price_stars,
                OLD.regular_price_stars, OLD.invoice_payload_hash,
                OLD.expected_telegram_id, OLD.expected_bot_id,
                OLD.expires_at, OLD.created_at
            ) THEN
                RAISE EXCEPTION 'billing quote inputs are immutable';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER billing_quotes_immutable_inputs
        BEFORE UPDATE ON billing_quotes
        FOR EACH ROW EXECUTE FUNCTION reject_billing_quote_input_update()
        """
    )
    op.execute(
        """
        CREATE FUNCTION reject_payment_event_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'payment events are append-only';
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER payment_events_append_only
        BEFORE UPDATE OR DELETE ON payment_event_records
        FOR EACH ROW EXECUTE FUNCTION reject_payment_event_mutation()
        """
    )


def downgrade():
    op.execute(
        "DROP TRIGGER IF EXISTS payment_events_append_only "
        "ON payment_event_records"
    )
    op.execute("DROP FUNCTION IF EXISTS reject_payment_event_mutation()")
    op.execute(
        "DROP TRIGGER IF EXISTS billing_quotes_immutable_inputs "
        "ON billing_quotes"
    )
    op.execute("DROP FUNCTION IF EXISTS reject_billing_quote_input_update()")
    op.drop_index(
        "ix_payment_events_user_created",
        table_name="payment_event_records",
    )
    op.drop_table("payment_event_records")
    op.drop_constraint(
        "fk_payments_quote_user", "payments", type_="foreignkey"
    )
    op.drop_constraint(
        "uq_payment_provider_charge", "payments", type_="unique"
    )
    op.drop_constraint("uq_payments_id_user", "payments", type_="unique")
    op.drop_column("payments", "provider_payment_charge_id")
    op.drop_column("payments", "quote_id")
    op.drop_index(
        "ix_billing_quotes_user_created", table_name="billing_quotes"
    )
    op.drop_table("billing_quotes")
    op.execute(
        "UPDATE payments SET status = 'paid' "
        "WHERE status = 'refund_pending'"
    )
    op.drop_constraint("payment_state", "payments", type_="check")
    op.alter_column(
        "payments",
        "status",
        existing_type=sa.String(length=14),
        type_=sa.String(length=9),
        existing_nullable=False,
        existing_server_default="pending",
    )
    op.create_check_constraint(
        "payment_state",
        "payments",
        "status IN ('pending', 'paid', 'failed', 'cancelled', 'refunded')",
    )
    op.alter_column(
        "users",
        "launch_eligible",
        existing_type=sa.Boolean(),
        existing_nullable=False,
        server_default=sa.text("true"),
    )
    op.drop_constraint("ck_users_launch_slot", "users", type_="check")
    op.drop_constraint("uq_users_launch_slot", "users", type_="unique")
    op.drop_column("users", "launch_slot")
