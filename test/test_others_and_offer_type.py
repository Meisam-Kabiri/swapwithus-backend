"""
New "others" category (everything that isn't a home, book, clothes or caravan) and offer_type
(swap, free, or either) on every item category. Homes can't be free.
"""
import io
import json
from test.factories import add_listing, add_user
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import asyncpg
import pytest
from httpx import ASGITransport, AsyncClient

from app.constants import LISTING_CATEGORIES, OFFER_TYPE_CATEGORIES
from app.main import app
from app.middleware.auth import FirebaseUser, extract_firebase_user_uid, get_firebase_user
from app.models.listing_registry import LISTING_MODELS

OTHER = {
    "category": "others",
    "title": "Bosch cordless drill",
    "itemType": "tools_diy",
    "condition": "good",
    "city": "Helsinki",
    "country": "Finland",
    "exchangeMethod": "pickup_only",
    "itemSize": "fits_in_bag",
    "brand": "Bosch",
}
CLOTHES = {
    "category": "clothes",
    "title": "Red winter jacket",
    "clothingCategory": "jacket",
    "size": "M",
    "condition": "good",
    "city": "Helsinki",
    "country": "Finland",
    "exchangeMethod": "both",
}
HOME = {
    "category": "homes",
    "title": "Flat near the sea",
    "accommodationType": "entire_place",
    "propertyType": "apartment",
    "maxGuests": 2,
    "country": "FI",
    "city": "Helsinki",
}


@pytest.fixture(autouse=True)
def rate_limiter_off():
    app.state.limiter.enabled = False
    with patch("app.services.listing_privacy._accepted_conversations", return_value=[]):
        yield
    app.dependency_overrides.clear()


def client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def create(owner, body):
    """Create a listing through the real endpoint (photo upload faked). Returns (response, upload mock)."""
    app.dependency_overrides[get_firebase_user] = lambda: FirebaseUser(owner, f"{owner}@example.com", True)
    url = f"https://storage.googleapis.com/swapwithus-listing-images/{body['category']}/{uuid4()}.jpg"
    upload = AsyncMock(return_value=url)
    payload = {**body, "imagesMetadata": [{"tag": "a", "caption": "b", "isHero": True, "sortOrder": 0}]}
    with patch("app.api.listings.upload_photo_to_storage", new=upload):
        async with client() as c:
            response = await c.post(
                "/api/listings",
                data={"listing": json.dumps(payload)},
                files=[("images", ("a.jpg", io.BytesIO(b"\xff\xd8\xffx"), "image/jpeg"))],
            )
    return response, upload


async def created_id(owner, body):
    response, _ = await create(owner, body)
    assert response.status_code == 200, response.text
    return response.json()["id"]


# ---------- the "others" category ----------

def test_every_category_has_models():
    assert set(LISTING_MODELS) == set(LISTING_CATEGORIES)
    assert "others" in LISTING_CATEGORIES


async def test_an_other_listing_can_be_created_and_read(create_db_pool):
    owner = await add_user(create_db_pool)
    listing_id = await created_id(owner, OTHER)

    row = await create_db_pool.fetchrow("SELECT * FROM others WHERE listing_id = $1", listing_id)
    assert row["item_type"] == "tools_diy"
    assert row["owner_firebase_uid"] == owner
    assert row["offer_type"] == "swap"  # not sent, so the database default
    assert row["status"] == "published"

    async with client() as c:
        detail = (await c.get(f"/api/listings/others/{listing_id}")).json()
    assert detail["itemType"] == "tools_diy"
    assert detail["itemSize"] == "fits_in_bag"
    assert detail["brand"] == "Bosch"


async def test_other_listings_have_no_owner_details_column(create_db_pool):
    """Unlike the old tables, the owner's email, name and photo are never copied into the listing."""
    columns = {
        row["column_name"]
        for row in await create_db_pool.fetch(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'others'"
        )
    }
    assert not {"email", "name", "profile_image", "street_address", "latitude"} & columns


async def test_an_unknown_item_type_is_rejected_before_any_upload(create_db_pool):
    owner = await add_user(create_db_pool)
    response, upload = await create(owner, {**OTHER, "itemType": "spaceships"})

    assert response.status_code == 422
    upload.assert_not_called()


async def test_other_listings_appear_in_browse_my_listings_and_profile(create_db_pool):
    owner = await add_user(create_db_pool)
    listing_id = await created_id(owner, OTHER)

    async with client() as c:
        browse_others = (await c.get("/api/browse", params={"category": "others", "page_size": 100})).json()
        browse_all = (await c.get("/api/browse", params={"page_size": 100})).json()
        profile = (await c.get(f"/api/users/{owner}/listings")).json()
        app.dependency_overrides[extract_firebase_user_uid] = lambda: owner
        mine = (await c.get("/api/listings/me")).json()

    assert listing_id in [item["listingId"] for item in browse_others["listings"]]
    in_all = [item for item in browse_all["listings"] if item["listingId"] == listing_id]
    assert in_all and in_all[0]["category"] == "others"
    assert [item["category"] for item in profile["listings"]] == ["others"]
    assert [item["listingId"] for item in mine["others"]] == [listing_id]
    assert mine["total"] == 1


async def test_other_listings_can_be_liked(create_db_pool):
    listing_id = await created_id(await add_user(create_db_pool), OTHER)
    fan = await add_user(create_db_pool)
    app.dependency_overrides[extract_firebase_user_uid] = lambda: fan

    async with client() as c:
        liked = await c.post("/api/favorites", json={"listing_id": listing_id})
        favorites = (await c.get("/api/favorites")).json()

    assert liked.status_code == 200, liked.text
    assert [f["category"] for f in favorites] == ["others"]


async def test_other_listings_can_be_edited_and_deleted(create_db_pool):
    owner = await add_user(create_db_pool)
    listing_id = await created_id(owner, OTHER)
    app.dependency_overrides[extract_firebase_user_uid] = lambda: owner

    with patch("app.api.listings.delete_all_images_from_storage", new=AsyncMock()):
        async with client() as c:
            edited = await c.patch(
                f"/api/listings/others/{listing_id}",
                data={"listing": json.dumps({"title": "Bosch drill with 2 batteries", "imagesMetadata": []})},
            )
            deleted = await c.delete(f"/api/listings/others/{listing_id}")

    assert edited.status_code == 200, edited.text
    assert deleted.status_code == 200, deleted.text
    assert await create_db_pool.fetchval("SELECT count(*) FROM others WHERE listing_id = $1", listing_id) == 0


# ---------- offer_type ----------

@pytest.mark.parametrize("offer_type", ["swap", "free", "swap_or_free"])
async def test_items_can_be_offered_for_swap_or_free(create_db_pool, offer_type):
    owner = await add_user(create_db_pool)
    listing_id = await created_id(owner, {**CLOTHES, "offerType": offer_type})

    saved = await create_db_pool.fetchval("SELECT offer_type FROM clothes WHERE listing_id = $1", listing_id)
    async with client() as c:
        detail = (await c.get(f"/api/listings/clothes/{listing_id}")).json()

    assert saved == offer_type
    assert detail["offerType"] == offer_type


async def test_offer_type_defaults_to_swap(create_db_pool):
    listing_id = await created_id(await add_user(create_db_pool), CLOTHES)
    assert await create_db_pool.fetchval("SELECT offer_type FROM clothes WHERE listing_id = $1", listing_id) == "swap"


async def test_an_unknown_offer_type_is_rejected_before_any_upload(create_db_pool):
    owner = await add_user(create_db_pool)
    response, upload = await create(owner, {**CLOTHES, "offerType": "cheap"})

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["offerType"]  # the name the frontend sends
    upload.assert_not_called()


async def test_offer_type_can_be_changed_and_an_edit_without_it_keeps_it(create_db_pool):
    owner = await add_user(create_db_pool)
    listing_id = await created_id(owner, {**CLOTHES, "offerType": "swap"})
    app.dependency_overrides[extract_firebase_user_uid] = lambda: owner

    async def edit(fields):
        async with client() as c:
            response = await c.patch(
                f"/api/listings/clothes/{listing_id}",
                data={"listing": json.dumps({**fields, "imagesMetadata": []})},
            )
        assert response.status_code == 200, response.text
        return await create_db_pool.fetchval("SELECT offer_type FROM clothes WHERE listing_id = $1", listing_id)

    assert await edit({"offerType": "free"}) == "free"
    assert await edit({"title": "Red winter jacket, size M"}) == "free"  # not reset to "swap"


async def test_homes_cannot_be_free(create_db_pool):
    owner = await add_user(create_db_pool)
    listing_id = await created_id(owner, {**HOME, "offerType": "free"})

    columns = {
        row["column_name"]
        for row in await create_db_pool.fetch(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'homes'"
        )
    }
    async with client() as c:
        detail = (await c.get(f"/api/listings/homes/{listing_id}")).json()

    assert "homes" not in OFFER_TYPE_CATEGORIES
    assert "offer_type" not in columns  # the field is ignored, homes have no such column
    assert "offerType" not in detail


@pytest.mark.parametrize("table", OFFER_TYPE_CATEGORIES)
async def test_the_database_itself_refuses_unknown_offer_types(create_db_pool, table):
    """Even code that skips the API can't store a value outside the fixed list."""
    owner = await add_user(create_db_pool)
    # A random tiny caravan length can be rounded to 0.0, which the database rejects
    overrides = {"length_meters": 6.0} if table == "caravans" else {}
    listing_id = await add_listing(create_db_pool, owner, table, num_images=0, **overrides)

    with pytest.raises(asyncpg.CheckViolationError):
        await create_db_pool.execute(f"UPDATE {table} SET offer_type = 'cheap' WHERE listing_id = $1", listing_id)
