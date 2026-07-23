"""Preserve immutable terminal failure timestamps for status aggregates.

Revision ID: 0002_terminal_failure_timestamps
Revises: 0001_multi_user_core
"""

from alembic import op
import sqlalchemy as sa


revision = "0002_terminal_failure_timestamps"
down_revision = "0001_multi_user_core"
branch_labels = None
depends_on = None


def _function(table):
    return """
    CREATE FUNCTION set_%(table)s_terminal_failure_at() RETURNS trigger AS $$
    BEGIN
      IF TG_OP = 'UPDATE' AND OLD.terminal_failure_at IS NOT NULL THEN
        NEW.terminal_failure_at := OLD.terminal_failure_at;
      ELSIF NEW.state = 'failed' THEN
        NEW.terminal_failure_at := COALESCE(NEW.terminal_failure_at, clock_timestamp());
      ELSE
        NEW.terminal_failure_at := NULL;
      END IF;
      RETURN NEW;
    END;
    $$ LANGUAGE plpgsql
    """ % {"table": table}


def upgrade():
    op.add_column("vacancies", sa.Column("terminal_failure_at", sa.DateTime(timezone=True)))
    op.add_column("submission_attempts", sa.Column("terminal_failure_at", sa.DateTime(timezone=True)))
    op.execute("UPDATE vacancies SET terminal_failure_at = updated_at WHERE state = 'failed'")
    op.execute("UPDATE submission_attempts SET terminal_failure_at = updated_at WHERE state = 'failed'")
    for table in ("vacancies", "submission_attempts"):
        op.execute(_function(table))
        op.execute(
            "CREATE TRIGGER %s_terminal_failure_at_immutable "
            "BEFORE INSERT OR UPDATE ON %s FOR EACH ROW "
            "EXECUTE FUNCTION set_%s_terminal_failure_at()" % (table, table, table)
        )


def downgrade():
    for table in ("submission_attempts", "vacancies"):
        op.execute("DROP TRIGGER IF EXISTS %s_terminal_failure_at_immutable ON %s" % (table, table))
        op.execute("DROP FUNCTION IF EXISTS set_%s_terminal_failure_at()" % table)
        op.drop_column(table, "terminal_failure_at")
