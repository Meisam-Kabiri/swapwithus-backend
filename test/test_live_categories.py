"""
Homes and caravans aren't open yet (LIVE_CATEGORIES in app/constants.py). These tests run with the
site's real categories (marker `site_categories`): a caravan can't be created, edited, viewed,
searched, browsed, favorited or asked for, and is left out of My Listings and profiles. Its owner can
still delete it. A book (open) works as before.
"""
import json
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.middleware.auth import FirebaseUser, extract_firebase_user_uid, get_firebase_user
from test.factories import add_listing, add_user

pytestmark = pytest.mark.site_categories
NOT_OPEN = "This category isn't open yet"


@pytest.fixture(autouse=True)
def setup():
    app.state.limiter.enabled = False
    yield
    app.dependency_overrides.clear()


def login_as(uid):
    app.dependency_overrides[extract_firebase_user_uid] = lambda: uid


def client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.fixture
async def owner_with_caravan_and_book(create_db_pool):
    owner = await add_user(create_db_pool)
    word = "zq" + uuid4().hex[:8]
    caravan = await add_listing(create_db_pool, owner, "caravans", num_images=0, length_meters=6.0, title=f"{word} van")
    book = await add_listing(create_db_pool, owner, "books", num_images=0, title=f"{word} book")
    for category, listing_id in (("caravans", caravan), ("books", book)):  # search and browse need a photo
        path = f"{category}/{listing_id}.jpg"
        await create_db_pool.execute(
            "INSERT INTO images (owner_firebase_uid, listing_id, category, public_url, cdn_url, is_hero, sort_order)"
            " VALUES ($1, $2, $3, $4, $5, TRUE, 0)",
            owner, listing_id, category,
            f"https://storage.googleapis.com/swapwithus-listing-images/{path}", f"https://cdn.swapwithus.com/{path}",
        )
    return owner, caravan, book, word


async def test_search_leaves_out_caravans(owner_with_caravan_and_book):
    _, _, book, word = owner_with_caravan_and_book
    async with client() as c:
        everything = await c.get("/api/search", params={"q": word})
        caravans_only = await c.get("/api/search", params={"q": word, "category": "caravans"})

    assert everything.status_code == 200, everything.text
    assert [item["listingId"] for item in everything.json()["listings"]] == [book]
    assert everything.json()["pagination"]["total_items"] == 1  # the count leaves it out too
    assert caravans_only.status_code == 400
    assert caravans_only.json()["detail"] == NOT_OPEN


async def test_browse_leaves_out_caravans(owner_with_caravan_and_book):
    _, caravan, _, _ = owner_with_caravan_and_book
    async with client() as c:
        everything = await c.get("/api/browse", params={"page_size": 100})
        caravans_only = await c.get("/api/browse", params={"category": "caravans"})

    assert everything.status_code == 200, everything.text
    assert caravan not in json.dumps(everything.json())
    assert caravans_only.status_code == 400


async def test_a_caravan_page_is_not_found_but_a_book_page_is(owner_with_caravan_and_book):
    _, caravan, book, _ = owner_with_caravan_and_book
    async with client() as c:
        caravan_page = await c.get(f"/api/listings/caravans/{caravan}")
        book_page = await c.get(f"/api/listings/books/{book}")

    assert caravan_page.status_code == 404
    assert book_page.status_code == 200, book_page.text


async def test_my_listings_and_my_profile_leave_out_caravans(owner_with_caravan_and_book):
    owner, caravan, book, _ = owner_with_caravan_and_book
    login_as(owner)
    async with client() as c:
        mine = await c.get("/api/listings/me")
        profile = await c.get(f"/api/users/{owner}/listings")

    assert mine.status_code == 200, mine.text
    assert mine.json()["caravans"] == [] and mine.json()["homes"] == []
    assert [item["listingId"] for item in mine.json()["books"]] == [book]
    assert profile.status_code == 200, profile.text
    assert caravan not in json.dumps(profile.json()) and book in json.dumps(profile.json())


async def test_a_caravan_cannot_be_created_or_edited(create_db_pool, owner_with_caravan_and_book):
    owner, caravan, _, _ = owner_with_caravan_and_book
    app.dependency_overrides[get_firebase_user] = lambda: FirebaseUser(uid=owner, email="a@b.test", email_verified=True)
    login_as(owner)
    async with client() as c:
        created = await c.post(
            "/api/listings",
            data={"listing": json.dumps({"category": "caravans", "title": "New van"})},
            files={"images": ("a.jpg", b"x", "image/jpeg")},
        )
        edited = await c.patch(
            f"/api/listings/caravans/{caravan}",
            data={"listing": json.dumps({"category": "caravans", "title": "Renamed"}), "imagesMetadata": "[]"},
        )

    assert created.status_code == 400 and created.json()["detail"] == NOT_OPEN
    assert edited.status_code == 400 and edited.json()["detail"] == NOT_OPEN
    assert await create_db_pool.fetchval("SELECT title FROM caravans WHERE listing_id = $1", caravan) != "Renamed"


async def test_the_owner_can_still_delete_a_caravan(create_db_pool, owner_with_caravan_and_book):
    owner, caravan, _, _ = owner_with_caravan_and_book
    login_as(owner)
    with patch("app.api.listings.delete_all_images_from_storage", new=AsyncMock()):
        async with client() as c:
            response = await c.delete(f"/api/listings/caravans/{caravan}")

    assert response.status_code == 200, response.text
    assert await create_db_pool.fetchval("SELECT 1 FROM caravans WHERE listing_id = $1", caravan) is None


async def test_a_caravan_cannot_be_favorited_and_old_favorites_are_hidden(create_db_pool, owner_with_caravan_and_book):
    _, caravan, book, _ = owner_with_caravan_and_book
    fan = await add_user(create_db_pool)
    await create_db_pool.execute(
        "INSERT INTO favorites (owner_firebase_uid, listing_id, category) VALUES ($1, $2, 'caravans')", fan, caravan
    )
    login_as(fan)
    async with client() as c:
        added = await c.post("/api/favorites", json={"listing_id": caravan})
        book_added = await c.post("/api/favorites", json={"listing_id": book})
        listed = await c.get("/api/favorites")

    assert added.status_code == 404
    assert book_added.status_code == 200, book_added.text
    assert [f["listing_id"] for f in listed.json()] == [book]


async def test_a_caravan_cannot_be_asked_for_or_offered(create_db_pool, owner_with_caravan_and_book):
    _, caravan, book, _ = owner_with_caravan_and_book
    asker = await add_user(create_db_pool)
    askers_book = await add_listing(create_db_pool, asker, "books", num_images=0)
    login_as(asker)
    async with client() as c:
        free_ask = await c.post("/api/swaps", json={"theirListingId": caravan, "theirListingCategory": "caravans"})
        swap_for_it = await c.post("/api/swaps", json={
            "myListingId": askers_book, "myListingCategory": "books",
            "theirListingId": caravan, "theirListingCategory": "caravans",
        })
        offer_it = await c.post("/api/swaps", json={
            "myListingId": caravan, "myListingCategory": "caravans",
            "theirListingId": book, "theirListingCategory": "books",
        })

    for response in (free_ask, swap_for_it, offer_it):
        assert response.status_code == 400 and response.json()["detail"] == NOT_OPEN
    assert await create_db_pool.fetchval(
        "SELECT COUNT(*) FROM swap_legs WHERE listing_id = $1", caravan
    ) == 0
