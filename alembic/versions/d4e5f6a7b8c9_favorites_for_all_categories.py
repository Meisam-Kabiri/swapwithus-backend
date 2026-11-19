"""favorites for all listing categories

Revision ID: d4e5f6a7b8c9
Revises: c3d4e5f6a7b8
Create Date: 2026-11-10 00:00:00.000000

favorites.listing_id had a foreign key to homes only, so liking a book, caravan or clothes
listing failed. A foreign key can point at one table only, and listings live in four, so:
- drop the foreign key to homes
- add a category column (like images has); the backend checks the listing exists before saving
- fill category for existing rows, and remove rows whose listing no longer exists
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'd4e5f6a7b8c9'
down_revision: Union[str, Sequence[str], None] = 'c3d4e5f6a7b8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE favorites DROP CONSTRAINT IF EXISTS favorites_listing_id_fkey;

        ALTER TABLE favorites ADD COLUMN IF NOT EXISTS category VARCHAR(20);

        UPDATE favorites f
        SET category = l.category
        FROM (
            SELECT listing_id, 'homes' AS category FROM homes
            UNION ALL SELECT listing_id, 'books' FROM books
            UNION ALL SELECT listing_id, 'caravans' FROM caravans
            UNION ALL SELECT listing_id, 'clothes' FROM clothes
        ) l
        WHERE l.listing_id = f.listing_id AND f.category IS NULL;

        -- Rows whose listing is gone can't be shown anyway
        DELETE FROM favorites WHERE category IS NULL;

        ALTER TABLE favorites ALTER COLUMN category SET NOT NULL;

        ALTER TABLE favorites DROP CONSTRAINT IF EXISTS favorites_category_check;
        ALTER TABLE favorites ADD CONSTRAINT favorites_category_check
            CHECK (category IN ('homes', 'books', 'caravans', 'clothes'));
    """)


def downgrade() -> None:
    op.execute("""
        -- The old table could only hold homes
        DELETE FROM favorites WHERE category <> 'homes';

        ALTER TABLE favorites DROP CONSTRAINT IF EXISTS favorites_category_check;
        ALTER TABLE favorites DROP COLUMN IF EXISTS category;

        ALTER TABLE favorites ADD CONSTRAINT favorites_listing_id_fkey
            FOREIGN KEY (listing_id) REFERENCES homes(listing_id) ON DELETE CASCADE;
    """)
