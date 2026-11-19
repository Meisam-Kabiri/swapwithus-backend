"""
Giving items away for free: asking without offering anything, several people asking at once,
the giver choosing one (the others are declined automatically), and the request limits.
"""
import asyncio
from test.factories import add_listing, add_user
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.middleware.auth import extract_firebase_user_uid
from app.services.swap_chain_service import (DECLINED_BECAUSE_TAKEN, MAX_FREE_REQUESTS_PER_WEEK,
                                             MAX_OPEN_FREE_REQUESTS)


@pytest.fixture(autouse=True)
def setup():
    app.state.limiter.enabled = False
    yield
    app.dependency_overrides.clear()


async def call(method, path, uid, **kwargs):
    """Each call sends its own user's token, so concurrent calls can be different users."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with patch.dict(app.dependency_overrides, {extract_firebase_user_uid: lambda: uid}):
            return await getattr(client, method)(path, **kwargs)


async def free_item(pool, owner, offer_type="free", category="clothes"):
    return await add_listing(pool, owner, category, num_images=0, offer_type=offer_type)


async def ask(uid, listing_id, category="clothes"):
    return await call("post", "/api/swaps", uid, json={"theirListingId": listing_id, "theirListingCategory": category})


async def status_of(pool, chain_id):
    return await pool.fetchrow("SELECT status, cancel_reason FROM swap_chains WHERE chain_id = $1", chain_id)


# ---------- asking ----------

async def test_a_free_item_can_be_asked_for_without_offering_anything(create_db_pool):
    giver, receiver = await add_user(create_db_pool), await add_user(create_db_pool)
    sofa = await free_item(create_db_pool, giver)

    response = await ask(receiver, sofa)

    assert response.status_code == 201, response.text
    chain = response.json()
    assert chain["is_gift"] is True
    assert chain["status"] == "pending"
    assert [(leg["from_user"], leg["to_user"], leg["accepted"]) for leg in chain["legs"]] == [(giver, receiver, False)]


async def test_swap_or_free_items_can_be_asked_for_too(create_db_pool):
    giver, receiver = await add_user(create_db_pool), await add_user(create_db_pool)
    guitar = await free_item(create_db_pool, giver, offer_type="swap_or_free")
    assert (await ask(receiver, guitar)).status_code == 201


@pytest.mark.parametrize("problem", ["swap_only", "home", "own_item", "asked_twice", "half_offer"])
async def test_requests_that_are_refused(create_db_pool, problem):
    giver, receiver = await add_user(create_db_pool), await add_user(create_db_pool)
    if problem == "swap_only":
        response = await ask(receiver, await free_item(create_db_pool, giver, offer_type="swap"))
    elif problem == "home":
        home = await add_listing(create_db_pool, giver, "homes", num_images=0)
        response = await ask(receiver, home, category="homes")  # homes can't be free
    elif problem == "own_item":
        response = await ask(giver, await free_item(create_db_pool, giver))
    elif problem == "asked_twice":
        sofa = await free_item(create_db_pool, giver)
        assert (await ask(receiver, sofa)).status_code == 201
        response = await ask(receiver, sofa)
    else:  # an offered item without its category
        sofa = await free_item(create_db_pool, giver)
        response = await call("post", "/api/swaps", receiver, json={
            "theirListingId": sofa, "theirListingCategory": "clothes", "myListingId": sofa,
        })
    assert response.status_code in (400, 422), response.text


# ---------- several people ask, the giver picks one ----------

async def test_accepting_one_request_declines_the_others(create_db_pool):
    giver = await add_user(create_db_pool)
    askers = [await add_user(create_db_pool) for _ in range(3)]
    sofa = await free_item(create_db_pool, giver)
    chains = []
    for asker in askers:
        response = await ask(asker, sofa)
        assert response.status_code == 201, response.text  # pending requests don't lock the item
        chains.append(response.json()["chain_id"])

    accepted = await call("post", f"/api/swaps/{chains[1]}/accept", giver)

    assert accepted.status_code == 200, accepted.text
    assert (await status_of(create_db_pool, chains[1]))["status"] == "accepted"
    for chain_id in (chains[0], chains[2]):
        row = await status_of(create_db_pool, chain_id)
        assert row["status"] == "cancelled"
        assert row["cancel_reason"] == DECLINED_BECAUSE_TAKEN
    # nobody else can ask now: it's promised
    late = await ask(await add_user(create_db_pool), sofa)
    assert late.status_code == 400


async def test_a_gift_ends_as_given_with_the_owner_unchanged(create_db_pool):
    giver, receiver = await add_user(create_db_pool), await add_user(create_db_pool)
    sofa = await free_item(create_db_pool, giver)
    chain_id = (await ask(receiver, sofa)).json()["chain_id"]

    assert (await call("post", f"/api/swaps/{chain_id}/accept", giver)).status_code == 200
    done = await call("post", f"/api/swaps/{chain_id}/confirm-receipt", receiver)

    assert done.status_code == 200, done.text
    assert done.json()["status"] == "completed"
    listing = await create_db_pool.fetchrow(
        "SELECT owner_firebase_uid, status, swap_chain_id FROM clothes WHERE listing_id = $1", sofa
    )
    assert listing["owner_firebase_uid"] == giver
    assert listing["status"] == "given"
    assert str(listing["swap_chain_id"]) == chain_id


async def test_two_accepts_at_the_same_moment_promise_the_item_only_once(create_db_pool):
    giver = await add_user(create_db_pool)
    sofa = await free_item(create_db_pool, giver)
    first = (await ask(await add_user(create_db_pool), sofa)).json()["chain_id"]
    second = (await ask(await add_user(create_db_pool), sofa)).json()["chain_id"]

    # Make the race real: pause right after the "already promised?" check, before saving.
    # Without the row lock, both accepts would pass the check during the pause and both be
    # accepted. With it, the second waits at the lock until the first has saved.
    from app.services import swap_chain_service
    original = swap_chain_service.listings_already_in_active_chain

    async def slow_check(conn, listing_ids):
        promised = await original(conn, listing_ids)
        await asyncio.sleep(0.3)
        return promised

    with patch.object(swap_chain_service, "listings_already_in_active_chain", slow_check):
        results = await asyncio.gather(
            call("post", f"/api/swaps/{first}/accept", giver),
            call("post", f"/api/swaps/{second}/accept", giver),
        )

    codes = sorted(r.status_code for r in results)
    assert codes == [200, 400], [r.text for r in results]
    statuses = {(await status_of(create_db_pool, c))["status"] for c in (first, second)}
    assert statuses == {"accepted", "cancelled"}


async def test_swap_offers_for_the_same_item_also_coexist_until_one_is_accepted(create_db_pool):
    owner = await add_user(create_db_pool)
    jacket = await add_listing(create_db_pool, owner, "clothes", num_images=0)
    offers = []
    for _ in range(2):
        offerer = await add_user(create_db_pool)
        my_item = await add_listing(create_db_pool, offerer, "clothes", num_images=0)
        response = await call("post", "/api/swaps", offerer, json={
            "myListingId": my_item, "myListingCategory": "clothes",
            "theirListingId": jacket, "theirListingCategory": "clothes",
        })
        assert response.status_code == 201, response.text
        offers.append(response.json()["chain_id"])

    assert (await call("post", f"/api/swaps/{offers[0]}/accept", owner)).status_code == 200
    assert (await status_of(create_db_pool, offers[1]))["status"] == "cancelled"


# ---------- limits ----------

async def test_at_most_five_open_free_requests(create_db_pool):
    receiver = await add_user(create_db_pool)
    for _ in range(MAX_OPEN_FREE_REQUESTS):
        item = await free_item(create_db_pool, await add_user(create_db_pool))
        assert (await ask(receiver, item)).status_code == 201

    one_more = await ask(receiver, await free_item(create_db_pool, await add_user(create_db_pool)))
    assert one_more.status_code == 429
    assert str(MAX_OPEN_FREE_REQUESTS) in one_more.text


async def test_at_most_ten_free_requests_per_week(create_db_pool):
    receiver = await add_user(create_db_pool)
    for _ in range(MAX_FREE_REQUESTS_PER_WEEK):
        item = await free_item(create_db_pool, await add_user(create_db_pool))
        response = await ask(receiver, item)
        assert response.status_code == 201, response.text
        # cancel it again, so the open-requests limit doesn't stop us first
        assert (await call("post", f"/api/swaps/{response.json()['chain_id']}/cancel", receiver)).status_code == 200

    one_more = await ask(receiver, await free_item(create_db_pool, await add_user(create_db_pool)))
    assert one_more.status_code == 429
    assert "per week" in one_more.text
