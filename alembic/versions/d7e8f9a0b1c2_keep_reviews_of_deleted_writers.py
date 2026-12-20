"""Keep the reviews a deleted user wrote

Revision ID: d7e8f9a0b1c2
Revises: d6e7f8a9b0c1
Create Date: 2026-12-20

When a user deletes their account, the reviews they wrote about other people stay on those
people's profiles, shown as "Deleted user". reviews.reviewer_uid becomes nullable and is emptied
(ON DELETE SET NULL) instead of the review being deleted. Reviews about the deleted user
(reviewee_uid) are still deleted with them (ON DELETE CASCADE, unchanged).

Downgrade deletes the reviews whose writer is gone, as NOT NULL can't hold them.
"""
from typing import Sequence, Union

from alembic import op

revision: str = 'd7e8f9a0b1c2'
down_revision: Union[str, Sequence[str], None] = 'd6e7f8a9b0c1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TABLE reviews ALTER COLUMN reviewer_uid DROP NOT NULL")
    op.execute("ALTER TABLE reviews DROP CONSTRAINT IF EXISTS reviews_reviewer_uid_fkey")
    op.execute(
        "ALTER TABLE reviews ADD CONSTRAINT reviews_reviewer_uid_fkey FOREIGN KEY (reviewer_uid) "
        "REFERENCES users(owner_firebase_uid) ON DELETE SET NULL"
    )


def downgrade() -> None:
    op.execute("DELETE FROM reviews WHERE reviewer_uid IS NULL")
    op.execute("ALTER TABLE reviews DROP CONSTRAINT IF EXISTS reviews_reviewer_uid_fkey")
    op.execute(
        "ALTER TABLE reviews ADD CONSTRAINT reviews_reviewer_uid_fkey FOREIGN KEY (reviewer_uid) "
        "REFERENCES users(owner_firebase_uid) ON DELETE CASCADE"
    )
    op.execute("ALTER TABLE reviews ALTER COLUMN reviewer_uid SET NOT NULL")
