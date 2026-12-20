import asyncio

from app.database.connection import get_db_connection


def create_reviews_table_sql():
    """Return SQL statement to create the 'reviews' table."""

    return """
    CREATE TABLE IF NOT EXISTS reviews (
      review_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
      created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

      -- Who is reviewing whom
      -- Empty when the writer deleted their account: the review stays, shown as "Deleted user"
      -- (migration d7e8f9a0b1c2)
      reviewer_uid VARCHAR(128) REFERENCES users(owner_firebase_uid) ON DELETE SET NULL,
      reviewee_uid VARCHAR(128) NOT NULL REFERENCES users(owner_firebase_uid) ON DELETE CASCADE,

      -- Associated swap (ensures review is from completed swap)
      -- the swap chain this review is about (migration c9d0e1f2a3b4)
      swap_id UUID NOT NULL REFERENCES swap_chains(chain_id) ON DELETE CASCADE,

      -- 'review' (stars, after a swap) or 'thanks' (a thank-you note for a gift: text only)
      kind VARCHAR(10) NOT NULL DEFAULT 'review' CHECK (kind IN ('review', 'thanks')),

      -- Overall rating (1-5 stars)
      rating INTEGER CHECK (rating >= 1 AND rating <= 5),

      -- Review comment (optional)
      comment TEXT,

      -- Detailed ratings (optional, 1-5 stars each)
      communication_rating INTEGER CHECK (communication_rating >= 1 AND communication_rating <= 5),
      item_condition_rating INTEGER CHECK (item_condition_rating >= 1 AND item_condition_rating <= 5),
      timeliness_rating INTEGER CHECK (timeliness_rating >= 1 AND timeliness_rating <= 5),

      -- Prevent reviewing yourself
      CONSTRAINT no_self_review CHECK (reviewer_uid != reviewee_uid),

      -- Prevent duplicate reviews (one review per swap per user)
      CONSTRAINT reviews_reviewer_reviewee_swap_key UNIQUE (reviewer_uid, reviewee_uid, swap_id),

      -- a review has stars; a thank-you note has text and no stars
      CONSTRAINT reviews_rating_matches_kind CHECK (
          (kind = 'review' AND rating IS NOT NULL)
          OR (kind = 'thanks' AND rating IS NULL AND communication_rating IS NULL
              AND item_condition_rating IS NULL AND timeliness_rating IS NULL AND comment IS NOT NULL)
      )
    );

    -- Indexes for efficient querying
    CREATE INDEX IF NOT EXISTS idx_reviews_reviewer ON reviews(reviewer_uid);
    CREATE INDEX IF NOT EXISTS idx_reviews_reviewee ON reviews(reviewee_uid);
    CREATE INDEX IF NOT EXISTS idx_reviews_swap ON reviews(swap_id);
    CREATE INDEX IF NOT EXISTS idx_reviews_rating ON reviews(rating);
    CREATE INDEX IF NOT EXISTS idx_reviews_created_at ON reviews(created_at DESC);

    """


def main():
    """Main function to create the 'reviews' table."""

    async def run():
        conn = await get_db_connection()
        try:
            create_table_sql = create_reviews_table_sql()
            await conn.execute(create_table_sql)
            print("✅ 'reviews' table created successfully.")
        except Exception as e:
            print(f"❌ Failed to create 'reviews' table: {e}")
        finally:
            await conn.close()

    asyncio.run(run())


if __name__ == "__main__":
    main()
