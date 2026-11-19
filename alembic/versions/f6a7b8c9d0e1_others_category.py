"""others category

Revision ID: f6a7b8c9d0e1
Revises: e5f6a7b8c9d0
Create Date: 2026-11-19 00:00:01.000000

New listing category "others" for everything that isn't a home, book, clothes or caravan.
item_type is a fixed list (not free text) so filters and wishlist matching are reliable.
Unlike the older listing tables, it does NOT copy the owner's email, name or photo: those
are read from users only (copying them caused the earlier privacy leak).

The two database rules that list the categories by name (wishlists, favorites) now include
"others".
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'f6a7b8c9d0e1'
down_revision: Union[str, Sequence[str], None] = 'e5f6a7b8c9d0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

CATEGORIES_WITH_OTHERS = "'homes', 'books', 'clothes', 'caravans', 'others'"
CATEGORIES_WITHOUT_OTHERS = "'homes', 'books', 'clothes', 'caravans'"


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS others (
            listing_id          UUID PRIMARY KEY,
            owner_firebase_uid  VARCHAR(100) NOT NULL
                                REFERENCES users(owner_firebase_uid) ON DELETE CASCADE,

            -- What it is
            title       VARCHAR(200) NOT NULL,
            item_type   VARCHAR(30)  NOT NULL CHECK (item_type IN (
                          'electronics', 'toys_games', 'sports_outdoors', 'tools_diy',
                          'kitchen_home', 'furniture', 'music_instruments', 'baby_kids',
                          'garden', 'art_crafts', 'other')),
            condition   VARCHAR(20)  NOT NULL CHECK (condition IN (
                          'new', 'like_new', 'very_good', 'good', 'used', 'for_parts')),

            -- Where and how
            city             VARCHAR(100) NOT NULL,
            country          VARCHAR(100) NOT NULL,
            exchange_method  VARCHAR(30)  NOT NULL CHECK (exchange_method IN (
                               'pickup_only', 'shipping_possible', 'both')),
            item_size        VARCHAR(20)  CHECK (item_size IN (
                               'fits_in_hand', 'fits_in_bag', 'fits_in_car', 'needs_a_van')),
            offer_type       VARCHAR(20)  NOT NULL DEFAULT 'swap' CHECK (offer_type IN (
                               'swap', 'free', 'swap_or_free')),

            -- Optional details
            brand        VARCHAR(100),
            model        VARCHAR(100),
            defects      VARCHAR(500),
            description  TEXT,

            -- Status and time
            status      VARCHAR(20) NOT NULL DEFAULT 'published'
                        CHECK (status IN ('draft', 'published', 'archived')),
            created_at  TIMESTAMPTZ DEFAULT NOW(),
            updated_at  TIMESTAMPTZ DEFAULT NOW()
        );

        CREATE INDEX IF NOT EXISTS idx_others_owner ON others(owner_firebase_uid);
        CREATE INDEX IF NOT EXISTS idx_others_item_type ON others(item_type);
    """)

    op.execute(f"""
        ALTER TABLE wishlists DROP CONSTRAINT IF EXISTS wishlists_category_check;
        ALTER TABLE wishlists ADD CONSTRAINT wishlists_category_check
            CHECK (category IN ({CATEGORIES_WITH_OTHERS}));

        ALTER TABLE favorites DROP CONSTRAINT IF EXISTS favorites_category_check;
        ALTER TABLE favorites ADD CONSTRAINT favorites_category_check
            CHECK (category IN ({CATEGORIES_WITH_OTHERS}));
    """)


def downgrade() -> None:
    op.execute(f"""
        -- Rows that point at "others" can't exist without the category
        DELETE FROM favorites WHERE category = 'others';
        DELETE FROM wishlists WHERE category = 'others';
        DELETE FROM images WHERE category = 'others';

        ALTER TABLE favorites DROP CONSTRAINT IF EXISTS favorites_category_check;
        ALTER TABLE favorites ADD CONSTRAINT favorites_category_check
            CHECK (category IN ({CATEGORIES_WITHOUT_OTHERS}));

        ALTER TABLE wishlists DROP CONSTRAINT IF EXISTS wishlists_category_check;
        ALTER TABLE wishlists ADD CONSTRAINT wishlists_category_check
            CHECK (category IN ({CATEGORIES_WITHOUT_OTHERS}));

        DROP TABLE IF EXISTS others;
    """)
