"""Remember each swapped item's title on the swap

Revision ID: f8a9b0c1d2e3
Revises: e8f9a0b1c2d3
Create Date: 2026-12-25

An owner may now delete a listing after it was swapped, given or lent (its photos go with it).
The swap and its reviews stay, so each leg keeps the item's title: the swaps page and the profile
can still say "Red dress (Clothes)" once the listing is gone.

Saved when the swap is proposed and again at handover. Existing swaps are not filled in (the site
isn't live yet). Nullable, so the live code (which doesn't send it) keeps working until deployed.
"""
from typing import Sequence, Union

from alembic import op

revision: str = 'f8a9b0c1d2e3'
down_revision: Union[str, Sequence[str], None] = 'e8f9a0b1c2d3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TABLE swap_legs ADD COLUMN IF NOT EXISTS listing_title TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE swap_legs DROP COLUMN IF EXISTS listing_title")
