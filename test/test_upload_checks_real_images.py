"""
Listing photos must really be JPEG or PNG files. The content type comes from the browser and can
say anything, so a text or HTML file labelled image/jpeg must still be refused, on create and edit.
"""
import io
import json
from test.factories import add_listing, add_user
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.middleware.auth import FirebaseUser, extract_firebase_user_uid, get_firebase_user

JPEG = b"\xff\xd8\xff\xe0" + b"rest of a photo"
PNG = b"\x89PNG\r\n\x1a\n" + b"rest of a photo"
HTML = b"<html><script>alert(1)</script></html>"

NEW_LISTING = {
    "category": "clothes", "title": "Blue jacket", "clothingCategory": "jacket", "size": "M",
    "condition": "good", "city": "Helsinki", "country": "Finland", "exchangeMethod": "pickup_only",
    "imagesMetadata": [{"tag": "front", "caption": "", "isHero": True, "sortOrder": 0}],
}


@pytest.fixture(autouse=True)
def setup():
    app.state.limiter.enabled = False
    with patch("app.api.listings.upload_photo_to_storage", new=AsyncMock(return_value="https://storage.googleapis.com/b/clothes/x.jpg")):
        yield
    app.dependency_overrides.clear()


async def send(method, path, uid, listing, content, content_type="image/jpeg"):
    overrides = {
        extract_firebase_user_uid: lambda: uid,
        get_firebase_user: lambda: FirebaseUser(uid, f"{uid}@example.com", True),
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with patch.dict(app.dependency_overrides, overrides):
            return await client.request(
                method, path,
                data={"listing": json.dumps(listing)},
                files=[("images", ("photo.jpg", io.BytesIO(content), content_type))],
            )


@pytest.mark.parametrize("content,content_type,expected", [
    (JPEG, "image/jpeg", 200),
    (PNG, "image/png", 200),
    (HTML, "image/jpeg", 400),   # not a photo, only labelled as one
    (PNG, "image/jpeg", 400),    # label doesn't match the file
    (b"", "image/jpeg", 400),    # empty file
    (HTML, "text/html", 400),
])
async def test_creating_a_listing_checks_the_photo_is_real(create_db_pool, content, content_type, expected):
    owner = await add_user(create_db_pool)
    response = await send("POST", "/api/listings", owner, NEW_LISTING, content, content_type)
    assert response.status_code == expected, response.text


@pytest.mark.parametrize("content,expected", [(JPEG, 200), (HTML, 400)])
async def test_adding_a_photo_to_a_listing_checks_it_is_real(create_db_pool, content, expected):
    owner = await add_user(create_db_pool)
    listing_id = await add_listing(create_db_pool, owner, "clothes", num_images=0)
    edit = {"imagesMetadata": [{"publicUrl": "", "isHero": False, "sortOrder": 1}]}
    response = await send("PATCH", f"/api/listings/clothes/{listing_id}", owner, edit, content)
    assert response.status_code == expected, response.text


async def test_adding_a_photo_without_a_placeholder_for_existing_ones_is_refused(create_db_pool):
    owner = await add_user(create_db_pool)
    listing_id = await add_listing(create_db_pool, owner, "clothes", num_images=0)
    existing = f"https://storage.googleapis.com/swapwithus-listing-images/clothes/{listing_id}.jpg"
    await create_db_pool.execute(
        "INSERT INTO images (owner_firebase_uid, listing_id, category, public_url, cdn_url, is_hero, sort_order)"
        " VALUES ($1, $2, 'clothes', $3, $3, TRUE, 0)",
        owner, listing_id, existing,
    )
    edit = {"imagesMetadata": [
        {"publicUrl": existing, "isHero": True, "sortOrder": 0},
        {"publicUrl": "", "isHero": False, "sortOrder": 1},
    ]}
    path = f"/api/listings/clothes/{listing_id}"
    overrides = {extract_firebase_user_uid: lambda: owner}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with patch.dict(app.dependency_overrides, overrides):
            # only the new photo's file, no placeholder for the existing one: a clear 400, not a crash
            missing = await client.patch(path, data={"listing": json.dumps(edit)},
                                         files=[("images", ("new.jpg", io.BytesIO(JPEG), "image/jpeg"))])
            # placeholder first, then the new photo: works
            lined_up = await client.patch(path, data={"listing": json.dumps(edit)}, files=[
                ("images", ("existing.placeholder.jpg", io.BytesIO(b"EXISTING"), "image/jpeg")),
                ("images", ("new.jpg", io.BytesIO(JPEG), "image/jpeg")),
            ])

    assert missing.status_code == 400, missing.text
    assert lined_up.status_code == 200, lined_up.text
    assert await create_db_pool.fetchval("SELECT count(*) FROM images WHERE listing_id = $1", listing_id) == 2
