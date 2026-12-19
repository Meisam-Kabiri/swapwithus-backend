"""Languages a user speaks, on their profile

Revision ID: d6e7f8a9b0c1
Revises: c5d6e7f8a9b0
Create Date: 2026-12-19

users.languages: ISO 639-1 codes such as {en,fi,fa}. Empty by default, so existing users and
the code that is live right now keep working. Which codes are allowed is checked by the API
(app/constants.py LANGUAGE_CODES).
"""
from typing import Sequence, Union

from alembic import op

revision: str = 'd6e7f8a9b0c1'
down_revision: Union[str, Sequence[str], None] = 'c5d6e7f8a9b0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS languages TEXT[] NOT NULL DEFAULT '{}'")


def downgrade() -> None:
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS languages")
