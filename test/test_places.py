"""
A listing's place is a real city in its country. The country is saved as its code ("CH"); a name
("Switzerland") is still accepted while the frontend switches. The city is saved with its
GeoNames spelling, so "zurich", "Zuerich" and "Zürich" are one city, and "My house" or a Paris in
Germany is refused. An edit is checked only when it changes the place.
"""
import io
import json
from test.factories import add_listing, add_user
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.middleware.auth import FirebaseUser, extract_firebase_user_uid, get_firebase_user
from app.services.places import city_name, country_code, suggest_cities

JPEG = b"\xff\xd8\xff\xe0" + b"rest of a photo"
PHOTO = [{"tag": "cover", "caption": "", "isHero": True, "sortOrder": 0}]

NEW_BOOK = {
    "category": "books", "title": "Siddhartha", "author": "Hermann Hesse", "language": "de",
    "format": "paperback", "exchangeMethod": "pickup_only", "imagesMetadata": PHOTO,
    "offerType": "swap", "exchangeMode": "permanent",
    "offerType": "swap", "exchangeMode": "permanent",
}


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


async def stored_place(pool, table, listing_id):
    row = await pool.fetchrow(f"SELECT country, city FROM {table} WHERE listing_id = $1", listing_id)
    return row["country"], row["city"]


# ---------- the lookup itself ----------

@pytest.mark.parametrize("code,typed,expected", [
    ("CH", "Zürich", "Zürich"),
    ("CH", "zurich", "Zürich"),            # no accent, small letters
    ("CH", "  Zuerich ", "Zürich"),        # German way of writing ü, extra spaces
    ("AT", "Wien", "Vienna"),              # another language's name for a big city
    ("NO", "tromso", "Tromsø"),
    ("FR", "saint etienne", "Saint-Étienne"),
    ("CH", "My house", None),
    ("DE", "Paris", None),                 # a real city, but not in that country
    ("AQ", "McMurdo Station", "McMurdo Station"),  # no city list for Antarctica: kept as typed
])
def test_city_name(code, typed, expected):
    assert city_name(code, typed) == expected


@pytest.mark.parametrize("typed,expected", [
    ("CH", "CH"), ("ch", "CH"), ("Switzerland", "CH"), ("Côte d'Ivoire", "CI"),
    ("XX", None), ("Narnia", None), ("", None),
])
def test_country_code(typed, expected):
    assert country_code(typed) == expected


def test_suggestions_start_with_the_biggest_city():
    assert suggest_cities("CH", "zur")[0] == "Zürich"
    assert suggest_cities("AT", "wie")[0] == "Vienna"  # through "Wien", bigger than Wiener Neustadt
    assert len(suggest_cities("US", "san", limit=5)) == 5


def test_a_big_city_under_another_spelling_beats_a_small_town():
    # Munich matches through "München", Münchenbernsdorf (~3,000 people) through its own name
    assert suggest_cities("DE", "munchen")[:2] == ["Munich", "Münchenbernsdorf"]
    # Berlin's districts (other spelling "Berlin-Neukölln") before the village Berlstedt
    assert suggest_cities("DE", "berl", limit=4) == ["Berlin", "Berlin Köpenick", "Neukölln", "Kreuzberg"]
    # An odd other spelling of a far city doesn't push out real names
    assert suggest_cities("US", "new", limit=5) == [
        "New York City", "New South Memphis", "New Orleans", "Newark", "Newport News",
    ]
    assert suggest_cities("AT", "wien")[0] == "Vienna"  # exact match first


def test_nothing_typed_gives_the_biggest_cities():
    assert suggest_cities("FI", "", limit=3) == ["Helsinki", "Espoo", "Tampere"]
    assert suggest_cities("FI", "   ")[0] == "Helsinki"
    assert suggest_cities("AQ", "") == []  # no city list for Antarctica


# ---------- create ----------

@pytest.mark.parametrize("country,city,saved", [
    ("CH", "Zürich", ("CH", "Zürich")),
    ("Switzerland", "zurich", ("CH", "Zürich")),   # old frontend: name, any spelling
    ("AT", "Wien", ("AT", "Vienna")),
])
async def test_create_saves_code_and_correct_spelling(create_db_pool, country, city, saved):
    owner = await add_user(create_db_pool)
    response = await send("POST", "/api/listings", owner, {**NEW_BOOK, "country": country, "city": city}, with_photo=True)
    assert response.status_code == 200, response.text
    assert await stored_place(create_db_pool, "books", response.json()["id"]) == saved


@pytest.mark.parametrize("country,city", [
    ("CH", "My house"),
    ("DE", "Paris"),
    ("Narnia", "Zürich"),
])
async def test_create_refuses_an_unknown_place(create_db_pool, country, city):
    owner = await add_user(create_db_pool)
    before = await create_db_pool.fetchval("SELECT count(*) FROM books")
    response = await send("POST", "/api/listings", owner, {**NEW_BOOK, "country": country, "city": city}, with_photo=True)
    assert response.status_code == 422, response.text
    assert await create_db_pool.fetchval("SELECT count(*) FROM books") == before


# ---------- edit ----------

async def test_edit_city_only_is_checked_in_the_stored_country(create_db_pool):
    owner = await add_user(create_db_pool)
    listing_id = await add_listing(create_db_pool, owner, "books", num_images=0, country="FR", city="Paris")

    response = await send("PATCH", f"/api/listings/books/{listing_id}", owner, {"city": "lyon"})
    assert response.status_code == 200, response.text
    assert await stored_place(create_db_pool, "books", listing_id) == ("FR", "Lyon")

    # Zürich isn't in France
    response = await send("PATCH", f"/api/listings/books/{listing_id}", owner, {"city": "Zürich"})
    assert response.status_code == 422, response.text
    assert await stored_place(create_db_pool, "books", listing_id) == ("FR", "Lyon")


async def test_edit_country_only_needs_the_stored_city_to_be_there(create_db_pool):
    owner = await add_user(create_db_pool)
    listing_id = await add_listing(create_db_pool, owner, "books", num_images=0, country="FR", city="Paris")

    # There's no Paris in Switzerland
    response = await send("PATCH", f"/api/listings/books/{listing_id}", owner, {"country": "CH"})
    assert response.status_code == 422, response.text

    response = await send("PATCH", f"/api/listings/books/{listing_id}", owner, {"country": "CH", "city": "Bern"})
    assert response.status_code == 200, response.text
    assert await stored_place(create_db_pool, "books", listing_id) == ("CH", "Bern")


async def test_old_listing_with_a_made_up_city_can_still_be_edited(create_db_pool):
    """Listings from before the check keep working as long as the edit leaves the place alone."""
    owner = await add_user(create_db_pool)
    listing_id = await add_listing(create_db_pool, owner, "books", num_images=0, country="Finland", city="My house")

    response = await send("PATCH", f"/api/listings/books/{listing_id}", owner, {"title": "New title"})
    assert response.status_code == 200, response.text
    assert await stored_place(create_db_pool, "books", listing_id) == ("Finland", "My house")


async def test_home_can_be_in_a_city_with_a_long_name(create_db_pool):
    """Homes held only 50 characters of city; some real names are longer."""
    owner = await add_user(create_db_pool)
    long_city = "Erlenbach / rechts des Dorfbachs oberhalb Bahnlinie"  # 51 characters
    listing_id = await add_listing(create_db_pool, owner, "homes", num_images=0, country="CH", city=long_city)
    response = await send("PATCH", f"/api/listings/homes/{listing_id}", owner, {"city": long_city.lower()})
    assert response.status_code == 200, response.text
    assert await stored_place(create_db_pool, "homes", listing_id) == ("CH", long_city)


# ---------- suggestions endpoint ----------

async def test_city_suggestions_endpoint():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        found = await client.get("/api/places/cities", params={"country": "CH", "q": "zur", "limit": 3})
        unknown = await client.get("/api/places/cities", params={"country": "Narnia", "q": "zur"})
        nothing_typed = await client.get("/api/places/cities", params={"country": "FI"})
    assert found.status_code == 200
    assert found.json()["cities"][0] == "Zürich"
    assert len(found.json()["cities"]) == 3
    assert unknown.status_code == 422
    assert nothing_typed.status_code == 200
    assert nothing_typed.json()["cities"][0] == "Helsinki"
