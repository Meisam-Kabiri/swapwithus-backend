"""Admin: export everything about a user (GDPR access/portability) and delete a user completely.

Only the login token, Firebase Auth, Firestore and file storage are faked; the admin check is real.
Non-admins being refused is covered for every admin route in test_admin.py.
"""

from test.factories import add_listing, add_user
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.middleware.auth import extract_firebase_user_uid, get_optional_firebase_uid
from app.services import moderation

CHATS = [{"id": "conv1", "participants": ["a", "b"], "messages": [{"id": "m1", "text": "Hi"}]}]


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    app.state.limiter.enabled = False
    monkeypatch.delenv("SWAPWITHUS_OWNER_UIDS", raising=False)
    with patch.object(moderation.firebase_auth, "delete_user") as delete_login, \
         patch("app.services.account_data._conversations_of", return_value=CHATS) as chats, \
         patch("app.api.admin.delete_all_images_from_storage", new=AsyncMock(return_value=True)) as storage, \
         patch("app.api.admin.close_chats_of_deleted_user",
               return_value={"chats_closed": 2, "chat_media_deleted": 3}) as close_chats:
        yield {"delete_login": delete_login, "chats": chats, "storage": storage, "close_chats": close_chats}
    app.dependency_overrides.clear()


async def call(method, path, uid, **kwargs):
    overrides = {extract_firebase_user_uid: lambda: uid, get_optional_firebase_uid: lambda: uid}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with patch.dict(app.dependency_overrides, overrides):
            return await client.request(method, path, **kwargs)


async def add_photo(pool, owner, listing_id, category):
    url = f"https://storage.test/{listing_id}.jpg"
    await pool.execute(
        """INSERT INTO images (owner_firebase_uid, listing_id, category, public_url, cdn_url, is_hero, sort_order)
           VALUES ($1, $2, $3, $4, $4, TRUE, 0)""",
        owner, listing_id, category, url,
    )
    return url


async def user_with_data(pool):
    """A user with a book (with a photo), a favourite, and a fan who favourited their book."""
    user = await add_user(pool, name="Ada Lovelace")
    fan = await add_user(pool)
    book = await add_listing(pool, user, "books", num_images=0, title="Their book")
    url = await add_photo(pool, user, book, "books")
    others_listing = await add_listing(pool, fan, "others", num_images=0)
    await pool.execute(
        "INSERT INTO favorites (owner_firebase_uid, listing_id, category) VALUES ($1, $2, 'others')",
        user, others_listing,
    )
    await pool.execute(
        "INSERT INTO favorites (owner_firebase_uid, listing_id, category) VALUES ($1, $2, 'books')",
        fan, book,
    )
    return {"user": user, "fan": fan, "book": book, "photo": url, "others_listing": others_listing}


async def audit_log(pool, target):
    return [dict(r) for r in await pool.fetch(
        "SELECT action, reason, details FROM admin_actions WHERE target_id = $1 ORDER BY id", target
    )]


# ---------- export ----------

async def test_export_contains_everything_about_the_user(create_db_pool):
    admin = await add_user(create_db_pool, is_admin=True)
    d = await user_with_data(create_db_pool)

    response = await call("GET", f"/api/admin/users/{d['user']}/export", admin)

    assert response.status_code == 200, response.text
    data = response.json()
    assert data["user_id"] == d["user"]
    assert data["account"]["name"] == "Ada Lovelace"
    assert [b["title"] for b in data["listings"]["books"]] == ["Their book"]
    assert data["listings"]["clothes"] == []
    assert [p["public_url"] for p in data["photos"]] == [d["photo"]]
    assert [f["listing_id"] for f in data["favorites"]] == [d["others_listing"]]
    assert data["conversations"] == CHATS
    for section in ("swaps", "reviews_written", "reviews_received", "reports_made",
                    "reports_about_them", "wishlists", "moderation_history"):
        assert section in data
    assert [e["action"] for e in await audit_log(create_db_pool, d["user"])] == ["export_user_data"]


async def test_export_does_not_reveal_who_reported_the_user(create_db_pool):
    admin = await add_user(create_db_pool, is_admin=True)
    reported = await add_user(create_db_pool)
    reporter = await add_user(create_db_pool)
    await create_db_pool.execute(
        """INSERT INTO reports (reporter_uid, reported_uid, report_type, description)
           VALUES ($1, $2, 'other', 'They never showed up at the meeting')""",
        reporter, reported,
    )

    data = (await call("GET", f"/api/admin/users/{reported}/export", admin)).json()

    assert len(data["reports_about_them"]) == 1
    assert reporter not in str(data["reports_about_them"])


async def test_export_of_an_unknown_user_is_404(create_db_pool):
    admin = await add_user(create_db_pool, is_admin=True)

    response = await call("GET", "/api/admin/users/nobody/export", admin)

    assert response.status_code == 404


async def test_export_fails_rather_than_leaving_out_the_chats(create_db_pool, setup):
    admin = await add_user(create_db_pool, is_admin=True)
    user = await add_user(create_db_pool)
    setup["chats"].side_effect = RuntimeError("Firestore is down")

    response = await call("GET", f"/api/admin/users/{user}/export", admin)

    assert response.status_code == 503


# ---------- delete ----------

async def test_delete_closes_the_account_removes_their_data_photos_and_login(create_db_pool, setup):
    admin = await add_user(create_db_pool, is_admin=True)
    d = await user_with_data(create_db_pool)

    response = await call(
        "POST", f"/api/admin/users/{d['user']}/delete", admin, json={"reason": "User is under 18 years old"}
    )

    assert response.status_code == 200, response.text
    assert response.json() | {"deleted_by": None} == {
        "success": True,
        "message": "User has been deleted",
        "deleted_by": None,
        "deleted_user_id": d["user"],
        "deleted_listings": 1,
        "deleted_photos": 1,
        "swaps_cancelled": 0,
        "photos_removed_from_storage": True,
        "login_deleted": True,
        "chats_closed": 2,
        "chat_media_deleted": 3,
    }
    pool = create_db_pool
    # the account is closed and its record kept hidden (2 years), the rest is gone
    assert await pool.fetchval(
        "SELECT deleted_at IS NOT NULL FROM users WHERE owner_firebase_uid = $1", d["user"]
    ) is True
    assert await pool.fetchval("SELECT 1 FROM books WHERE listing_id = $1", d["book"]) is None
    assert await pool.fetchval("SELECT 1 FROM images WHERE owner_firebase_uid = $1", d["user"]) is None
    # the fan's favourite of the deleted book is gone; the fan and their listing stay
    assert await pool.fetchval("SELECT COUNT(*) FROM favorites WHERE owner_firebase_uid = $1", d["fan"]) == 0
    assert await pool.fetchval("SELECT 1 FROM others WHERE listing_id = $1", d["others_listing"]) == 1
    setup["storage"].assert_awaited_once_with([d["photo"]])
    setup["delete_login"].assert_called_once_with(d["user"])
    setup["close_chats"].assert_called_once_with(d["user"])
    log = await audit_log(pool, d["user"])
    assert [(e["action"], e["reason"]) for e in log] == [("delete_user", "User is under 18 years old")]


async def test_admins_cannot_be_deleted_here(create_db_pool, setup):
    admin = await add_user(create_db_pool, is_admin=True)
    other_admin = await add_user(create_db_pool, is_admin=True)

    for target in (admin, other_admin):
        response = await call("POST", f"/api/admin/users/{target}/delete", admin, json={"reason": "Testing the rules"})
        assert response.status_code == 403
        assert await create_db_pool.fetchval("SELECT 1 FROM users WHERE owner_firebase_uid = $1", target) == 1
    setup["delete_login"].assert_not_called()


async def test_owners_cannot_be_deleted(create_db_pool, monkeypatch):
    admin = await add_user(create_db_pool, is_admin=True)
    owner = await add_user(create_db_pool)
    monkeypatch.setenv("SWAPWITHUS_OWNER_UIDS", owner)

    response = await call("POST", f"/api/admin/users/{owner}/delete", admin, json={"reason": "Testing the rules"})

    assert response.status_code == 403


async def test_delete_needs_a_reason_and_an_existing_user(create_db_pool):
    admin = await add_user(create_db_pool, is_admin=True)
    user = await add_user(create_db_pool)

    no_reason = await call("POST", f"/api/admin/users/{user}/delete", admin, json={})
    unknown = await call("POST", "/api/admin/users/nobody/delete", admin, json={"reason": "Deletion asked by email"})

    assert no_reason.status_code == 422
    assert unknown.status_code == 404
    assert await create_db_pool.fetchval("SELECT 1 FROM users WHERE owner_firebase_uid = $1", user) == 1


@pytest.mark.parametrize("kind", ["uploaded", "google"])
async def test_delete_removes_an_uploaded_profile_photo_from_its_bucket(create_db_pool, kind):
    # Uploaded photos live in the private profile-photos bucket and go with the account; a
    # Google/Facebook photo is only an address (the picture is theirs), so only the address goes
    from unittest.mock import MagicMock

    admin = await add_user(create_db_pool, is_admin=True)
    user = await add_user(create_db_pool)
    photo = "0123456789abcdef0123456789abcdef.jpg" if kind == "uploaded" else "https://lh3.googleusercontent.com/a/x"
    await create_db_pool.execute("UPDATE users SET profile_image = $1 WHERE owner_firebase_uid = $2", photo, user)
    bucket = MagicMock()

    with patch("app.services.profile_photo_service._bucket", return_value=bucket):
        response = await call("POST", f"/api/admin/users/{user}/delete", admin, json={"reason": "Deletion asked by email"})

    assert response.status_code == 200, response.text
    assert await create_db_pool.fetchval(
        "SELECT profile_image FROM users WHERE owner_firebase_uid = $1", user
    ) is None
    if kind == "uploaded":
        bucket.blob.assert_called_once_with(photo)
        bucket.blob.return_value.delete.assert_called_once()
    else:
        bucket.blob.assert_not_called()
