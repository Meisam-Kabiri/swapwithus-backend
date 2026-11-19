"""reviews and reports on swap_chains, plus thank-you notes

Revision ID: c9d0e1f2a3b4
Revises: a7b8c9d0e1f2
Create Date: 2026-11-19 00:00:03.000000

Real swaps live in swap_chains, but reviews and reports still pointed at the old swaps table,
which nothing writes to any more, so nobody could review or report a real swap.

- reviews.swap_id and reports.reported_swap_id now reference swap_chains(chain_id). Rows that
  point at the old table are removed (production had none when this was written)
- reviews.kind: 'review' (stars, after a swap) or 'thanks' (a thank-you note to someone who
  gave you something for free: text only, no stars)
- one review per reviewer, reviewee and swap (a 3-way swap has two other people)
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'c9d0e1f2a3b4'
down_revision: Union[str, Sequence[str], None] = 'a7b8c9d0e1f2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("""
        -- reviews: point at swap_chains instead of the old swaps table
        ALTER TABLE reviews DROP CONSTRAINT IF EXISTS reviews_swap_id_fkey;
        DELETE FROM reviews WHERE swap_id NOT IN (SELECT chain_id FROM swap_chains);
        ALTER TABLE reviews ADD CONSTRAINT reviews_swap_id_fkey
            FOREIGN KEY (swap_id) REFERENCES swap_chains(chain_id) ON DELETE CASCADE;

        -- thank-you notes: text only, no stars
        ALTER TABLE reviews ADD COLUMN IF NOT EXISTS kind VARCHAR(10) NOT NULL DEFAULT 'review';
        ALTER TABLE reviews DROP CONSTRAINT IF EXISTS reviews_kind_check;
        ALTER TABLE reviews ADD CONSTRAINT reviews_kind_check CHECK (kind IN ('review', 'thanks'));
        ALTER TABLE reviews ALTER COLUMN rating DROP NOT NULL;
        ALTER TABLE reviews DROP CONSTRAINT IF EXISTS reviews_rating_matches_kind;
        ALTER TABLE reviews ADD CONSTRAINT reviews_rating_matches_kind CHECK (
            (kind = 'review' AND rating IS NOT NULL)
            OR (kind = 'thanks' AND rating IS NULL AND communication_rating IS NULL
                AND item_condition_rating IS NULL AND timeliness_rating IS NULL AND comment IS NOT NULL)
        );

        -- one per reviewer, reviewee and swap
        ALTER TABLE reviews DROP CONSTRAINT IF EXISTS reviews_reviewer_uid_swap_id_key;
        ALTER TABLE reviews DROP CONSTRAINT IF EXISTS reviews_reviewer_reviewee_swap_key;
        ALTER TABLE reviews ADD CONSTRAINT reviews_reviewer_reviewee_swap_key
            UNIQUE (reviewer_uid, reviewee_uid, swap_id);

        -- reports about a swap: point at swap_chains too
        ALTER TABLE reports DROP CONSTRAINT IF EXISTS fk_reported_swap;
        DELETE FROM reports
            WHERE reported_swap_id IS NOT NULL
              AND reported_swap_id NOT IN (SELECT chain_id FROM swap_chains);
        ALTER TABLE reports ADD CONSTRAINT fk_reported_swap
            FOREIGN KEY (reported_swap_id) REFERENCES swap_chains(chain_id) ON DELETE CASCADE;
    """)


def downgrade() -> None:
    op.execute("""
        ALTER TABLE reports DROP CONSTRAINT IF EXISTS fk_reported_swap;
        DELETE FROM reports
            WHERE reported_swap_id IS NOT NULL
              AND reported_swap_id NOT IN (SELECT swap_id FROM swaps);
        ALTER TABLE reports ADD CONSTRAINT fk_reported_swap
            FOREIGN KEY (reported_swap_id) REFERENCES swaps(swap_id) ON DELETE CASCADE;

        ALTER TABLE reviews DROP CONSTRAINT IF EXISTS reviews_reviewer_reviewee_swap_key;
        ALTER TABLE reviews DROP CONSTRAINT IF EXISTS reviews_rating_matches_kind;
        ALTER TABLE reviews DROP CONSTRAINT IF EXISTS reviews_kind_check;
        DELETE FROM reviews WHERE kind = 'thanks';
        ALTER TABLE reviews DROP COLUMN IF EXISTS kind;
        ALTER TABLE reviews ALTER COLUMN rating SET NOT NULL;

        ALTER TABLE reviews DROP CONSTRAINT IF EXISTS reviews_swap_id_fkey;
        DELETE FROM reviews WHERE swap_id NOT IN (SELECT swap_id FROM swaps);
        ALTER TABLE reviews ADD CONSTRAINT reviews_swap_id_fkey
            FOREIGN KEY (swap_id) REFERENCES swaps(swap_id) ON DELETE CASCADE;
        ALTER TABLE reviews ADD CONSTRAINT reviews_reviewer_uid_swap_id_key UNIQUE (reviewer_uid, swap_id);
    """)
