"""Bank account name checks (the 1 euro payment)

Revision ID: a9b0c1d2e3f4
Revises: f8a9b0c1d2e3
Create Date: 2026-12-27

One row per payment a member starts to get the "Bank account name checked" badge. The badge
itself is users.is_banking_verified, which exists since the baseline.

status: open    not paid yet, or the bank is still sending the money
        passed  the payer's name matches the profile name
        review  paid, but an admin has to look (unclear, missing name, or account used before)
        failed  payment cancelled or expired, or an admin refused it
"""
from typing import Sequence, Union

from alembic import op

revision: str = 'a9b0c1d2e3f4'
down_revision: Union[str, Sequence[str], None] = 'f8a9b0c1d2e3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS bank_checks (
            payment_id    VARCHAR(64) PRIMARY KEY,  -- Mollie's id (tr_...)
            user_uid      VARCHAR(128) NOT NULL REFERENCES users(owner_firebase_uid) ON DELETE CASCADE,
            status        VARCHAR(10) NOT NULL DEFAULT 'open'
                          CHECK (status IN ('open', 'passed', 'review', 'failed')),
            payer_name    TEXT,
            account_hash  VARCHAR(64),  -- SHA-256 of the IBAN: only to notice an account used twice
            created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_bank_checks_user ON bank_checks(user_uid, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_bank_checks_account ON bank_checks(account_hash);
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS bank_checks")
