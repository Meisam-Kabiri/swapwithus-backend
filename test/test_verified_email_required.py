"""
Listing, messaging, swapping, reviews and wishlists need a confirmed email
(require_verified_email in app/middleware/auth.py, decided 2026-12-26). Browsing, the
profile and declining or cancelling a swap stay open. The check reads email_verified from
the Firebase token, so these tests send a token through the real login code and only fake
Firebase's signature check.
"""
from test.factories import add_user
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from app.constants import EMAIL_NOT_VERIFIED
from app.main import app

pytestmark = pytest.mark.email_check


@pytest.fixture(autouse=True)
def rate_limiter_off():
    app.state.limiter.enabled = False
    yield
    app.state.limiter.enabled = True


def token(uid, email_verified):
    """What firebase_auth.verify_id_token returns for this user's login token."""
    return {"uid": uid, "email": f"{uid}@example.com", "email_verified": email_verified}


async def call(uid, email_verified, method, path, **kwargs):
    with patch("app.middleware.auth.firebase_auth.verify_id_token",
               return_value=token(uid, email_verified)) as verify:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            response = await c.request(method, path, headers={"Authorization": "Bearer x"}, **kwargs)
    return response, verify


SOME_ID = str(uuid4())

BLOCKED = [
    ("POST", "/api/listings"),
    ("PATCH", f"/api/listings/books/{SOME_ID}"),
    ("POST", "/api/messaging/conversations"),
    ("POST", f"/api/messaging/conversations/{SOME_ID}/messages"),
    ("POST", "/api/swaps"),
    ("POST", "/api/swaps/suggestions/propose"),
    ("POST", f"/api/swaps/{SOME_ID}/accept"),
    ("PATCH", f"/api/swaps/{SOME_ID}/accept"),
    ("POST", "/api/reviews"),
    ("POST", "/api/wishlists"),
]


@pytest.mark.parametrize("method,path", BLOCKED)
async def test_unconfirmed_email_is_refused(create_db_pool, method, path):
    uid = await add_user(create_db_pool, is_email_verified=False)

    response, _ = await call(uid, False, method, path, json={})

    assert response.status_code == 403, response.text
    assert response.json()["detail"] == EMAIL_NOT_VERIFIED


@pytest.mark.parametrize("method,path", BLOCKED)
async def test_confirmed_email_gets_past_the_check(create_db_pool, method, path):
    # An empty body: the endpoint itself refuses it (422, 404...), but not for the email
    uid = await add_user(create_db_pool)

    response, _ = await call(uid, True, method, path, json={})

    assert response.status_code != 403, response.text


async def test_unconfirmed_email_can_still_open_their_profile(create_db_pool):
    uid = await add_user(create_db_pool, is_email_verified=False)

    response, _ = await call(uid, False, "GET", "/api/users/me")

    assert response.status_code == 200, response.text


async def test_unconfirmed_email_can_still_cancel_a_swap(create_db_pool):
    # Not refused for the email; this swap doesn't exist, so the swap code answers instead
    uid = await add_user(create_db_pool, is_email_verified=False)

    response, _ = await call(uid, False, "POST", f"/api/swaps/{SOME_ID}/cancel")

    assert response.status_code != 403, response.text


async def test_banned_user_is_still_refused_as_banned(create_db_pool):
    uid = await add_user(create_db_pool, is_banned=True)

    response, _ = await call(uid, True, "POST", f"/api/swaps/{SOME_ID}/accept")

    assert response.status_code == 403
    assert response.json()["detail"] != EMAIL_NOT_VERIFIED


async def test_the_token_is_checked_once_per_request(create_db_pool):
    uid = await add_user(create_db_pool)

    # accept runs both the login check and the email check; the swap doesn't exist (404)
    response, verify = await call(uid, True, "POST", f"/api/swaps/{SOME_ID}/accept")

    assert response.status_code == 404, response.text
    assert verify.call_count == 1


async def test_unconfirmed_email_can_still_load_photos_in_their_chats(create_db_pool):
    # media-links only signs links to files already in a chat (viewing, not sending)
    uid = await add_user(create_db_pool, is_email_verified=False)

    chats = MagicMock()  # Firestore is faked: the test is only about getting past the email check
    chats.collection.return_value.document.return_value.get.return_value.exists = False
    with patch("app.api.messaging.db", chats):
        response, _ = await call(uid, False, "POST", f"/api/messaging/conversations/{SOME_ID}/media-links",
                                 json={"refs": ["x"]})

    assert response.status_code == 404, response.text  # reached the chat lookup: not refused for the email

