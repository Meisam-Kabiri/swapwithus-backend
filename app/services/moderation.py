"""
Moderation: bans, the admin audit log, and who may manage admins.

Bans
  A banned user can't use any logged-in endpoint (the login check refuses them, see
  app/middleware/auth.py). Their listings disappear from browse, and their open swaps are
  cancelled. A temporary ban ends by itself after ban_duration_days.
  On Firebase: every ban signs the user out everywhere (refresh tokens revoked); a permanent
  ban also disables the Firebase account, so they can't sign in or read their chats directly.

Owners
  Owners are the accounts listed in SWAPWITHUS_OWNER_UIDS (comma-separated Firebase UIDs, set
  in the server's configuration, not in the database). Only owners can grant or remove admin
  rights, and owners can never be banned or demoted. If the setting is empty, nobody can
  change admin rights through the API: a stolen admin login can't create more admins.

Audit log
  Every admin action is written to admin_actions, in the same transaction as the action.
"""
import asyncio
import json
import logging
import os
import time

from firebase_admin import auth as firebase_auth

logger = logging.getLogger(__name__)

# SQL condition: user "u" is banned right now (a temporary ban ends after its duration)
ACTIVE_BAN_SQL = (
    "u.is_banned AND (u.ban_duration_days IS NULL OR u.banned_at IS NULL "
    "OR u.banned_at + make_interval(days => u.ban_duration_days) > NOW())"
)

def not_from_banned_owner_sql(alias: str) -> str:
    """SQL condition: the listing with this table alias doesn't belong to a currently banned user."""
    assert alias.isidentifier()
    return (
        f"NOT EXISTS (SELECT 1 FROM users u WHERE u.owner_firebase_uid = {alias}.owner_firebase_uid "
        f"AND {ACTIVE_BAN_SQL})"
    )

BANNED_SWAP_REASON = "One of the people in this swap can no longer use SwapWithUs"

# Ban checks run on every logged-in request, so results are cached briefly. Banning or
# unbanning clears the cache in this server process; other processes catch up within this time.
BAN_CACHE_SECONDS = 30
_ban_cache: dict[str, tuple[bool, float]] = {}


def owner_uids() -> set[str]:
    return {uid.strip() for uid in os.getenv("SWAPWITHUS_OWNER_UIDS", "").split(",") if uid.strip()}


def is_owner(uid: str) -> bool:
    return uid in owner_uids()


def forget_ban_status(uid: str) -> None:
    _ban_cache.pop(uid, None)


async def is_banned(conn, uid: str) -> bool:
    """True if the user is banned right now. Clears a temporary ban that has run out."""
    cached = _ban_cache.get(uid)
    if cached and cached[1] > time.monotonic():
        return cached[0]

    row = await conn.fetchrow(
        f"SELECT u.is_banned, ({ACTIVE_BAN_SQL}) AS active FROM users u WHERE u.owner_firebase_uid = $1",
        uid,
    )
    banned = bool(row and row["active"])
    if row and row["is_banned"] and not row["active"]:
        # a temporary ban ran out: lift it
        await conn.execute(
            "UPDATE users SET is_banned = FALSE, ban_reason = NULL, banned_at = NULL, ban_duration_days = NULL"
            " WHERE owner_firebase_uid = $1",
            uid,
        )
    _ban_cache[uid] = (banned, time.monotonic() + BAN_CACHE_SECONDS)
    return banned


async def log_admin_action(
    conn, admin_uid: str, action: str, target_type: str, target_id: str,
    reason: str | None = None, details: dict | None = None,
) -> None:
    await conn.execute(
        """
        INSERT INTO admin_actions (admin_uid, action, target_type, target_id, reason, details)
        VALUES ($1, $2, $3, $4, $5, $6::jsonb)
        """,
        admin_uid, action, target_type, str(target_id), reason, json.dumps(details or {}),
    )


async def _firebase(call, *args, **kwargs) -> bool:
    """Run a Firebase Admin call off the event loop. A failure is logged, not raised: the ban in
    our database already blocks every request."""
    try:
        await asyncio.to_thread(call, *args, **kwargs)
        return True
    except Exception as e:
        logger.error(f"Firebase call {getattr(call, '__name__', call)} failed: {type(e).__name__}")
        return False


class ModerationError(Exception):
    """An action that isn't allowed (the API answers 403/400 with this message)."""

    def __init__(self, message: str, status_code: int = 403):
        super().__init__(message)
        self.status_code = status_code


async def ban_user(conn, target_uid: str, admin_uid: str, reason: str, duration_days: int | None) -> dict:
    """Ban a user. Raises ModerationError for admins, owners and yourself."""
    if target_uid == admin_uid:
        raise ModerationError("You can't ban yourself")
    if is_owner(target_uid):
        raise ModerationError("Owner accounts can't be banned")

    async with conn.transaction():
        user = await conn.fetchrow(
            "SELECT is_admin FROM users WHERE owner_firebase_uid = $1 FOR UPDATE", target_uid
        )
        if not user:
            raise ModerationError("User not found", 404)
        if user["is_admin"]:
            raise ModerationError("Admins can't be banned; remove their admin rights first")

        await conn.execute(
            """
            UPDATE users
            SET is_banned = TRUE, ban_reason = $1, banned_at = NOW(), ban_duration_days = $2
            WHERE owner_firebase_uid = $3
            """,
            reason, duration_days, target_uid,
        )
        # Their open swaps can't go ahead: cancel them so the other people aren't left waiting
        cancelled = await conn.fetch(
            """
            UPDATE swap_chains
            SET status = 'cancelled', cancelled_at = NOW(), cancel_reason = $2, updated_at = NOW()
            WHERE status IN ('pending', 'accepted') AND chain_id IN (
                SELECT chain_id FROM swap_legs WHERE from_user = $1 OR to_user = $1
            )
            RETURNING chain_id
            """,
            target_uid, BANNED_SWAP_REASON,
        )
        await log_admin_action(
            conn, admin_uid, "ban_user", "user", target_uid, reason,
            {"duration_days": duration_days, "cancelled_swaps": [str(r["chain_id"]) for r in cancelled]},
        )
    forget_ban_status(target_uid)

    # Sign them out everywhere; a permanent ban also disables the account
    signed_out = await _firebase(firebase_auth.revoke_refresh_tokens, target_uid)
    disabled = await _firebase(firebase_auth.update_user, target_uid, disabled=True) if duration_days is None else False
    return {"cancelled_swaps": len(cancelled), "signed_out": signed_out, "account_disabled": disabled}


async def unban_user(conn, target_uid: str, admin_uid: str, reason: str | None = None) -> None:
    async with conn.transaction():
        user = await conn.fetchrow(
            "SELECT is_banned FROM users WHERE owner_firebase_uid = $1 FOR UPDATE", target_uid
        )
        if not user:
            raise ModerationError("User not found", 404)
        if not user["is_banned"]:
            raise ModerationError("User is not banned", 400)
        await conn.execute(
            """
            UPDATE users SET is_banned = FALSE, ban_reason = NULL, banned_at = NULL, ban_duration_days = NULL
            WHERE owner_firebase_uid = $1
            """,
            target_uid,
        )
        await log_admin_action(conn, admin_uid, "unban_user", "user", target_uid, reason)
    forget_ban_status(target_uid)
    await _firebase(firebase_auth.update_user, target_uid, disabled=False)
