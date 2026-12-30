"""Enforce append-only event and rule terms, keep retries byte-stable."""

from alembic import op

revision = "002_integrity"
down_revision = "001_monitor"


def upgrade():
    op.execute("""
        CREATE FUNCTION reject_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          RAISE EXCEPTION 'Immutable record';
        END;
        $$;
        CREATE TRIGGER immutable_event BEFORE UPDATE ON events
          FOR EACH ROW EXECUTE FUNCTION reject_change();
        CREATE TRIGGER immutable_revision BEFORE UPDATE OR DELETE ON revisions
          FOR EACH ROW EXECUTE FUNCTION reject_change();
        CREATE TRIGGER immutable_pair BEFORE UPDATE ON rules
          FOR EACH ROW EXECUTE FUNCTION reject_change();
        ALTER TABLE jobs ADD COLUMN body bytea;
        CREATE INDEX incident_time ON incidents(project,detected_at,id);
        CREATE INDEX checks_time ON expectations(project,due_at,id);
        CREATE INDEX audit_target ON audit(project,target,id);
    """)
