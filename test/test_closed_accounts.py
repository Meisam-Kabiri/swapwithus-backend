"""Deleting an account closes it: what others saw goes, the record is kept hidden for 2 years."""

from test.factories import add_listing, add_user
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.middleware.auth import FirebaseUser, extract_firebase_user_uid, get_firebase_user, get_optional_firebase_uid
from app.services import moderation
from app.services.account_data import CLOSED_ACCOUNT_CANCEL_REASON, close_account


@pytest.fixture(autouse=True)
def setup():
    app.state.limiter.enabled = False
    with patch("app.api.users.close_chats_of_deleted_user", return_value={"chats_closed": 0, "chat_media_deleted": 0}), \
         patch("app.api.users.delete_all_images_from_storage", new=AsyncMock(return_value=True)), \
         patch("app.services.listing_privacy._accepted_conversations", return_value=[]):
        yield
    app.dependency_overrides.clear()


async def call(method, path, uid=None, **kwargs):
    overrides = {extract_firebase_user_uid: lambda: uid, get_optional_firebase_uid: lambda: uid} if uid else {}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with patch.dict(app.dependency_overrides, overrides):
            return await getattr(client, method)(path, **kwargs)


async def call_with_token(method, path, uid, **kwargs):
    """Through the real login check (token verification faked)."""
    with patch("app.middleware.auth.firebase_auth.verify_id_token", return_value={"uid": uid}):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            return await getattr(client, method)(path, headers={"Authorization": "Bearer fake"}, **kwargs)


async def user_with_things(pool):
    """A user with a phone number, a profile photo, a book, a wishlist, a favourite, and a fan."""
    me = await add_user(pool, name="Ada Lovelace")
    await pool.execute(
        "UPDATE users SET phone_number = '401234567', profile_image = 'https://example.com/me.jpg',"
        " instagram_id = 'ada' WHERE owner_firebase_uid = $1", me,
    )
    fan = await add_user(pool)
    book = await add_listing(pool, me, "books", num_images=0)
    fans_lamp = await add_listing(pool, fan, "others", num_images=0)
    await pool.execute(
        "INSERT INTO favorites (owner_firebase_uid, listing_id, category) VALUES ($1, $2, 'books')", fan, book
    )
    await pool.execute(
        "INSERT INTO favorites (owner_firebase_uid, listing_id, category) VALUES ($1, $2, 'others')", me, fans_lamp
    )
    return me, fan, book, fans_lamp


async def test_deleting_keeps_the_record_and_removes_what_others_saw(create_db_pool):
    pool = create_db_pool
    me, fan, book, fans_lamp = await user_with_things(pool)

    response = await call("delete", "/api/users/me", me)

    assert response.status_code == 200, response.text
    row = await pool.fetchrow("SELECT * FROM users WHERE owner_firebase_uid = $1", me)
    # kept, hidden: who they were
    assert row["deleted_at"] is not None
    assert row["name"] == "Ada Lovelace" and row["email"] and row["phone_number"] == "401234567"
    # gone: what other people saw
    assert row["profile_image"] is None and row["instagram_id"] is None
    assert await pool.fetchval("SELECT 1 FROM books WHERE listing_id = $1", book) is None
    assert await pool.fetchval("SELECT COUNT(*) FROM favorites WHERE owner_firebase_uid = $1", me) == 0
    assert await pool.fetchval("SELECT COUNT(*) FROM favorites WHERE listing_id = $1", book) == 0
    # the fan and their lamp are untouched
    assert await pool.fetchval("SELECT 1 FROM others WHERE listing_id = $1", fans_lamp) == 1


async def test_open_swaps_are_cancelled_finished_ones_stay(create_db_pool):
    pool = create_db_pool
    me, other = await add_user(pool), await add_user(pool)
    open_chain, done_chain = uuid4(), uuid4()
    await pool.execute(
        "INSERT INTO swap_chains (chain_id, status) VALUES ($1, 'pending'), ($2, 'completed')", open_chain, done_chain
    )
    for chain in (open_chain, done_chain):
        await pool.execute(
            "INSERT INTO swap_legs (chain_id, from_user, to_user, listing_id, category) VALUES ($1, $2, $3, $4, 'books')",
            chain, me, other, str(uuid4()),
        )

    async with pool.acquire() as conn:
        result = await close_account(conn, me)

    statuses = {r["chain_id"]: r for r in await pool.fetch(
        "SELECT chain_id, status, cancel_reason FROM swap_chains WHERE chain_id = ANY($1::uuid[])", [open_chain, done_chain]
    )}
    assert result["swaps_cancelled"] == 1
    assert statuses[open_chain]["status"] == "cancelled"
    assert statuses[open_chain]["cancel_reason"] == CLOSED_ACCOUNT_CANCEL_REASON
    assert statuses[done_chain]["status"] == "completed"
    assert await pool.fetchval("SELECT COUNT(*) FROM swap_legs WHERE from_user = $1", me) == 2  # history kept


async def test_a_deleted_account_is_hidden_from_everyone(create_db_pool):
    pool = create_db_pool
    me, viewer = await add_user(pool), await add_user(pool)
    async with pool.acquire() as conn:
        await close_account(conn, me)

    profile = await call("get", f"/api/users/{me}", viewer)
    reviews = await call("get", f"/api/reviews/user/{me}")
    chat = await call("post", "/api/messaging/conversations", viewer,
                      json={"recipientUid": me, "initialMessage": "Hello, are you there?"})

    assert profile.status_code == 404
    assert reviews.status_code == 404
    assert chat.status_code == 404


async def test_the_login_token_of_a_deleted_account_is_refused(create_db_pool):
    me = await add_user(create_db_pool)
    assert (await call_with_token("get", "/api/users/me", me)).status_code == 200

    assert (await call_with_token("delete", "/api/users/me", me)).status_code == 200

    after = await call_with_token("get", "/api/users/me", me)
    again = await call_with_token("delete", "/api/users/me", me)  # e.g. a retry: harmless
    assert after.status_code == 401
    assert after.json()["detail"] == "This account has been deleted"
    assert again.status_code == 200


async def test_the_same_email_can_sign_up_again(create_db_pool):
    email = f"{uuid4().hex}@example.com"
    old = await add_user(create_db_pool, email=email)
    async with create_db_pool.acquire() as conn:
        await close_account(conn, old)

    new_uid = f"user_{uuid4()}"
    app.dependency_overrides[get_firebase_user] = lambda: FirebaseUser(new_uid, email, True)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/users", json={"name": "Ada Again"})

    assert response.status_code == 201, response.text
    rows = await create_db_pool.fetch(
        "SELECT owner_firebase_uid, deleted_at IS NULL AS open FROM users WHERE email = $1 ORDER BY created_at", email
    )
    assert [(r["owner_firebase_uid"], r["open"]) for r in rows] == [(old, False), (new_uid, True)]


async def test_two_open_accounts_still_cannot_share_an_email(create_db_pool):
    email = f"{uuid4().hex}@example.com"
    await add_user(create_db_pool, email=email)
    with pytest.raises(Exception, match="users_email_open_key"):
        await create_db_pool.execute(
            "INSERT INTO users (owner_firebase_uid, email) VALUES ($1, $2)", f"user_{uuid4()}", email
        )


async def test_admins_see_deleted_accounts_separately(create_db_pool, monkeypatch):
    pool = create_db_pool
    boss = await add_user(pool, is_admin=True)
    monkeypatch.setenv("SWAPWITHUS_OWNER_UIDS", boss)  # only owners may make admins
    me = await add_user(pool, name=f"Closed {uuid4().hex[:6]}")
    async with pool.acquire() as conn:
        await close_account(conn, me)

    open_list = (await call("get", "/api/admin/users?page_size=100", boss)).json()["items"]
    deleted_list = (await call("get", "/api/admin/users?status=deleted&page_size=100", boss)).json()["items"]
    stats = (await call("get", "/api/admin/stats", boss)).json()
    delete_again = await call("post", f"/api/admin/users/{me}/delete", boss, json={"reason": "Testing the rules"})
    make_admin = await call("post", f"/api/admin/users/{me}/make-admin", boss)

    assert me not in [u["owner_firebase_uid"] for u in open_list]
    mine = next(u for u in deleted_list if u["owner_firebase_uid"] == me)
    assert mine["deleted_at"] is not None
    assert stats["deleted_users"] >= 1
    assert delete_again.status_code == 409
    assert make_admin.status_code == 409  # never a deleted account

