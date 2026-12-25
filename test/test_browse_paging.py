"""Browse filters, sorts and counts on the server, so the site only loads the page it shows.

Each test limits the results to its own listings with `ids`, since other tests share the database.
"""

from test.factories import add_listing, add_user

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app


@pytest.fixture(autouse=True)
def rate_limiter_off():
    app.state.limiter.enabled = False
    yield


async def browse(**params):
    query = []
    for key, value in params.items():
        for v in value if isinstance(value, list) else [value]:
            query.append((key, str(v)))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        return await c.get("/api/browse", params=query)


async def add(pool, owner, category, photo=True, **fields):
    """A listing, with one photo row unless photo=False (no upload to real storage)."""
    listing_id = await add_listing(pool, owner, category, num_images=0, **fields)
    if photo:
        await pool.execute(
            """INSERT INTO images (owner_firebase_uid, listing_id, category, public_url, cdn_url, is_hero, sort_order)
               VALUES ($1, $2, $3, $4, $4, TRUE, 0)""",
            owner,
            listing_id,
            category,
            f"https://storage.test/{listing_id}.jpg",
        )
    return listing_id


async def ids_of(response):
    assert response.status_code == 200, response.text
    return [listing["listingId"] for listing in response.json()["listings"]]


async def set_created(pool, category, listing_id, days_ago):
    await pool.execute(
        f"UPDATE {category} SET created_at = now() - make_interval(days => $2) WHERE listing_id = $1",
        listing_id,
        days_ago,
    )


async def test_offer_filter_counts_free_or_swap_in_both(create_db_pool):
    owner = await add_user(create_db_pool)
    swap = await add(create_db_pool, owner, "books", offer_type="swap")
    free = await add(create_db_pool, owner, "clothes", offer_type="free")
    both = await add(create_db_pool, owner, "others", offer_type="swap_or_free")
    mine = [swap, free, both]

    everything = await browse(ids=mine)
    swaps = await browse(ids=mine, offer="swap")
    frees = await browse(ids=mine, offer="free")

    assert set(await ids_of(everything)) == {swap, free, both}
    assert set(await ids_of(swaps)) == {swap, both}
    assert set(await ids_of(frees)) == {free, both}
    assert swaps.json()["pagination"]["total_items"] == 2
    assert frees.json()["pagination"]["total_items"] == 2


@pytest.mark.site_categories
async def test_all_means_the_live_categories_only(create_db_pool):
    owner = await add_user(create_db_pool)
    book = await add(create_db_pool, owner, "books")
    home = await add(create_db_pool, owner, "homes")
    caravan = await add(create_db_pool, owner, "caravans")

    everything = await browse(ids=[book, home, caravan])
    homes = await browse(ids=[book, home, caravan], category="homes")

    assert await ids_of(everything) == [book]
    assert everything.json()["pagination"]["total_items"] == 1
    assert homes.status_code == 400  # homes aren't open yet


async def test_the_count_matches_what_is_shown(create_db_pool):
    # No photo, paused or from a banned owner: never shown, so not counted
    owner = await add_user(create_db_pool)
    banned = await add_user(create_db_pool, is_banned=True)
    shown = await add(create_db_pool, owner, "books")
    no_photo = await add(create_db_pool, owner, "books", photo=False)
    paused = await add(create_db_pool, owner, "books", status="paused")
    from_banned = await add(create_db_pool, banned, "books")

    response = await browse(ids=[shown, no_photo, paused, from_banned])

    assert await ids_of(response) == [shown]
    assert response.json()["pagination"]["total_items"] == 1


async def test_newest_sort_and_pages_fit_together(create_db_pool):
    owner = await add_user(create_db_pool)
    listings = []
    for days_ago in [5, 1, 3, 2, 4]:
        listing = await add(create_db_pool, owner, "others")
        await set_created(create_db_pool, "others", listing, days_ago)
        listings.append((days_ago, listing))
    newest_first = [listing for _, listing in sorted(listings)]
    mine = [listing for _, listing in listings]

    page1 = await browse(ids=mine, sort="newest", page_size=2, page=1)
    page2 = await browse(ids=mine, sort="newest", page_size=2, page=2)
    page3 = await browse(ids=mine, sort="newest", page_size=2, page=3)

    assert await ids_of(page1) + await ids_of(page2) + await ids_of(page3) == newest_first
    assert page1.json()["pagination"] | {"page": None} == {
        "page": None,
        "page_size": 2,
        "total_items": 5,
        "total_pages": 3,
        "has_next": True,
        "has_previous": False,
    }
    assert page3.json()["pagination"]["has_next"] is False


async def test_equal_dates_still_page_without_repeats(create_db_pool):
    owner = await add_user(create_db_pool)
    mine = [await add(create_db_pool, owner, "books") for _ in range(6)]
    for listing in mine:
        await set_created(create_db_pool, "books", listing, 1)  # all the same moment

    seen = []
    for page in (1, 2, 3):
        seen += await ids_of(await browse(ids=mine, sort="newest", page_size=2, page=page))

    assert sorted(seen) == sorted(mine)


async def test_featured_puts_the_users_city_then_country_first(create_db_pool):
    owner = await add_user(create_db_pool)
    far = await add(create_db_pool, owner, "books", city="Lisbon", country="PT")
    same_country = await add(create_db_pool, owner, "books", city="Graz", country="AT")
    same_city = await add(create_db_pool, owner, "books", city="Vienna", country="AT")
    await set_created(create_db_pool, "books", far, 0)  # newest, but furthest away
    await set_created(create_db_pool, "books", same_country, 1)
    await set_created(create_db_pool, "books", same_city, 2)

    response = await browse(ids=[far, same_country, same_city], user_city="vienna", user_country="AT")

    assert await ids_of(response) == [same_city, same_country, far]


async def test_guests_sort_puts_the_biggest_first(create_db_pool):
    owner = await add_user(create_db_pool)
    small = await add(create_db_pool, owner, "homes", max_guests=2)
    big = await add(create_db_pool, owner, "homes", max_guests=8)

    response = await browse(ids=[small, big], category="homes", sort="guests")

    assert await ids_of(response) == [big, small]


async def test_unknown_ids_give_an_empty_page(create_db_pool):
    response = await browse(ids="00000000-0000-0000-0000-000000000000")

    assert await ids_of(response) == []
    assert response.json()["pagination"]["total_items"] == 0


@pytest.mark.parametrize(
    "params",
    [
        {"offer": "bogus"},
        {"sort": "cheapest"},
        {"ids": "not-a-uuid"},
        {"ids": ["00000000-0000-0000-0000-000000000000"] * 201},
    ],
)
async def test_bad_options_are_refused(params):
    response = await browse(**params)

    assert response.status_code == 422
