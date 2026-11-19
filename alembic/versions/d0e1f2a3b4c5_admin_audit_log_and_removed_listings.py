"""admin audit log and admin-removed listings

Revision ID: d0e1f2a3b4c5
Revises: c9d0e1f2a3b4
Create Date: 2026-11-19 00:00:04.000000

- admin_actions: every admin action (ban, unban, grant or remove admin, resolve or dismiss a
  report, cancel a swap, remove or restore a listing) with who did it, to what, and why.
  Rows are only ever added; the API has no way to change or delete them
- listing status 'removed': taken down by an admin (for example after a report). Hidden
  everywhere, and the owner can't publish it again; only an admin can restore it
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'd0e1f2a3b4c5'
down_revision: Union[str, Sequence[str], None] = 'c9d0e1f2a3b4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = ("homes", "books", "clothes", "caravans", "others")
WITH_REMOVED = "'draft', 'published', 'paused', 'swapped', 'given', 'lent', 'removed'"
WITHOUT_REMOVED = "'draft', 'published', 'paused', 'swapped', 'given', 'lent'"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS admin_actions (
            id           BIGSERIAL PRIMARY KEY,
            -- kept even if the admin's account is deleted later
            admin_uid    VARCHAR(128) NOT NULL,
            action       VARCHAR(40)  NOT NULL,
            target_type  VARCHAR(20)  NOT NULL CHECK (target_type IN ('user', 'listing', 'report', 'swap')),
            target_id    VARCHAR(128) NOT NULL,
            reason       TEXT,
            details      JSONB NOT NULL DEFAULT '{}',
            created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_admin_actions_created ON admin_actions(created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_admin_actions_target ON admin_actions(target_type, target_id);
    """)
    for table in TABLES:
        op.execute(f"""
            ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {table}_status_check;
            ALTER TABLE {table} ADD CONSTRAINT {table}_status_check CHECK (status IN ({WITH_REMOVED}));
        """)


def downgrade() -> None:
    for table in TABLES:
        op.execute(f"""
            UPDATE {table} SET status = 'paused' WHERE status = 'removed';
            ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {table}_status_check;
            ALTER TABLE {table} ADD CONSTRAINT {table}_status_check CHECK (status IN ({WITHOUT_REMOVED}));
        """)
    op.execute("DROP TABLE IF EXISTS admin_actions;")
