"""
Admin authentication middleware
Verifies that the authenticated user has admin privileges
"""

from fastapi import Depends, HTTPException, Request

from app.database.connection import get_pool_from_request
from app.middleware.auth import extract_firebase_user_uid


async def verify_admin(request: Request, uid: str = Depends(extract_firebase_user_uid)) -> str:
    """
    Verify that the authenticated user is an admin.

    The UID comes from the login dependency, which already refuses invalid tokens (401) and
    banned users (403). The admin flag is read from the database on every request, so removing
    someone's admin rights takes effect immediately.

    Returns:
        str: The admin user's Firebase UID
    """
    async with get_pool_from_request(request).acquire() as conn:
        # A deleted account is never an admin, even if its login still works
        is_admin = await conn.fetchval(
            "SELECT is_admin FROM users WHERE owner_firebase_uid = $1 AND deleted_at IS NULL", uid
        )

    # One message for both cases, so the response doesn't reveal whether the account exists
    if is_admin is not True:
        raise HTTPException(status_code=403, detail="Admin privileges required")

    return uid
