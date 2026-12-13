# import sys
# import os
# sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import asyncio

from app.database.connection import get_db_connection


# for image we are using a separate table
def create_books_table_sql():
    """Return SQL statement to create the 'books' table."""

    return """
  CREATE TABLE IF NOT EXISTS books (
      -- Primary key and timestamps
      listing_id UUID PRIMARY KEY,
      created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      -- published, paused, swapped, given or lent; never moved to another owner
      status VARCHAR(20) NOT NULL DEFAULT 'published' CHECK (status IN ('draft', 'published', 'paused', 'swapped', 'given', 'lent', 'removed')),
      swap_chain_id UUID REFERENCES swap_chains(chain_id) ON DELETE SET NULL,
      updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

      -- Owner (from frontend user data)
      owner_firebase_uid VARCHAR(100) NOT NULL,

      -- Step 1: Property Type
      title VARCHAR(100) NOT NULL,
      author VARCHAR(100) NOT NULL,
      format VARCHAR(20) NOT NULL,
      language VARCHAR(20) NOT NULL,
      condition VARCHAR(20) NULL,
      description TEXT NULL,
      publication_year INTEGER NULL,

      -- Step 2: Capacity & Layout
      country VARCHAR(100) NOT NULL,  -- ISO code ("CH")
      city VARCHAR(100) NOT NULL,  -- GeoNames spelling ("Zürich")
      exchange_method VARCHAR(30) NOT NULL,
      -- What the owner wants back (not homes: homes can't be free)
      offer_type VARCHAR(20) NOT NULL DEFAULT 'swap' CHECK (offer_type IN ('swap', 'free', 'swap_or_free')),
      exchange_mode VARCHAR(30) NOT NULL,
      -- 'Pass it on' gives the book away, so it can't be a loan (a free loan is 'swap_or_free' + loan)
      CONSTRAINT books_pass_it_on_not_loan CHECK (NOT (offer_type = 'free' AND exchange_mode = 'loan')),

      -- Step 3: Location
      genre_tags TEXT[] default '{}',


      FOREIGN KEY (owner_firebase_uid) REFERENCES users(owner_firebase_uid) ON DELETE CASCADE
  );
  
   -- Indexes for users
  CREATE INDEX IF NOT EXISTS idx_books_owner ON books(owner_firebase_uid);
  CREATE INDEX IF NOT EXISTS idx_books_country_city ON books(country, city);
  CREATE INDEX IF NOT EXISTS idx_books_created_at ON books(created_at DESC);


    """


def main():
    """Main function to create the 'home' table."""

    async def run():
        conn = await get_db_connection()
        try:
            create_table_sql = create_books_table_sql()
            await conn.execute(create_table_sql)
            print("✅ 'books' table created successfully.")
        except Exception as e:
            print(f"❌ Failed to create 'home' table: {e}")
        finally:
            await conn.close()

    asyncio.run(run())


if __name__ == "__main__":
    main()
