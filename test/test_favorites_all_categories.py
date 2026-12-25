"""
Favorites used to work for homes only: the table had a foreign key to homes, so liking a
book, caravan or clothes listing failed with a 500. Now every category can be liked.
"""
from test.factories import add_listing, add_user
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from app.constants import LISTING_CATEGORIES
from app.main import app
from app.middleware.auth import extract_firebase_user_uid

# A random tiny caravan length can be rounded to 0.0 by the database, which rejects it
SAFE_OVERRIDES = {"caravans": {"length_meters": 6.0}}


@pytest.fixture(autouse=True)
def no_rate_limit():
    app.state.limiter.enabled = False
    yield
    app.dependency_overrides.clear()


def login_as(uid):
    app.dependency_overrides[extract_firebase_user_uid] = lambda: uid


def client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def make_listing(pool, category):
    owner = await add_user(pool)
    return await add_listing(pool, owner, category, num_images=0, **SAFE_OVERRIDES.get(category, {}))


@pytest.mark.parametrize("category", LISTING_CATEGORIES)
async def test_every_category_can_be_liked_and_listed(create_db_pool, category):
    listing_id = await make_listing(create_db_pool, category)
    fan = await add_user(create_db_pool)
    login_as(fan)

    async with client() as c:
        added = await c.post("/api/favorites", json={"listing_id": listing_id})
        listed = await c.get("/api/favorites")

    assert added.status_code == 200, added.text
    saved = await create_db_pool.fetchval(
        "SELECT category FROM favorites WHERE owner_firebase_uid = $1 AND listing_id = $2",
        fan, listing_id,
    )
    assert saved == category  # the backend found the category itself
    assert listed.status_code == 200, listed.text
    assert [(f["listing_id"], f["category"]) for f in listed.json()] == [(listing_id, category)]


async def test_favorites_of_several_categories_come_back_newest_first(create_db_pool):
    fan = await add_user(create_db_pool)
    ids = [await make_listing(create_db_pool, c) for c in ("books", "homes", "clothes")]
    login_as(fan)

    async with client() as c:
        for listing_id in ids:
            assert (await c.post("/api/favorites", json={"listing_id": listing_id})).status_code == 200
        listed = (await c.get("/api/favorites")).json()

    assert [f["listing_id"] for f in listed] == list(reversed(ids))


async def test_liking_twice_keeps_one_favorite(create_db_pool):
    listing_id = await make_listing(create_db_pool, "clothes")
    fan = await add_user(create_db_pool)
    login_as(fan)

    async with client() as c:
        await c.post("/api/favorites", json={"listing_id": listing_id})
        again = await c.post("/api/favorites", json={"listing_id": listing_id})

    assert again.status_code == 200
    count = await create_db_pool.fetchval(
        "SELECT count(*) FROM favorites WHERE owner_firebase_uid = $1", fan
    )
    assert count == 1


@pytest.mark.parametrize("category", LISTING_CATEGORIES)
async def test_you_cannot_favorite_your_own_listing(create_db_pool, category):
    owner = await add_user(create_db_pool)
    listing_id = await add_listing(create_db_pool, owner, category, num_images=0, **SAFE_OVERRIDES.get(category, {}))
    login_as(owner)

    async with client() as c:
        response = await c.post("/api/favorites", json={"listing_id": listing_id})

    assert response.status_code == 400
    assert response.json()["detail"] == "You can't favorite your own listing"
    assert await create_db_pool.fetchval(
        "SELECT COUNT(*) FROM favorites WHERE owner_firebase_uid = $1", owner
    ) == 0


async def test_unknown_listing_is_404_not_500(create_db_pool):
    login_as(await add_user(create_db_pool))
    async with client() as c:
        response = await c.post("/api/favorites", json={"listing_id": str(uuid4())})
    assert response.status_code == 404


async def test_invalid_listing_id_is_400(create_db_pool):
    login_as(await add_user(create_db_pool))
    async with client() as c:
        liked = await c.post("/api/favorites", json={"listing_id": "not-a-uuid"})
        unliked = await c.delete("/api/favorites/not-a-uuid")
    assert liked.status_code == 400
    assert unliked.status_code == 400


async def test_unliking_removes_it(create_db_pool):
    listing_id = await make_listing(create_db_pool, "books")
    fan = await add_user(create_db_pool)
    login_as(fan)

    async with client() as c:
        await c.post("/api/favorites", json={"listing_id": listing_id})
        removed = await c.delete(f"/api/favorites/{listing_id}")
        listed = (await c.get("/api/favorites")).json()

    assert removed.status_code == 200
    assert listed == []


async def test_deleting_a_listing_removes_its_favorites(create_db_pool):
    owner = await add_user(create_db_pool)
    listing_id = await add_listing(create_db_pool, owner, "clothes", num_images=0)
    fan = await add_user(create_db_pool)
    login_as(fan)
    async with client() as c:
        await c.post("/api/favorites", json={"listing_id": listing_id})

    login_as(owner)
    async with client() as c:
        deleted = await c.delete(f"/api/listings/clothes/{listing_id}")

    assert deleted.status_code == 200, deleted.text
    left = await create_db_pool.fetchval("SELECT count(*) FROM favorites WHERE listing_id = $1", listing_id)
    assert left == 0
