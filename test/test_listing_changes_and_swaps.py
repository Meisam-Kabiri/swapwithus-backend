"""
What happens to swaps when an owner pauses or deletes an item:
- pending requests for it are cancelled ("The item is no longer available") and their chats follow
- an item promised in an accepted swap can't be deleted
- a request whose item is gone answers "This item is no longer available", never a raw id
Firestore and storage are replaced by recorders here.
"""
import json
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.middleware.auth import extract_firebase_user_uid
from test.factories import add_listing, add_user

GONE = "The item is no longer available"


@pytest.fixture(autouse=True)
def chats():
    """What was written to each chat: {conversation_id: [status, ...]}"""
    app.state.limiter.enabled = False
    written: dict[str, list[str]] = {}
    with patch("app.services.chat_status._write_status",
               side_effect=lambda conversation_id, status: written.setdefault(conversation_id, []).append(status)), \
         patch("app.api.listings.delete_all_images_from_storage", new=AsyncMock()):
        yield written
    app.dependency_overrides.clear()


async def call(method, path, uid, **kwargs):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with patch.dict(app.dependency_overrides, {extract_firebase_user_uid: lambda: uid}):
            return await getattr(client, method)(path, **kwargs)


async def ask(uid, listing_id, chat, offer=None):
    """uid asks for a clothes listing, optionally offering one of their own clothes listings."""
    body = {"theirListingId": listing_id, "theirListingCategory": "clothes", "conversationId": chat}
    if offer:
        body |= {"myListingId": offer, "myListingCategory": "clothes"}
    response = await call("post", "/api/swaps", uid, json=body)
    assert response.status_code == 201, response.text
    return response.json()["chain_id"]


async def swap_of(pool, chain_id):
    return await pool.fetchrow("SELECT status, cancel_reason, cancelled_by FROM swap_chains WHERE chain_id = $1", chain_id)


async def set_status(owner, listing_id, status):
    return await call("patch", f"/api/listings/clothes/{listing_id}", owner,
                      data={"listing": json.dumps({"status": status, "imagesMetadata": []})})


async def test_pausing_an_item_cancels_its_pending_requests(create_db_pool, chats):
    amanda, xavier = await add_user(create_db_pool), await add_user(create_db_pool)
    jacket = await add_listing(create_db_pool, amanda, "clothes", num_images=0, offer_type="free")
    request = await ask(xavier, jacket, "chat-x")

    response = await set_status(amanda, jacket, "paused")

    assert response.status_code == 200, response.text
    swap = await swap_of(create_db_pool, request)
    assert (swap["status"], swap["cancel_reason"], swap["cancelled_by"]) == ("cancelled", GONE, None)
    assert chats == {"chat-x": ["cancelled"]}


async def test_editing_a_published_item_leaves_its_requests_alone(create_db_pool, chats):
    amanda, xavier = await add_user(create_db_pool), await add_user(create_db_pool)
    jacket = await add_listing(create_db_pool, amanda, "clothes", num_images=0, offer_type="free")
    request = await ask(xavier, jacket, "chat-x")

    assert (await set_status(amanda, jacket, "published")).status_code == 200
    edit = await call("patch", f"/api/listings/clothes/{jacket}", amanda,
                      data={"listing": json.dumps({"title": "Warm winter jacket", "imagesMetadata": []})})

    assert edit.status_code == 200, edit.text
    assert (await swap_of(create_db_pool, request))["status"] == "pending"
    assert chats == {}


async def test_pausing_does_not_cancel_an_accepted_swap(create_db_pool, chats):
    amanda, xavier = await add_user(create_db_pool), await add_user(create_db_pool)
    jacket = await add_listing(create_db_pool, amanda, "clothes", num_images=0, offer_type="free")
    swap_id = await ask(xavier, jacket, "chat-x")
    assert (await call("patch", f"/api/swaps/{swap_id}/accept", amanda)).status_code == 200
    chats.clear()

    assert (await set_status(amanda, jacket, "paused")).status_code == 200

    assert (await swap_of(create_db_pool, swap_id))["status"] == "accepted"
    assert chats == {}


async def test_deleting_an_item_cancels_requests_for_it_and_requests_offering_it(create_db_pool, chats):
    """Xavier asked for Amanda's jacket, and offered his scarf for Suzanne's hat. He deletes the scarf;
    Amanda deletes the jacket. Both requests end; other people's swaps are untouched."""
    amanda, xavier, suzanne = await add_user(create_db_pool), await add_user(create_db_pool), await add_user(create_db_pool)
    jacket = await add_listing(create_db_pool, amanda, "clothes", num_images=0, offer_type="free")
    hat = await add_listing(create_db_pool, suzanne, "clothes", num_images=0, offer_type="swap")
    scarf = await add_listing(create_db_pool, xavier, "clothes", num_images=0, offer_type="swap")
    belt = await add_listing(create_db_pool, amanda, "clothes", num_images=0, offer_type="swap")
    other_hat_request = await ask(amanda, hat, "chat-other", offer=belt)
    for_the_jacket = await ask(xavier, jacket, "chat-jacket")
    offering_the_scarf = await ask(xavier, hat, "chat-scarf", offer=scarf)

    assert (await call("delete", f"/api/listings/clothes/{scarf}", xavier)).status_code == 200
    assert (await call("delete", f"/api/listings/clothes/{jacket}", amanda)).status_code == 200

    for chain_id in (for_the_jacket, offering_the_scarf):
        swap = await swap_of(create_db_pool, chain_id)
        assert (swap["status"], swap["cancel_reason"]) == ("cancelled", GONE)
    assert (await swap_of(create_db_pool, other_hat_request))["status"] == "pending"
    assert chats == {"chat-scarf": ["cancelled"], "chat-jacket": ["cancelled"]}


async def test_an_item_in_an_accepted_swap_cannot_be_deleted(create_db_pool, chats):
    amanda, xavier = await add_user(create_db_pool), await add_user(create_db_pool)
    jacket = await add_listing(create_db_pool, amanda, "clothes", num_images=0, offer_type="free")
    swap_id = await ask(xavier, jacket, "chat-x")
    assert (await call("patch", f"/api/swaps/{swap_id}/accept", amanda)).status_code == 200

    response = await call("delete", f"/api/listings/clothes/{jacket}", amanda)

    assert response.status_code == 409
    assert "Cancel the swap first" in response.json()["detail"]
    assert await create_db_pool.fetchval("SELECT status FROM clothes WHERE listing_id = $1", jacket) == "published"
    assert (await swap_of(create_db_pool, swap_id))["status"] == "accepted"


async def test_after_cancelling_the_swap_the_item_can_be_deleted(create_db_pool, chats):
    amanda, xavier = await add_user(create_db_pool), await add_user(create_db_pool)
    jacket = await add_listing(create_db_pool, amanda, "clothes", num_images=0, offer_type="free")
    swap_id = await ask(xavier, jacket, "chat-x")
    assert (await call("patch", f"/api/swaps/{swap_id}/accept", amanda)).status_code == 200
    assert (await call("patch", f"/api/swaps/{swap_id}/cancel", amanda)).status_code == 200

    assert (await call("delete", f"/api/listings/clothes/{jacket}", amanda)).status_code == 200


async def test_accepting_a_request_whose_item_is_gone_says_so_without_ids(create_db_pool, chats):
    """An old request (from before this fix) for an item that no longer exists."""
    amanda, xavier = await add_user(create_db_pool), await add_user(create_db_pool)
    jacket = await add_listing(create_db_pool, amanda, "clothes", num_images=0, offer_type="swap")
    scarf = await add_listing(create_db_pool, xavier, "clothes", num_images=0, offer_type="swap")
    request = await ask(xavier, jacket, "chat-x", offer=scarf)
    await create_db_pool.execute("DELETE FROM clothes WHERE listing_id = $1", scarf)  # gone without the fix's cleanup

    response = await call("patch", f"/api/swaps/{request}/accept", amanda)

    assert response.status_code == 404
    assert response.json()["detail"] == "This item is no longer available"
    assert scarf not in response.text
