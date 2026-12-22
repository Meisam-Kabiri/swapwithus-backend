"""The logged-in user's identity comes from the login token, never from the request."""

import io
import json
from test.factories import add_user
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.middleware.auth import FirebaseUser, extract_firebase_user_uid, get_firebase_user


@pytest.fixture(autouse=True)
def rate_limiter_off():
    app.state.limiter.enabled = False
    yield
    app.dependency_overrides.clear()


def client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def unique_email():
    return f"{uuid4().hex}@example.com"


async def test_signup_uses_token_uid_and_ignores_a_claimed_one(create_db_pool):
    uid, claimed_uid = f"user_{uuid4()}", f"user_{uuid4()}"
    app.dependency_overrides[get_firebase_user] = lambda: FirebaseUser(uid, unique_email(), True)

    async with client() as c:
        response = await c.post(
            "/api/users", json={"ownerFirebaseUid": claimed_uid, "name": "Ada Lovelace"}
        )

    assert response.status_code == 201, response.text
    assert response.json()["uid"] == uid
    saved = "SELECT 1 FROM users WHERE owner_firebase_uid = $1"
    assert await create_db_pool.fetchval(saved, uid) == 1
    assert await create_db_pool.fetchval(saved, claimed_uid) is None


async def test_signup_works_when_only_the_token_identifies_the_user(create_db_pool):
    uid, email = f"user_{uuid4()}", unique_email()
    app.dependency_overrides[get_firebase_user] = lambda: FirebaseUser(uid, email, True)

    async with client() as c:
        response = await c.post("/api/users", json={"name": "Ada Lovelace"})

    assert response.status_code == 201, response.text
    row = await create_db_pool.fetchrow(
        "SELECT email, name FROM users WHERE owner_firebase_uid = $1", uid
    )
    assert tuple(row) == (email, "Ada Lovelace")


async def post_first_listing(extra_body):
    body = {
        "category": "homes",
        "accommodationType": "entire_place",
        "propertyType": "apartment",
        "maxGuests": 2,
        "country": "FI",
        "city": "Helsinki",
        "title": "A listing title",
        "imagesMetadata": [{"tag": "a", "caption": "b", "isHero": True, "sortOrder": 0}],
        **extra_body,
    }
    url = f"https://storage.googleapis.com/swapwithus-listing-images/homes/{uuid4()}.jpg"
    with patch("app.api.listings.upload_photo_to_storage", new=AsyncMock(return_value=url)):
        async with client() as c:
            return await c.post(
                "/api/listings",
                data={"listing": json.dumps(body)},
                files=[("images", ("a.jpg", io.BytesIO(b"\xff\xd8\xffx"), "image/jpeg"))],
            )


async def test_first_listing_takes_name_and_picture_from_the_token(create_db_pool):
    uid = f"user_{uuid4()}"
    app.dependency_overrides[get_firebase_user] = lambda: FirebaseUser(
        uid, unique_email(), True, "Token Name", "https://cdn.test/token.jpg"
    )

    response = await post_first_listing(
        {"name": "Fake Name", "profileImage": "https://evil.test/fake.jpg"}
    )

    assert response.status_code == 200, response.text
    row = await create_db_pool.fetchrow(
        "SELECT name, profile_image FROM users WHERE owner_firebase_uid = $1", uid
    )
    assert tuple(row) == ("Token Name", "https://cdn.test/token.jpg")


async def test_listing_needs_no_identity_in_the_body(create_db_pool):
    uid = f"user_{uuid4()}"
    app.dependency_overrides[get_firebase_user] = lambda: FirebaseUser(uid, unique_email(), True)

    response = await post_first_listing({})

    assert response.status_code == 200, response.text
    assert (
        await create_db_pool.fetchval("SELECT count(*) FROM homes WHERE owner_firebase_uid = $1", uid)
        == 1
    )


async def test_delete_me_only_deletes_the_logged_in_user(create_db_pool):
    me = await add_user(create_db_pool)
    other = await add_user(create_db_pool)
    app.dependency_overrides[extract_firebase_user_uid] = lambda: me

    with patch("app.api.users.delete_all_images_from_storage", new=AsyncMock()), \
         patch("app.api.users.close_chats_of_deleted_user", return_value={"chats_closed": 0, "chat_media_deleted": 0}):
        async with client() as c:
            response = await c.delete("/api/users/me")

    assert response.status_code == 200, response.text
    closed = "SELECT deleted_at IS NOT NULL FROM users WHERE owner_firebase_uid = $1"
    assert await create_db_pool.fetchval(closed, me) is True  # closed, the record kept hidden
    assert await create_db_pool.fetchval(closed, other) is False


@pytest.mark.parametrize("method", ["delete", "patch"])
async def test_no_route_changes_an_account_by_uid_in_the_url(create_db_pool, method):
    victim = await add_user(create_db_pool)

    async with client() as c:
        response = await getattr(c, method)(f"/api/users/{victim}")

    assert response.status_code == 405
    assert (
        await create_db_pool.fetchval("SELECT 1 FROM users WHERE owner_firebase_uid = $1", victim)
        == 1
    )
