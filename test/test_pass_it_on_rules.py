"""
'Pass it on' (offer_type free) gives an item away for good, so it is refused when the item comes
back: a caravan (a swap is a trip) and a book on loan. Refused on create, on an edit that sends
only one of the fields (combined with what is stored), and by the database. 'Free or swap' stays
possible for both.
"""
import io
import json
from test.factories import add_listing, add_user
from unittest.mock import AsyncMock, patch

import asyncpg
import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.middleware.auth import FirebaseUser, extract_firebase_user_uid, get_firebase_user

JPEG = b"\xff\xd8\xff\xe0" + b"rest of a photo"
PHOTO = [{"tag": "cover", "caption": "", "isHero": True, "sortOrder": 0}]

NEW_BOOK = {
    "category": "books", "title": "Siddhartha", "author": "Hermann Hesse", "language": "de",
    "format": "paperback", "city": "Zurich", "country": "Switzerland",
    "exchangeMethod": "pickup_only", "imagesMetadata": PHOTO,
}
NEW_CARAVAN = {
    "category": "caravans", "title": "Hobby De Luxe 460", "vehicleType": "caravan", "maxGuests": 4,
    "city": "Oslo", "country": "Norway", "exchangeMethod": "pickup_only", "imagesMetadata": PHOTO,
}
# A random tiny caravan length can be rounded to 0.0, which the database rejects
CARAVAN = {"length_meters": 6.0}


@pytest.fixture(autouse=True)
def setup():
    app.state.limiter.enabled = False
    with patch("app.api.listings.upload_photo_to_storage", new=AsyncMock(return_value="https://storage.googleapis.com/b/x/x.jpg")):
        yield
    app.dependency_overrides.clear()


async def send(method, path, uid, listing, with_photo=False):
    overrides = {
        extract_firebase_user_uid: lambda: uid,
        get_firebase_user: lambda: FirebaseUser(uid, f"{uid}@example.com", True),
    }
    files = [("images", ("photo.jpg", io.BytesIO(JPEG), "image/jpeg"))] if with_photo else None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with patch.dict(app.dependency_overrides, overrides):
            return await client.request(method, path, data={"listing": json.dumps(listing)}, files=files)


# ---------- books: 'Pass it on' can't be a loan ----------

async def stored_book(pool, listing_id):
    row = await pool.fetchrow("SELECT offer_type, exchange_mode FROM books WHERE listing_id = $1", listing_id)
    return row["offer_type"], row["exchange_mode"]


@pytest.mark.parametrize("offer_type,exchange_mode,expected", [
    ("free", "loan", 422),           # 'Pass it on' gives it away: can't be lent
    ("free", "permanent", 200),
    ("swap_or_free", "loan", 200),   # a free loan is still possible this way
    ("swap", "loan", 200),
])
async def test_creating_a_book(create_db_pool, offer_type, exchange_mode, expected):
    owner = await add_user(create_db_pool)
    book = {**NEW_BOOK, "offerType": offer_type, "exchangeMode": exchange_mode}
    response = await send("POST", "/api/listings", owner, book, with_photo=True)
    assert response.status_code == expected, response.text


@pytest.mark.parametrize("start,edit", [
    (("swap", "loan"), {"offerType": "free"}),                          # only the offer sent
    (("free", "permanent"), {"exchangeMode": "loan"}),                  # only the mode sent
    (("swap", "permanent"), {"offerType": "free", "exchangeMode": "loan"}),
])
async def test_editing_a_book_into_pass_it_on_loan_is_refused(create_db_pool, start, edit):
    owner = await add_user(create_db_pool)
    listing_id = await add_listing(
        create_db_pool, owner, "books", num_images=0, offer_type=start[0], exchange_mode=start[1]
    )

    response = await send("PATCH", f"/api/listings/books/{listing_id}", owner, edit)

    assert response.status_code == 422, response.text
    assert await stored_book(create_db_pool, listing_id) == start


async def test_editing_a_free_loan_book_into_a_gift_works(create_db_pool):
    owner = await add_user(create_db_pool)
    listing_id = await add_listing(
        create_db_pool, owner, "books", num_images=0, offer_type="swap_or_free", exchange_mode="loan"
    )

    response = await send("PATCH", f"/api/listings/books/{listing_id}", owner,
                          {"offerType": "free", "exchangeMode": "permanent"})

    assert response.status_code == 200, response.text
    assert await stored_book(create_db_pool, listing_id) == ("free", "permanent")


async def test_the_database_refuses_a_pass_it_on_loan_book(create_db_pool):
    owner = await add_user(create_db_pool)
    listing_id = await add_listing(
        create_db_pool, owner, "books", num_images=0, offer_type="free", exchange_mode="permanent"
    )
    with pytest.raises(asyncpg.CheckViolationError):
        await create_db_pool.execute("UPDATE books SET exchange_mode = 'loan' WHERE listing_id = $1", listing_id)


# ---------- caravans: never 'Pass it on' ----------

@pytest.mark.parametrize("offer_type,expected", [("free", 422), ("swap_or_free", 200), ("swap", 200)])
async def test_creating_a_caravan(create_db_pool, offer_type, expected):
    owner = await add_user(create_db_pool)
    caravan = {**NEW_CARAVAN, "offerType": offer_type}
    response = await send("POST", "/api/listings", owner, caravan, with_photo=True)
    assert response.status_code == expected, response.text


@pytest.mark.parametrize("edit,expected", [({"offerType": "free"}, 422), ({"offerType": "swap_or_free"}, 200)])
async def test_editing_a_caravan_offer(create_db_pool, edit, expected):
    owner = await add_user(create_db_pool)
    listing_id = await add_listing(create_db_pool, owner, "caravans", num_images=0, offer_type="swap", **CARAVAN)

    response = await send("PATCH", f"/api/listings/caravans/{listing_id}", owner, edit)

    assert response.status_code == expected, response.text
    stored = await create_db_pool.fetchval("SELECT offer_type FROM caravans WHERE listing_id = $1", listing_id)
    assert stored == ("swap" if expected == 422 else edit["offerType"])


async def test_the_database_refuses_a_pass_it_on_caravan(create_db_pool):
    owner = await add_user(create_db_pool)
    listing_id = await add_listing(create_db_pool, owner, "caravans", num_images=0, offer_type="swap", **CARAVAN)
    with pytest.raises(asyncpg.CheckViolationError):
        await create_db_pool.execute("UPDATE caravans SET offer_type = 'free' WHERE listing_id = $1", listing_id)
