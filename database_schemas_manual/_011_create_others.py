import asyncio

from app.database.connection import get_db_connection


def create_others_table_sql():
    """Return SQL statement to create the 'others' table (kept in sync with migration f6a7b8c9d0e1)."""

    return """
    CREATE TABLE IF NOT EXISTS others (
        listing_id          UUID PRIMARY KEY,
        owner_firebase_uid  VARCHAR(100) NOT NULL
                            REFERENCES users(owner_firebase_uid) ON DELETE CASCADE,

        title       VARCHAR(200) NOT NULL,
        item_type   VARCHAR(30)  NOT NULL CHECK (item_type IN (
                      'electronics', 'toys_games', 'sports_outdoors', 'tools_diy',
                      'kitchen_home', 'furniture', 'music_instruments', 'baby_kids',
                      'garden', 'art_crafts', 'other')),
        condition   VARCHAR(20)  NOT NULL CHECK (condition IN (
                      'new', 'like_new', 'very_good', 'good', 'used', 'for_parts')),

        city             VARCHAR(100) NOT NULL,  -- GeoNames spelling ("Zürich")
        country          VARCHAR(100) NOT NULL,  -- ISO code ("CH")
        exchange_method  VARCHAR(30)  NOT NULL CHECK (exchange_method IN (
                           'pickup_only', 'shipping_possible', 'both')),
        item_size        VARCHAR(20)  CHECK (item_size IN (
                           'fits_in_hand', 'fits_in_bag', 'fits_in_car', 'needs_a_van')),
        offer_type       VARCHAR(20)  NOT NULL DEFAULT 'swap' CHECK (offer_type IN (
                           'swap', 'free', 'swap_or_free')),

        brand        VARCHAR(100),
        model        VARCHAR(100),
        defects      VARCHAR(500),
        description  TEXT,

        status VARCHAR(20) NOT NULL DEFAULT 'published' CHECK (status IN ('draft', 'published', 'paused', 'swapped', 'given', 'lent', 'removed')),
        -- the last completed swap this listing was part of
        swap_chain_id UUID REFERENCES swap_chains(chain_id) ON DELETE SET NULL,
        created_at  TIMESTAMPTZ DEFAULT NOW(),
        updated_at  TIMESTAMPTZ DEFAULT NOW()
    );

    CREATE INDEX IF NOT EXISTS idx_others_owner ON others(owner_firebase_uid);
    CREATE INDEX IF NOT EXISTS idx_others_item_type ON others(item_type);
    """


def main():
    """Main function to create the 'others' table."""

    async def run():
        conn = await get_db_connection()
        try:
            await conn.execute(create_others_table_sql())
            print("✅ 'others' table created successfully.")
        except Exception as e:
            print(f"❌ Failed to create 'others' table: {e}")
        finally:
            await conn.close()

    asyncio.run(run())


if __name__ == "__main__":
    main()
