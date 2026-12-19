"""Drop the old two-person swaps table

Revision ID: c5d6e7f8a9b0
Revises: b4c5d6e7f8a9
Create Date: 2026-12-19

Swaps live in swap_chains + swap_legs (added in b8f2c1a4d9e7, which kept the old table "until the
chain API replaces it"). It has, and nothing reads or writes the old `swaps` table any more.
Its "cancelled_by" column had no delete rule, so it could even block deleting a user.
downgrade() recreates the empty table.
"""
from typing import Sequence, Union

from alembic import op

revision: str = 'c5d6e7f8a9b0'
down_revision: Union[str, Sequence[str], None] = 'b4c5d6e7f8a9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("DROP TABLE IF EXISTS swaps")


def downgrade() -> None:
    op.execute("""
    CREATE TABLE IF NOT EXISTS swaps (
      swap_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
      category VARCHAR(50) NOT NULL,
      created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  

      -- Participants (users involved in the swap)
      user_a_uid VARCHAR(128) NOT NULL,
      user_b_uid VARCHAR(128) NOT NULL,

      -- Listings being swapped
      listing_a_id UUID NOT NULL,
      listing_b_id UUID NOT NULL,

      -- Listing categories (for easier querying)
      listing_a_category VARCHAR(50),
      listing_b_category VARCHAR(50),

      -- Swap status: 'pending', 'accepted', 'completed', 'cancelled'
      status VARCHAR(50) NOT NULL DEFAULT 'pending',

      -- Reference to the conversation
      conversation_id VARCHAR(128),

      -- Completion tracking (both users must confirm receipt)
      user_a_confirmed BOOLEAN DEFAULT FALSE,
      user_b_confirmed BOOLEAN DEFAULT FALSE,
      completed_at TIMESTAMPTZ,

      -- Important timestamps
      initiated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      accepted_at TIMESTAMPTZ,
      cancelled_at TIMESTAMPTZ,

      -- Cancellation details
      cancelled_by VARCHAR(128) REFERENCES users(owner_firebase_uid),
      cancellation_reason TEXT,
      
      user_a_deleted BOOLEAN DEFAULT FALSE,
      user_b_deleted BOOLEAN DEFAULT FALSE,
      listing_a_deleted BOOLEAN DEFAULT FALSE,
      listing_b_deleted BOOLEAN DEFAULT FALSE,


      -- Check constraints
      CONSTRAINT different_users CHECK (user_a_uid != user_b_uid),
      CONSTRAINT different_listings CHECK (listing_a_id != listing_b_id),
      CONSTRAINT valid_status CHECK (status IN ('pending', 'accepted', 'completed', 'cancelled'))
    );

    -- Indexes for efficient querying
    CREATE INDEX IF NOT EXISTS idx_swaps_user_a ON swaps(user_a_uid);
    CREATE INDEX IF NOT EXISTS idx_swaps_user_b ON swaps(user_b_uid);
    CREATE INDEX IF NOT EXISTS idx_swaps_status ON swaps(status);
    CREATE INDEX IF NOT EXISTS idx_swaps_conversation ON swaps(conversation_id);
    CREATE INDEX IF NOT EXISTS idx_swaps_completed_at ON swaps(completed_at);

    -- Index for finding swaps between two users
    CREATE INDEX IF NOT EXISTS idx_swaps_users ON swaps(user_a_uid, user_b_uid);

    """)
