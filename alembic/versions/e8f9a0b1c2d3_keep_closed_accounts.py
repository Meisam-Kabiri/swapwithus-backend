"""Keep a deleted account's record for 2 years

Revision ID: e8f9a0b1c2d3
Revises: d7e8f9a0b1c2
Create Date: 2026-12-20

"Delete my account" (and the admin delete) no longer delete the users row. The account is closed:
users.deleted_at is set, the login, listings, photos, favourites, wishlists and chats go, and the
record (name, email, phone, reviews, reports, bans, swap history) is kept hidden, so a returning
fraudster has a history. Deleting the row for good (within 2 years, as the privacy policy says)
is done by hand.

The email only has to be unique among open accounts, so the same person can sign up again.

Downgrade deletes the closed accounts for good: without deleted_at they would look open again.
"""
from typing import Sequence, Union

from alembic import op

revision: str = 'e8f9a0b1c2d3'
down_revision: Union[str, Sequence[str], None] = 'd7e8f9a0b1c2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ")
    op.execute("ALTER TABLE users DROP CONSTRAINT IF EXISTS users_email_key")
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS users_email_open_key ON users (email) WHERE deleted_at IS NULL"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_users_deleted_at ON users (deleted_at) WHERE deleted_at IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("DELETE FROM users WHERE deleted_at IS NOT NULL")
    op.execute("DROP INDEX IF EXISTS idx_users_deleted_at")
    op.execute("DROP INDEX IF EXISTS users_email_open_key")
    op.execute("ALTER TABLE users ADD CONSTRAINT users_email_key UNIQUE (email)")
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS deleted_at")
