"""offer_type: give items away for free

Revision ID: e5f6a7b8c9d0
Revises: d4e5f6a7b8c9
Create Date: 2026-11-19 00:00:00.000000

What the owner wants in return, on every item table (books, clothes, caravans). Not homes:
homes can't be given away for free. (The "others" table gets the same column when it is
created in the next migration.)
  swap          the owner wants something back (what every listing was until now)
  free          just take it
  swap_or_free  a swap is nice, but it's fine to just take it
Separate from exchange_method, which answers a different question (pickup or shipping).
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'e5f6a7b8c9d0'
down_revision: Union[str, Sequence[str], None] = 'd4e5f6a7b8c9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OFFER_TYPE_TABLES = ("books", "clothes", "caravans")


def upgrade() -> None:
    for table in OFFER_TYPE_TABLES:
        # DEFAULT 'swap': every existing listing keeps behaving exactly as before
        op.execute(f"""
            ALTER TABLE {table} ADD COLUMN IF NOT EXISTS offer_type VARCHAR(20) NOT NULL DEFAULT 'swap';
            ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {table}_offer_type_check;
            ALTER TABLE {table} ADD CONSTRAINT {table}_offer_type_check
                CHECK (offer_type IN ('swap', 'free', 'swap_or_free'));
        """)


def downgrade() -> None:
    for table in OFFER_TYPE_TABLES:
        op.execute(f"""
            ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {table}_offer_type_check;
            ALTER TABLE {table} DROP COLUMN IF EXISTS offer_type;
        """)
