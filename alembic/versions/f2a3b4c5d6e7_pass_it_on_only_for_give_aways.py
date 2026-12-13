"""'Pass it on' only for items that are given away for good

Revision ID: f2a3b4c5d6e7
Revises: e1f2a3b4c5d6
Create Date: 2026-12-13 00:00:00.000000

'Pass it on' (offer_type free) gives an item away, so it is refused when the item comes back
(see app/models/offer_rules.py):
  caravans  can't be free: a caravan swap is a trip, the owner keeps the caravan
  books     can't be free and a loan: a lent book is returned
'Free or swap' stays possible for both.

No data is converted: production has no such listings. A database that has them (old local
seed data) must be reseeded first, or adding the rules fails.
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'f2a3b4c5d6e7'
down_revision: Union[str, Sequence[str], None] = 'e1f2a3b4c5d6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE caravans ADD CONSTRAINT caravans_no_pass_it_on CHECK (offer_type <> 'free');
        ALTER TABLE books ADD CONSTRAINT books_pass_it_on_not_loan
            CHECK (NOT (offer_type = 'free' AND exchange_mode = 'loan'));
    """)


def downgrade() -> None:
    op.execute("""
        ALTER TABLE caravans DROP CONSTRAINT IF EXISTS caravans_no_pass_it_on;
        ALTER TABLE books DROP CONSTRAINT IF EXISTS books_pass_it_on_not_loan;
    """)
