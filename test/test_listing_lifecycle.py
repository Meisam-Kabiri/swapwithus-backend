"""
What happens to listings when a swap completes. Owners never change: each listing gets a
status (swapped, given, lent), a link to the swap, and is hidden from browse. Homes and
caravans stay published, because their swap was a stay or a trip.
"""
import json
from test.factories import add_listing, add_user
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.middleware.auth import extract_firebase_user_uid

# Random tiny caravan lengths can be rounded to 0.0, which the database rejects
OVERRIDES = {"caravans": {"length_meters": 6.0}}


@pytest.fixture(autouse=True)
def setup():
    app.state.limiter.enabled = False
    with patch("app.services.listing_privacy._accepted_conversations", return_value=[]):
        yield
    app.dependency_overrides.clear()


def as_user(uid):
    app.dependency_overrides[extract_firebase_user_uid] = lambda: uid


async def call(method, path, uid=None, **kwargs):
    if uid:
        as_user(uid)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await getattr(client, method)(path, **kwargs)


async def listing(pool, owner, category, **fields):
    listing_id = await add_listing(pool, owner, category, num_images=0, **{**OVERRIDES.get(category, {}), **fields})
    # browse only shows listings with a photo
    path = f"{category}/{listing_id}.jpg"
    await pool.execute(
        "INSERT INTO images (owner_firebase_uid, listing_id, category, public_url, cdn_url, is_hero, sort_order)"
        " VALUES ($1, $2, $3, $4, $5, TRUE, 0)",
        owner, listing_id, category,
        f"https://storage.googleapis.com/swapwithus-listing-images/{path}", f"https://cdn.swapwithus.com/{path}",
    )
    return listing_id


async def complete_swap(a, a_listing, a_category, b, b_listing, b_category):
    """a offers a_listing for b's b_listing; b accepts; both confirm they got their item."""
    created = await call("post", "/api/swaps", a, json={
        "myListingId": a_listing, "myListingCategory": a_category,
        "theirListingId": b_listing, "theirListingCategory": b_category,
    })
    assert created.status_code == 201, created.text
    chain_id = created.json()["chain_id"]
    assert (await call("post", f"/api/swaps/{chain_id}/accept", b)).status_code == 200
    assert (await call("post", f"/api/swaps/{chain_id}/confirm-receipt", a)).status_code == 200
    done = await call("post", f"/api/swaps/{chain_id}/confirm-receipt", b)
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "completed"
    return chain_id


async def row(pool, category, listing_id):
    return await pool.fetchrow(
        f"SELECT owner_firebase_uid, status, swap_chain_id FROM {category} WHERE listing_id = $1", listing_id
    )


async def browse_ids(category=None):
    params = {"page_size": 100, **({"category": category} if category else {})}
    response = await call("get", "/api/browse", params=params)
    assert response.status_code == 200, response.text
    return {item["listingId"] for item in response.json()["listings"]}


# ---------- completing a swap ----------

async def test_swapped_items_keep_their_owner_and_leave_browse(create_db_pool):
    a, b = await add_user(create_db_pool), await add_user(create_db_pool)
    jacket = await listing(create_db_pool, a, "clothes")
    book = await listing(create_db_pool, b, "books", exchange_mode="permanent")
    assert {jacket, book} <= await browse_ids()

    chain_id = await complete_swap(a, jacket, "clothes", b, book, "books")

    for category, listing_id, owner in (("clothes", jacket, a), ("books", book, b)):
        saved = await row(create_db_pool, category, listing_id)
        assert saved["owner_firebase_uid"] == owner  # never moved to the other person
        assert saved["status"] == "swapped"
        assert str(saved["swap_chain_id"]) == chain_id
    assert not {jacket, book} & await browse_ids()

    mine = (await call("get", "/api/listings/me", a)).json()
    assert [(item["listingId"], item["status"]) for item in mine["clothes"]] == [(jacket, "swapped")]


async def test_homes_stay_published_after_a_swap(create_db_pool):
    a, b = await add_user(create_db_pool), await add_user(create_db_pool)
    home_a = await listing(create_db_pool, a, "homes")
    home_b = await listing(create_db_pool, b, "homes")

    chain_id = await complete_swap(a, home_a, "homes", b, home_b, "homes")

    for listing_id, owner in ((home_a, a), (home_b, b)):
        saved = await row(create_db_pool, "homes", listing_id)
        assert saved["owner_firebase_uid"] == owner
        assert saved["status"] == "published"  # it was a stay: offered again
        assert str(saved["swap_chain_id"]) == chain_id
    assert {home_a, home_b} <= await browse_ids("homes")


async def test_a_lent_book_comes_back_with_mark_as_returned(create_db_pool):
    a, b = await add_user(create_db_pool), await add_user(create_db_pool)
    book = await listing(create_db_pool, a, "books", exchange_mode="loan")
    jacket = await listing(create_db_pool, b, "clothes")

    await complete_swap(a, book, "books", b, jacket, "clothes")
    assert (await row(create_db_pool, "books", book))["status"] == "lent"
    assert book not in await browse_ids()

    not_owner = await call("post", f"/api/listings/books/{book}/returned", b)
    returned = await call("post", f"/api/listings/books/{book}/returned", a)
    again = await call("post", f"/api/listings/books/{book}/returned", a)

    assert not_owner.status_code == 403
    assert returned.status_code == 200, returned.text
    assert (await row(create_db_pool, "books", book))["status"] == "published"
    assert book in await browse_ids()
    assert again.status_code == 409  # only a lent listing can be returned


# ---------- history is protected ----------

async def test_a_swapped_listing_cannot_be_republished(create_db_pool):
    a, b = await add_user(create_db_pool), await add_user(create_db_pool)
    jacket = await listing(create_db_pool, a, "clothes")
    book = await listing(create_db_pool, b, "books", exchange_mode="permanent")
    await complete_swap(a, jacket, "clothes", b, book, "books")

    republished = await call(
        "patch", f"/api/listings/clothes/{jacket}", a,
        data={"listing": json.dumps({"status": "published", "imagesMetadata": []})},
    )

    assert republished.status_code == 409
    assert (await row(create_db_pool, "clothes", jacket))["status"] == "swapped"


async def test_after_a_swap_the_owner_can_delete_the_listing_and_the_record_stays(create_db_pool):
    """Amanda swaps her "Red dress" and deletes the listing afterwards: the listing and its photos go;
    the swap, the review and a photo-less line on her profile stay."""
    amanda, xavier = await add_user(create_db_pool), await add_user(create_db_pool)
    dress = await listing(create_db_pool, amanda, "clothes", title="Red dress")
    book = await listing(create_db_pool, xavier, "books", exchange_mode="permanent")
    chain_id = await complete_swap(amanda, dress, "clothes", xavier, book, "books")
    review = await call("post", "/api/reviews", xavier, json={"swap_id": chain_id, "reviewee_uid": amanda, "rating": 5})
    assert review.status_code in (200, 201), review.text
    storage = AsyncMock()

    with patch("app.api.listings.delete_all_images_from_storage", new=storage):
        deleted = await call("delete", f"/api/listings/clothes/{dress}", amanda)

    assert deleted.status_code == 200, deleted.text
    assert await row(create_db_pool, "clothes", dress) is None
    assert await create_db_pool.fetchval("SELECT COUNT(*) FROM images WHERE listing_id = $1", dress) == 0
    assert storage.await_args.args[0] == [f"https://storage.googleapis.com/swapwithus-listing-images/clothes/{dress}.jpg"]
    # the swap and the review are untouched
    assert await create_db_pool.fetchval("SELECT status FROM swap_chains WHERE chain_id = $1", chain_id) == "completed"
    assert await create_db_pool.fetchval("SELECT COUNT(*) FROM reviews WHERE swap_id = $1", chain_id) == 1
    # Xavier's swaps page still names the item, without a photo
    legs = (await call("get", f"/api/swaps/{chain_id}", xavier)).json()["legs"]
    dress_leg = next(leg for leg in legs if leg["listing_id"] == dress)
    assert (dress_leg["listing_title"], dress_leg["listing_image"]) == ("Red dress", None)
    # Amanda's public profile: the line, no photo, no place, marked deleted (no link)
    profile = (await call("get", f"/api/users/{amanda}/listings")).json()["listings"]
    line = next(item for item in profile if item["listingId"] == dress)
    assert (line["title"], line["category"], line["status"], line["deleted"]) == ("Red dress", "clothes", "swapped", True)
    assert (line["heroImageUrl"], line["city"], line["country"]) == (None, None, None)
    # the counts on the profile don't change
    assert (await call("get", f"/api/users/{amanda}")).json()["totalSwapsCompleted"] == 1


async def test_a_deleted_gift_shows_as_given_on_the_profile(create_db_pool):
    amanda, suzanne = await add_user(create_db_pool), await add_user(create_db_pool)
    lamp = await listing(create_db_pool, amanda, "others", title="Floor lamp", offer_type="free")
    created = await call("post", "/api/swaps", suzanne, json={"theirListingId": lamp, "theirListingCategory": "others"})
    chain_id = created.json()["chain_id"]
    assert (await call("post", f"/api/swaps/{chain_id}/accept", amanda)).status_code == 200
    assert (await call("post", f"/api/swaps/{chain_id}/confirm-receipt", suzanne)).status_code == 200

    with patch("app.api.listings.delete_all_images_from_storage", new=AsyncMock()):
        assert (await call("delete", f"/api/listings/others/{lamp}", amanda)).status_code == 200

    profile = (await call("get", f"/api/users/{amanda}/listings")).json()["listings"]
    assert [(i["title"], i["status"], i.get("deleted")) for i in profile if i["listingId"] == lamp] == [
        ("Floor lamp", "given", True)
    ]
    # Suzanne received it; it never appears on her profile
    assert lamp not in {i["listingId"] for i in (await call("get", f"/api/users/{suzanne}/listings")).json()["listings"]}


async def test_the_saved_title_is_the_one_at_handover(create_db_pool):
    """Proposed as "Red dress", renamed "Red silk dress" before the handover, then deleted."""
    amanda, xavier = await add_user(create_db_pool), await add_user(create_db_pool)
    dress = await listing(create_db_pool, amanda, "clothes", title="Red dress")
    book = await listing(create_db_pool, xavier, "books", exchange_mode="permanent")
    created = await call("post", "/api/swaps", xavier, json={
        "myListingId": book, "myListingCategory": "books", "theirListingId": dress, "theirListingCategory": "clothes",
    })
    chain_id = created.json()["chain_id"]
    saved = "SELECT listing_title FROM swap_legs WHERE chain_id = $1 AND listing_id = $2"
    assert await create_db_pool.fetchval(saved, chain_id, dress) == "Red dress"

    await create_db_pool.execute("UPDATE clothes SET title = 'Red silk dress' WHERE listing_id = $1", dress)
    assert (await call("post", f"/api/swaps/{chain_id}/accept", amanda)).status_code == 200
    for uid in (xavier, amanda):
        assert (await call("post", f"/api/swaps/{chain_id}/confirm-receipt", uid)).status_code == 200

    assert await create_db_pool.fetchval(saved, chain_id, dress) == "Red silk dress"


async def test_a_swapped_item_cannot_be_requested_again(create_db_pool):
    a, b, c = await add_user(create_db_pool), await add_user(create_db_pool), await add_user(create_db_pool)
    jacket = await listing(create_db_pool, a, "clothes")
    book = await listing(create_db_pool, b, "books", exchange_mode="permanent")
    await complete_swap(a, jacket, "clothes", b, book, "books")
    my_item = await listing(create_db_pool, c, "clothes")

    response = await call("post", "/api/swaps", c, json={
        "myListingId": my_item, "myListingCategory": "clothes",
        "theirListingId": jacket, "theirListingCategory": "clothes",
    })
    assert response.status_code == 400
    assert "no longer available" in response.text


# ---------- pausing ----------

async def test_a_paused_listing_is_hidden_and_cannot_be_requested(create_db_pool):
    owner, other = await add_user(create_db_pool), await add_user(create_db_pool)
    home = await listing(create_db_pool, owner, "homes")
    other_home = await listing(create_db_pool, other, "homes")

    async def set_status(status):
        response = await call(
            "patch", f"/api/listings/homes/{home}", owner,
            data={"listing": json.dumps({"status": status, "imagesMetadata": []})},
        )
        assert response.status_code == 200, response.text

    await set_status("paused")
    assert home not in await browse_ids("homes")
    request = await call("post", "/api/swaps", other, json={
        "myListingId": other_home, "myListingCategory": "homes",
        "theirListingId": home, "theirListingCategory": "homes",
    })
    assert request.status_code == 400

    await set_status("published")
    assert home in await browse_ids("homes")


async def test_owners_cannot_set_swap_statuses_themselves(create_db_pool):
    owner = await add_user(create_db_pool)
    jacket = await listing(create_db_pool, owner, "clothes")
    response = await call(
        "patch", f"/api/listings/clothes/{jacket}", owner,
        data={"listing": json.dumps({"status": "given", "imagesMetadata": []})},
    )
    assert response.status_code == 422
    assert (await row(create_db_pool, "clothes", jacket))["status"] == "published"


async def test_public_profile_shows_history_but_not_paused(create_db_pool):
    a, b = await add_user(create_db_pool), await add_user(create_db_pool)
    jacket = await listing(create_db_pool, a, "clothes")
    book = await listing(create_db_pool, b, "books", exchange_mode="permanent")
    await complete_swap(a, jacket, "clothes", b, book, "books")
    paused = await listing(create_db_pool, a, "clothes", status="paused")
    available = await listing(create_db_pool, a, "clothes")

    profile = (await call("get", f"/api/users/{a}/listings")).json()["listings"]
    shown = {item["listingId"]: item["status"] for item in profile}

    assert shown == {jacket: "swapped", available: "published"}
    assert paused not in shown


async def test_public_profile_sends_the_photo_as_hero_image_url(create_db_pool):
    """The profile page reads heroImageUrl; it showed "No image" while this was hero_image_url."""
    owner = await add_user(create_db_pool)
    jacket = await listing(create_db_pool, owner, "clothes")

    profile = (await call("get", f"/api/users/{owner}/listings")).json()["listings"]
    card = next(item for item in profile if item["listingId"] == jacket)

    assert card["heroImageUrl"] == f"https://cdn.swapwithus.com/clothes/{jacket}.jpg"
    assert "hero_image_url" not in card
