"""
The search box: one search over books, clothes, caravans and others, by words in the title,
details and description, tolerant of small typos. Only available listings with a photo from
owners who aren't banned, and never private fields.
"""
from test.factories import add_listing, add_user
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app

OVERRIDES = {"caravans": {"length_meters": 6.0}}


@pytest.fixture(autouse=True)
def setup():
    app.state.limiter.enabled = False
    yield


def word():
    """A made-up word no other test listing contains, so results can be counted exactly."""
    return "zq" + uuid4().hex[:8]


async def listing(pool, owner, category, with_photo=True, **fields):
    listing_id = await add_listing(pool, owner, category, num_images=0, **{**OVERRIDES.get(category, {}), **fields})
    if with_photo:
        path = f"{category}/{listing_id}.jpg"
        await pool.execute(
            "INSERT INTO images (owner_firebase_uid, listing_id, category, public_url, cdn_url, is_hero, sort_order)"
            " VALUES ($1, $2, $3, $4, $5, TRUE, 0)",
            owner, listing_id, category,
            f"https://storage.googleapis.com/swapwithus-listing-images/{path}", f"https://cdn.swapwithus.com/{path}",
        )
    return listing_id


async def search(**params):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.get("/api/search", params=params)


async def found(**params):
    response = await search(**params)
    assert response.status_code == 200, response.text
    return {item["listingId"]: item for item in response.json()["listings"]}


async def test_one_word_finds_listings_in_every_category(create_db_pool):
    owner = await add_user(create_db_pool)
    w = word()
    ids = {
        await listing(create_db_pool, owner, "clothes", title=f"{w} hoodie"),
        await listing(create_db_pool, owner, "books", title=f"The {w} book"),
        await listing(create_db_pool, owner, "caravans", title=f"{w} campervan"),
        await listing(create_db_pool, owner, "others", title=f"{w} headphones"),
    }

    results = await found(q=w)
    assert set(results) == ids
    assert {item["category"] for item in results.values()} == {"clothes", "books", "caravans", "others"}


async def test_details_and_description_are_searched(create_db_pool):
    owner = await add_user(create_db_pool)
    brand, described = word(), word()
    by_brand = await listing(create_db_pool, owner, "clothes", brand=brand)
    by_description = await listing(create_db_pool, owner, "others", description=f"Barely used, {described} inside")

    assert set(await found(q=brand)) == {by_brand}
    assert set(await found(q=described)) == {by_description}


async def test_fit_oversized_is_found_and_plural_matches(create_db_pool):
    owner = await add_user(create_db_pool)
    w = word()
    hoodie = await listing(create_db_pool, owner, "clothes", title=f"{w} hoodies", fit="oversized")

    # The fit field is searched, and "hoodie" finds "hoodies"
    assert hoodie in await found(q=f"oversized {w}")
    assert hoodie in await found(q=f"{w} hoodie")


async def test_small_typo_still_matches(create_db_pool):
    owner = await add_user(create_db_pool)
    hoodie = await listing(create_db_pool, owner, "clothes", title="Blue oversized hoodie")

    assert hoodie in await found(q="oversised")
    assert hoodie in await found(q="hodie")


async def test_category_filter(create_db_pool):
    owner = await add_user(create_db_pool)
    w = word()
    book = await listing(create_db_pool, owner, "books", title=f"{w} novel")
    await listing(create_db_pool, owner, "clothes", title=f"{w} jacket")

    assert set(await found(q=w, category="books")) == {book}


async def test_hidden_listings_are_not_found(create_db_pool):
    owner = await add_user(create_db_pool)
    w = word()
    shown = await listing(create_db_pool, owner, "clothes", title=f"{w} shown")
    await listing(create_db_pool, owner, "clothes", title=f"{w} paused", status="paused")
    swapped = await listing(create_db_pool, owner, "clothes", title=f"{w} swapped")
    await create_db_pool.execute("UPDATE clothes SET status = 'swapped' WHERE listing_id = $1", swapped)
    await listing(create_db_pool, owner, "books", title=f"{w} no photo", with_photo=False)

    banned = await add_user(create_db_pool)
    await listing(create_db_pool, banned, "others", title=f"{w} from banned owner")
    await create_db_pool.execute("UPDATE users SET is_banned = TRUE WHERE owner_firebase_uid = $1", banned)

    assert set(await found(q=w)) == {shown}


async def test_homes_are_not_searched(create_db_pool):
    owner = await add_user(create_db_pool)
    w = word()
    await listing(create_db_pool, owner, "homes", title=f"{w} apartment")

    assert await found(q=w) == {}
    assert (await search(q=w, category="homes")).status_code == 400


async def test_private_fields_are_not_returned(create_db_pool):
    owner = await add_user(create_db_pool)
    w = word()
    listing_id = await listing(create_db_pool, owner, "caravans", title=f"{w} van")

    item = (await found(q=w))[listing_id]
    assert not {"email", "name", "profileImage", "profile_image"} & set(item)
    assert "searchVector" not in item and "search_vector" not in item


async def test_best_match_first_and_pagination(create_db_pool):
    owner = await add_user(create_db_pool)
    w = word()
    in_description = await listing(create_db_pool, owner, "others", title="Old lamp", description=f"works, {w}")
    in_title = await listing(create_db_pool, owner, "others", title=f"{w} lamp")

    response = await search(q=w, page_size=1)
    data = response.json()
    assert [item["listingId"] for item in data["listings"]] == [in_title]
    assert data["pagination"] == {
        "page": 1, "page_size": 1, "total_items": 2, "total_pages": 2, "has_next": True, "has_previous": False,
    }
    second = await search(q=w, page_size=1, page=2)
    assert [item["listingId"] for item in second.json()["listings"]] == [in_description]


async def test_bad_input_is_rejected(create_db_pool):
    assert (await search(q="a")).status_code == 422
    assert (await search(q="   ")).status_code == 422
    assert (await search(q="x" * 101)).status_code == 422
    assert (await search()).status_code == 422
    # Search operators and quotes are plain text, never SQL
    assert (await search(q="'; DROP TABLE clothes; --")).status_code == 200
    assert (await search(q='"oversized hoodie" -red or')).status_code == 200
