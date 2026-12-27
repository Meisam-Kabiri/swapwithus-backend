"""
Profile photo (decided 2026-12-27): one place, users.profile_image, in its own private bucket.
- Sign-up copies the Google/Facebook photo address from the token once; a password account starts with none
- POST /api/users/me/photo uploads one (real JPEG/PNG under 5 MB) under a random name, replacing
  and deleting an uploaded one
- DELETE /api/users/me/photo removes it, whatever kind it is
- PATCH /api/users/me can only keep it, clear it, or set the person's own token photo
- An uploaded photo is shown only through a 1-hour signed link, to logged-in members only
- Account deletion deletes an uploaded photo too
The bucket is faked: these tests check what is stored, signed and deleted, not Google Storage itself.
"""
import io
from test.factories import add_user
from unittest.mock import patch
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from app.constants import PHOTO_ONLY_BY_UPLOAD
from app.main import app
from app.middleware.auth import (FirebaseUser, extract_firebase_user_uid, get_firebase_user,
                                 get_optional_firebase_uid)

BUCKET = "swapwithus-profile-photos"
GOOGLE = "https://lh3.googleusercontent.com/a/photo"
JPEG = b"\xff\xd8\xff" + b"x" * 100
PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 100


def ours():
    """What users.profile_image holds for an uploaded photo: a random file name."""
    return f"{uuid4().hex}.jpg"


def signed(name):
    # as long as a real one (~1000 characters, mostly the signature)
    return f"https://storage.googleapis.com/{BUCKET}/{name}?X-Goog-Expires=3600&X-Goog-Signature={'a' * 512}"


class FakeBucket:
    name = BUCKET

    def __init__(self):
        self.uploaded, self.deleted = [], []

    def blob(self, name):
        bucket = self

        class Blob:
            def upload_from_string(self, content, content_type=None, timeout=None):
                bucket.uploaded.append((name, content_type))

            def delete(self):
                bucket.deleted.append(name)

            def generate_signed_url(self, **kwargs):
                return signed(name)

        return Blob()


@pytest.fixture(autouse=True)
def rate_limiter_off():
    app.state.limiter.enabled = False
    yield
    app.state.limiter.enabled = True
    app.dependency_overrides.pop(extract_firebase_user_uid, None)
    app.dependency_overrides.pop(get_firebase_user, None)
    app.dependency_overrides.pop(get_optional_firebase_uid, None)


@pytest.fixture(autouse=True)
def bucket():
    fake = FakeBucket()
    with patch("app.services.profile_photo_service._bucket", return_value=fake):
        yield fake


def client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def login(uid, picture=None):
    app.dependency_overrides[extract_firebase_user_uid] = lambda: uid
    app.dependency_overrides[get_optional_firebase_uid] = lambda: uid
    app.dependency_overrides[get_firebase_user] = lambda: FirebaseUser(
        uid, f"{uid}@example.com", True, "Ada Lovelace", picture
    )


async def stored_photo(pool, uid):
    return await pool.fetchval("SELECT profile_image FROM users WHERE owner_firebase_uid = $1", uid)


async def set_photo(pool, uid, value):
    await pool.execute("UPDATE users SET profile_image = $1 WHERE owner_firebase_uid = $2", value, uid)


async def upload(content=JPEG, content_type="image/jpeg"):
    async with client() as c:
        return await c.post("/api/users/me/photo", files={"photo": ("me.jpg", io.BytesIO(content), content_type)})


# --- sign-up ---

async def sign_up(uid, picture, body_photo=None):
    login(uid, picture)
    async with client() as c:
        return await c.post("/api/users", json={"name": "Ada Lovelace", "profileImage": body_photo})


async def test_google_sign_up_starts_with_the_google_photo(create_db_pool):
    uid = f"user_{uuid4()}"
    response = await sign_up(uid, GOOGLE, body_photo="https://evil.test/x.jpg")
    assert response.status_code == 201, response.text
    assert await stored_photo(create_db_pool, uid) == GOOGLE


async def test_password_sign_up_starts_without_a_photo(create_db_pool):
    uid = f"user_{uuid4()}"
    response = await sign_up(uid, None, body_photo="https://evil.test/x.jpg")
    assert response.status_code == 201, response.text
    assert await stored_photo(create_db_pool, uid) is None


# --- upload ---

async def test_upload_stores_a_random_name_and_returns_a_signed_link(create_db_pool, bucket):
    uid = await add_user(create_db_pool)
    login(uid)
    response = await upload()
    assert response.status_code == 200, response.text
    name = await stored_photo(create_db_pool, uid)
    assert bucket.uploaded == [(name, "image/jpeg")]
    assert uid not in name and not name.startswith("http")  # no user id in the file name
    assert response.json()["profileImage"] == signed(name)
    assert bucket.deleted == []


async def test_upload_png_works(create_db_pool, bucket):
    uid = await add_user(create_db_pool)
    login(uid)
    response = await upload(PNG, "image/png")
    assert response.status_code == 200, response.text
    assert bucket.uploaded[0][0].endswith(".png")


async def test_upload_replaces_and_deletes_an_uploaded_photo(create_db_pool, bucket):
    uid = await add_user(create_db_pool)
    old = ours()
    await set_photo(create_db_pool, uid, old)
    login(uid)
    response = await upload()
    assert response.status_code == 200, response.text
    assert bucket.deleted == [old]


async def test_upload_over_a_google_photo_deletes_nothing(create_db_pool, bucket):
    uid = await add_user(create_db_pool)
    await set_photo(create_db_pool, uid, GOOGLE)
    login(uid, GOOGLE)
    response = await upload()
    assert response.status_code == 200, response.text
    assert bucket.deleted == []


@pytest.mark.parametrize("content,content_type", [
    (b"GIF89a" + b"x" * 50, "image/gif"),        # not JPEG/PNG
    (b"<html>not a photo</html>", "image/jpeg"),  # says JPEG, isn't
    (b"\xff\xd8\xff" + b"x" * (5 * 1024 * 1024), "image/jpeg"),  # over 5 MB
])
async def test_upload_refuses_bad_files_and_stores_nothing(create_db_pool, bucket, content, content_type):
    uid = await add_user(create_db_pool)
    login(uid)
    response = await upload(content, content_type)
    assert response.status_code == 400
    assert bucket.uploaded == []
    assert await stored_photo(create_db_pool, uid) is None


async def test_upload_needs_a_login(create_db_pool):
    async with client() as c:
        response = await c.post("/api/users/me/photo", files={"photo": ("me.jpg", io.BytesIO(JPEG), "image/jpeg")})
    assert response.status_code == 401


# --- remove ---

@pytest.mark.parametrize("kind", ["uploaded", "google"])
async def test_remove_clears_any_photo(create_db_pool, bucket, kind):
    uid = await add_user(create_db_pool)
    old = ours() if kind == "uploaded" else GOOGLE
    await set_photo(create_db_pool, uid, old)
    login(uid, GOOGLE)
    async with client() as c:
        response = await c.delete("/api/users/me/photo")
    assert response.status_code == 200, response.text
    assert await stored_photo(create_db_pool, uid) is None
    assert bucket.deleted == ([old] if kind == "uploaded" else [])  # Google's photo isn't ours


async def test_after_remove_my_profile_has_no_photo(create_db_pool):
    # No falling back to the Google photo
    uid = await add_user(create_db_pool)
    await set_photo(create_db_pool, uid, GOOGLE)
    login(uid, GOOGLE)
    async with client() as c:
        await c.delete("/api/users/me/photo")
        me = (await c.get("/api/users/me")).json()
    assert me["profile_image"] is None


# --- who sees it ---

async def test_my_profile_shows_my_uploaded_photo_as_a_signed_link(create_db_pool):
    uid = await add_user(create_db_pool)
    name = ours()
    await set_photo(create_db_pool, uid, name)
    login(uid)
    async with client() as c:
        me = (await c.get("/api/users/me")).json()
    assert me["profile_image"] == signed(name)


async def test_a_google_photo_is_shown_as_its_address(create_db_pool):
    uid = await add_user(create_db_pool)
    await set_photo(create_db_pool, uid, GOOGLE)
    login(uid, GOOGLE)
    async with client() as c:
        me = (await c.get("/api/users/me")).json()
    assert me["profile_image"] == GOOGLE


async def test_a_logged_in_stranger_sees_the_photo_but_not_the_surname(create_db_pool):
    owner = await add_user(create_db_pool)
    await create_db_pool.execute("UPDATE users SET name = 'Ada Lovelace' WHERE owner_firebase_uid = $1", owner)
    name = ours()
    await set_photo(create_db_pool, owner, name)
    stranger = await add_user(create_db_pool)
    login(stranger)
    # no accepted chats between them (Firestore faked, as in test_listing_privacy.py)
    with patch("app.services.listing_privacy._accepted_conversations", return_value=[]):
        async with client() as c:
            profile = await c.get(f"/api/users/{owner}")
    assert profile.status_code == 200, profile.text
    assert profile.json()["profileImage"] == signed(name)
    assert profile.json()["name"] == "Ada"


async def test_a_logged_out_visitor_gets_no_photo_link(create_db_pool):
    owner = await add_user(create_db_pool)
    await set_photo(create_db_pool, owner, ours())
    async with client() as c:
        profile = await c.get(f"/api/users/{owner}")
    assert profile.status_code == 200, profile.text
    assert profile.json()["profileImage"] is None


async def test_i_see_my_own_photo_on_my_public_profile(create_db_pool):
    uid = await add_user(create_db_pool)
    name = ours()
    await set_photo(create_db_pool, uid, name)
    login(uid)
    async with client() as c:
        profile = await c.get(f"/api/users/{uid}")
    assert profile.json()["profileImage"] == signed(name)


# --- PATCH /me (the Edit Profile form) ---

FORM = {"name": "Ada Lovelace", "phoneCountryCode": None, "phoneNumber": None, "linkedinUrl": None,
        "instagramId": None, "facebookId": None, "languages": None}


async def save(photo):
    async with client() as c:
        return await c.patch("/api/users/me", json={**FORM, "profileImage": photo})


@pytest.mark.parametrize("address", [
    "https://evil.test/tracker.jpg",
    f"https://storage.googleapis.com/{BUCKET}/someone-elses.jpg?X-Goog-Signature=abc",  # another person's photo
])
async def test_form_can_not_set_any_photo_address(create_db_pool, address):
    uid = await add_user(create_db_pool)
    login(uid, GOOGLE)
    response = await save(address)
    assert response.status_code == 422
    assert response.json()["detail"] == PHOTO_ONLY_BY_UPLOAD
    assert await stored_photo(create_db_pool, uid) is None


@pytest.mark.parametrize("sent", ["stored", "signed link"])
async def test_form_sending_back_the_shown_photo_keeps_it(create_db_pool, bucket, sent):
    uid = await add_user(create_db_pool)
    old = ours()
    await set_photo(create_db_pool, uid, old)
    login(uid)
    response = await save(old if sent == "stored" else signed(old))
    assert response.status_code == 200, response.text
    assert response.json()["message"] == "User updated successfully"
    assert await stored_photo(create_db_pool, uid) == old
    assert bucket.deleted == []


async def test_form_can_set_my_own_google_photo(create_db_pool):
    uid = await add_user(create_db_pool)
    login(uid, GOOGLE)
    response = await save(GOOGLE)
    assert response.status_code == 200, response.text
    assert await stored_photo(create_db_pool, uid) == GOOGLE


async def test_form_clearing_the_photo_deletes_an_uploaded_one(create_db_pool, bucket):
    uid = await add_user(create_db_pool)
    old = ours()
    await set_photo(create_db_pool, uid, old)
    login(uid)
    response = await save(None)
    assert response.status_code == 200, response.text
    assert await stored_photo(create_db_pool, uid) is None
    assert bucket.deleted == [old]


# --- account deletion ---

@pytest.mark.parametrize("kind", ["uploaded", "google"])
async def test_deleting_my_account_deletes_an_uploaded_photo_only(create_db_pool, bucket, kind):
    uid = await add_user(create_db_pool)
    old = ours() if kind == "uploaded" else GOOGLE
    await set_photo(create_db_pool, uid, old)
    login(uid, GOOGLE)
    with patch("app.api.users.close_chats_of_deleted_user"):
        async with client() as c:
            response = await c.delete("/api/users/me")
    assert response.status_code == 200, response.text
    assert bucket.deleted == ([old] if kind == "uploaded" else [])
