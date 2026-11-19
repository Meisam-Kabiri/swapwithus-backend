"""listing status lifecycle: published, paused, swapped, given, lent

Revision ID: a7b8c9d0e1f2
Revises: f6a7b8c9d0e1
Create Date: 2026-11-19 00:00:02.000000

Listings are never moved to another owner when a swap completes. Instead they get a status,
are hidden from browse, and keep a link to the swap that happened.

  published  available (shown in browse)
  paused     the owner hid it for a while (was "archived", which nothing used)
  swapped    swapped away for good
  given      given away for free
  lent       lent out, comes back ("mark as returned" sets it to published again)
  draft      not finished yet (kept for a future "save for later"; nothing creates it today)

- books and clothes had no status column: added, default 'published'
- homes and caravans defaulted to 'draft', and nothing ever changed it, so every existing home
  and caravan was 'draft' (browse showed them only because it ignored status). Existing
  'draft' rows become 'published' so nothing disappears when browse starts filtering
- swap_chain_id on every listing table: the last completed swap it was part of. A real
  foreign key works here because every swap is in one table (swap_chains)
- swap_chains.cancel_reason: why a swap was cancelled, for example when the item went to
  someone else
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'a7b8c9d0e1f2'
down_revision: Union[str, Sequence[str], None] = 'f6a7b8c9d0e1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = ("homes", "books", "clothes", "caravans", "others")
TABLES_WITHOUT_STATUS = ("books", "clothes")
NEW_STATUSES = "'draft', 'published', 'paused', 'swapped', 'given', 'lent'"


def upgrade() -> None:
    for table in TABLES_WITHOUT_STATUS:
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS status VARCHAR(20) NOT NULL DEFAULT 'published';")

    for table in TABLES:
        op.execute(f"""
            ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {table}_status_check;
            UPDATE {table} SET status = 'published' WHERE status IS NULL OR status = 'draft';
            UPDATE {table} SET status = 'paused' WHERE status = 'archived';
            ALTER TABLE {table} ALTER COLUMN status SET DEFAULT 'published';
            ALTER TABLE {table} ALTER COLUMN status SET NOT NULL;
            ALTER TABLE {table} ADD CONSTRAINT {table}_status_check CHECK (status IN ({NEW_STATUSES}));

            ALTER TABLE {table} ADD COLUMN IF NOT EXISTS swap_chain_id UUID
                REFERENCES swap_chains(chain_id) ON DELETE SET NULL;
        """)

    op.execute("ALTER TABLE swap_chains ADD COLUMN IF NOT EXISTS cancel_reason VARCHAR(200);")


def downgrade() -> None:
    op.execute("ALTER TABLE swap_chains DROP COLUMN IF EXISTS cancel_reason;")

    for table in TABLES:
        op.execute(f"""
            ALTER TABLE {table} DROP COLUMN IF EXISTS swap_chain_id;
            ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {table}_status_check;
        """)
    for table in TABLES_WITHOUT_STATUS:
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS status;")

    # Back to the old values: paused/swapped/given/lent didn't exist
    op.execute("""
        UPDATE homes SET status = 'archived' WHERE status IN ('paused', 'swapped', 'given', 'lent');
        ALTER TABLE homes ALTER COLUMN status SET DEFAULT 'draft';
        ALTER TABLE homes ALTER COLUMN status DROP NOT NULL;
    """)
    for table, default in (("caravans", "draft"), ("others", "published")):
        op.execute(f"""
            UPDATE {table} SET status = 'archived' WHERE status IN ('paused', 'swapped', 'given', 'lent');
            ALTER TABLE {table} ALTER COLUMN status SET DEFAULT '{default}';
            ALTER TABLE {table} ADD CONSTRAINT {table}_status_check
                CHECK (status IN ('draft', 'published', 'archived'));
        """)
