import logging
import os
from dataclasses import dataclass

import firebase_admin  # type: ignore
from fastapi import HTTPException, Request
from firebase_admin import auth as firebase_auth
from firebase_admin import credentials

from app.constants import EMAIL_NOT_VERIFIED
from app.logging_config import set_log_user
from app.services.moderation import account_block

logger = logging.getLogger(__name__)

# Token refusals that are part of normal life (expired, signed out, a bad or old token):
# logged as info. Anything else (e.g. Firebase's signing keys can't be downloaded) means nobody
# can log in, so it is a warning.
_NORMAL_TOKEN_ERRORS = (firebase_auth.InvalidIdTokenError, firebase_auth.UserDisabledError)

# A banned user may still delete their account (their right to erasure)
_ALLOWED_WHILE_BANNED = {("DELETE", "/api/users/me")}

# Initialize Firebase Admin (only once)
if not firebase_admin._apps:
    # Try mounted secret (Cloud Run), then local file
    if os.path.exists("/secrets/firebase-credentials.json"):
        # Cloud Run: Secret Manager mounted as file
        cred = credentials.Certificate("/secrets/firebase-credentials.json")
    else:
        # Local development
        cred = credentials.Certificate("./swapwithus-project-firebase-adminsdk.json")
    firebase_admin.initialize_app(cred)


@dataclass(frozen=True)
class FirebaseUser:
    uid: str
    email: str | None  # Some logins, such as a phone-only Facebook account, have no email
    email_verified: bool
    name: str | None = None  # Not every login has a name or picture
    picture: str | None = None


def _decode_firebase_token(request: Request) -> dict:
    """
    Verify the Firebase token and return its contents
    Raises HTTPException if token is invalid or missing
    """
    # Several checks can run on one request (login, verified email): decode the token once
    cached = getattr(request.state, "firebase_token", None)
    if cached is not None:
        return cached

    auth_header = request.headers.get("Authorization")

    if not auth_header or not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid authorization header")

    token = auth_header.split("Bearer ")[1]

    try:
        decoded_token = firebase_auth.verify_id_token(token)
    except Exception as e:
        # Only the error type goes to the log, never the token (it is a secret); the user
        # gets no Firebase details
        if isinstance(e, _NORMAL_TOKEN_ERRORS):
            logger.info("Login token refused: %s", type(e).__name__)
        else:
            logger.warning("Login token check failed: %s", type(e).__name__)
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    set_log_user(decoded_token["uid"])
    request.state.firebase_token = decoded_token
    return decoded_token


async def _refuse_banned_user(request: Request, uid: str) -> None:
    """Every logged-in request goes through here: a banned user gets 403."""
    if (request.method, request.url.path) in _ALLOWED_WHILE_BANNED:
        return
    pool = getattr(request.app.state, "db_pool", None)
    if pool is None:
        # No database at all means nothing works anyway; never let a request through unchecked
        raise HTTPException(status_code=503, detail="Service unavailable")
    async with pool.acquire() as conn:
        block = await account_block(conn, uid)
    if block == "deleted":
        # A login token stays valid up to an hour after the account is deleted
        raise HTTPException(status_code=401, detail="This account has been deleted")
    if block == "banned":
        raise HTTPException(status_code=403, detail="Your account has been suspended")


async def extract_firebase_user_uid(request: Request) -> str:
    """Return the UID of the logged-in user (refuses banned users)."""
    uid = _decode_firebase_token(request)["uid"]
    await _refuse_banned_user(request, uid)
    return uid


async def get_firebase_user(request: Request) -> FirebaseUser:
    """Return the logged-in user's identity as verified by Firebase, for when more than the UID is needed."""
    decoded_token = _decode_firebase_token(request)
    await _refuse_banned_user(request, decoded_token["uid"])
    return FirebaseUser(
        uid=decoded_token["uid"],
        email=decoded_token.get("email"),
        email_verified=decoded_token.get("email_verified", False),
        name=decoded_token.get("name"),
        picture=decoded_token.get("picture"),
    )


async def get_optional_firebase_uid(request: Request) -> str | None:
    """
    For public endpoints that return more to signed-in users. A missing or invalid
    token, or a banned user, means an anonymous viewer, so the caller serves only public data.
    """
    try:
        return await extract_firebase_user_uid(request)
    except HTTPException:
        return None


async def require_verified_email(request: Request) -> None:
    """
    Refuse (403) a user whose email isn't confirmed yet, from the token's email_verified.

    Put on listing, messaging, swap, review and wishlist endpoints next to the login check,
    as dependencies=[Depends(require_verified_email)]. Same rule for every login method:
    Google confirms the email itself; password and Facebook accounts confirm it through
    the link Firebase emails. Browsing, the profile, reading chats, favorites, reports and
    declining or cancelling a swap stay open.
    """
    if not _decode_firebase_token(request).get("email_verified", False):
        raise HTTPException(status_code=403, detail=EMAIL_NOT_VERIFIED)

