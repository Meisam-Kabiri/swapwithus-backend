"""
The status at the top of a swap's chat follows the swap: every change to a swap (accept, the
requests declined because of it, confirm, cancel, ban, deleted account, admin actions) is copied
onto its chat in Firestore. Firestore is replaced by a recorder here.
"""
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.middleware.auth import extract_firebase_user_uid
from app.services import moderation
from app.services.account_data import close_account
from test.factories import add_listing, add_user


@pytest.fixture(autouse=True)
def chats(monkeypatch):
    """What was written to each chat: {conversation_id: [status, ...]}"""
    app.state.limiter.enabled = False
    monkeypatch.delenv("SWAPWITHUS_OWNER_UIDS", raising=False)
    written: dict[str, list[str]] = {}
    with patch("app.services.chat_status._write_status",
               side_effect=lambda conversation_id, status: written.setdefault(conversation_id, []).append(status)), \
         patch.object(moderation.firebase_auth, "revoke_refresh_tokens"), \
         patch.object(moderation.firebase_auth, "update_user"):
        yield written
    app.dependency_overrides.clear()


async def call(method, path, uid, **kwargs):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with patch.dict(app.dependency_overrides, {extract_firebase_user_uid: lambda: uid}):
            return await getattr(client, method)(path, **kwargs)


async def ask(uid, listing_id, chat=None):
    body = {"theirListingId": listing_id, "theirListingCategory": "clothes"}
    if chat:
        body["conversationId"] = chat
    response = await call("post", "/api/swaps", uid, json=body)
    assert response.status_code == 201, response.text
    return response.json()["chain_id"]


async def dress_with_two_asks(pool):
    """Amanda gives a dress away; Jade (chat-jade) and Suzanne (chat-suzanne) ask for it."""
    amanda, jade, suzanne = await add_user(pool), await add_user(pool), await add_user(pool)
    dress = await add_listing(pool, amanda, "clothes", num_images=0, offer_type="free")
    jade_swap = await ask(jade, dress, "chat-jade")
    suzanne_swap = await ask(suzanne, dress, "chat-suzanne")
    return amanda, jade, suzanne, dress, jade_swap, suzanne_swap


async def test_accepting_updates_this_chat_and_the_chats_of_requests_declined_because_of_it(create_db_pool, chats):
    amanda, _, _, _, jade_swap, _ = await dress_with_two_asks(create_db_pool)

    assert (await call("patch", f"/api/swaps/{jade_swap}/accept", amanda)).status_code == 200

    assert chats == {"chat-jade": ["accepted"], "chat-suzanne": ["cancelled"]}


async def test_confirming_receipt_shows_completed(create_db_pool, chats):
    amanda, jade, _, _, jade_swap, _ = await dress_with_two_asks(create_db_pool)
    await call("patch", f"/api/swaps/{jade_swap}/accept", amanda)

    assert (await call("post", f"/api/swaps/{jade_swap}/confirm-receipt", jade)).status_code == 200

    assert chats["chat-jade"] == ["accepted", "completed"]


@pytest.mark.parametrize("action, who", [("cancel", "jade"), ("decline", "amanda")])
async def test_cancelling_or_declining_shows_cancelled(create_db_pool, chats, action, who):
    amanda, jade, _, _, jade_swap, _ = await dress_with_two_asks(create_db_pool)

    response = await call("post" if action == "cancel" else "patch", f"/api/swaps/{jade_swap}/{action}",
                          {"jade": jade, "amanda": amanda}[who])

    assert response.status_code == 200, response.text
    assert chats == {"chat-jade": ["cancelled"]}  # Suzanne's request is untouched


async def test_a_swap_without_a_chat_writes_nothing(create_db_pool, chats):
    amanda, jade = await add_user(create_db_pool), await add_user(create_db_pool)
    dress = await add_listing(create_db_pool, amanda, "clothes", num_images=0, offer_type="free")
    swap = await ask(jade, dress)

    assert (await call("patch", f"/api/swaps/{swap}/accept", amanda)).status_code == 200
    assert chats == {}


async def test_the_swap_still_changes_when_the_chat_cannot_be_updated(create_db_pool):
    amanda, _, _, _, jade_swap, _ = await dress_with_two_asks(create_db_pool)

    with patch("app.services.chat_status._write_status", side_effect=RuntimeError("Firestore is down")):
        response = await call("patch", f"/api/swaps/{jade_swap}/accept", amanda)

    assert response.status_code == 200
    assert await create_db_pool.fetchval("SELECT status FROM swap_chains WHERE chain_id = $1", jade_swap) == "accepted"


async def test_a_ban_cancels_the_swaps_and_their_chats_show_it(create_db_pool, chats):
    _, jade, _, _, _, _ = await dress_with_two_asks(create_db_pool)
    boss = await add_user(create_db_pool, is_admin=True)

    response = await call("post", f"/api/admin/users/{jade}/ban", boss, json={"reason": "Scamming other users"})

    assert response.status_code == 200, response.text
    assert chats == {"chat-jade": ["cancelled"]}


async def test_a_deleted_account_cancels_its_swaps_and_their_chats_show_it(create_db_pool, chats):
    _, jade, _, _, _, _ = await dress_with_two_asks(create_db_pool)

    async with create_db_pool.acquire() as conn:
        await close_account(conn, jade)

    assert chats == {"chat-jade": ["cancelled"]}


async def test_an_admin_cancelling_a_swap_updates_its_chat(create_db_pool, chats):
    _, _, _, _, jade_swap, _ = await dress_with_two_asks(create_db_pool)
    boss = await add_user(create_db_pool, is_admin=True)

    response = await call("post", f"/api/admin/swaps/{jade_swap}/cancel", boss, json={"reason": "Reported as a scam"})

    assert response.status_code == 200, response.text
    assert chats == {"chat-jade": ["cancelled"]}


async def test_an_admin_removing_the_item_updates_every_chat_about_it(create_db_pool, chats):
    _, _, _, dress, _, _ = await dress_with_two_asks(create_db_pool)
    boss = await add_user(create_db_pool, is_admin=True)

    response = await call("post", f"/api/admin/listings/{dress}/remove", boss, json={"reason": "Not allowed on the site"})

    assert response.status_code == 200, response.text
    assert chats == {"chat-jade": ["cancelled"], "chat-suzanne": ["cancelled"]}
