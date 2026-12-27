"""
What a public profile (GET /api/users/{uid}) shows, decided 2026-12-27:
- LinkedIn link: logged-in members only (it shows the full name, like the photo rule)
- member since (year-month) and email verified: everyone
"""
from test.factories import add_user
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.middleware.auth import get_optional_firebase_uid

LINKEDIN = "https://www.linkedin.com/in/ada-lovelace"


@pytest.fixture(autouse=True)
def no_accepted_chats():
    # Firestore faked, as in test_profile_photo.py: no accepted chats between anyone
    with patch("app.services.listing_privacy._accepted_conversations", return_value=[]):
        yield


@pytest.fixture(autouse=True)
def rate_limiter_off():
    app.state.limiter.enabled = False
    yield
    app.state.limiter.enabled = True
    app.dependency_overrides.pop(get_optional_firebase_uid, None)


async def profile(uid, viewer=None):
    if viewer:
        app.dependency_overrides[get_optional_firebase_uid] = lambda: viewer
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        response = await c.get(f"/api/users/{uid}")
    assert response.status_code == 200, response.text
    return response.json()


async def member_with_linkedin(pool, **kwargs):
    uid = await add_user(pool, **kwargs)
    await pool.execute(
        "UPDATE users SET linkedin_url = $1, created_at = '2026-03-15' WHERE owner_firebase_uid = $2",
        LINKEDIN, uid,
    )
    return uid


async def test_a_logged_in_member_sees_the_linkedin_link(create_db_pool):
    owner = await member_with_linkedin(create_db_pool)
    stranger = await add_user(create_db_pool)

    assert (await profile(owner, viewer=stranger))["linkedinUrl"] == LINKEDIN


async def test_a_logged_out_visitor_gets_no_linkedin_link(create_db_pool):
    owner = await member_with_linkedin(create_db_pool)

    assert (await profile(owner))["linkedinUrl"] is None


async def test_everyone_sees_member_since_and_email_verified(create_db_pool):
    verified = await member_with_linkedin(create_db_pool, is_email_verified=True)
    unverified = await member_with_linkedin(create_db_pool, is_email_verified=False)

    shown = await profile(verified)
    assert shown["memberSince"] == "2026-03"
    assert shown["emailVerified"] is True
    assert (await profile(unverified))["emailVerified"] is False


async def test_no_linkedin_is_none_for_members_too(create_db_pool):
    owner = await add_user(create_db_pool)
    viewer = await add_user(create_db_pool)

    assert (await profile(owner, viewer=viewer))["linkedinUrl"] is None
