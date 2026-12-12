"""
A paused listing is hidden from everyone except its owner, also through a direct link.
"""
import json
from test.factories import add_listing, add_user
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.middleware.auth import extract_firebase_user_uid, get_optional_firebase_uid


@pytest.fixture(autouse=True)
def setup():
    app.state.limiter.enabled = False
    with patch("app.services.listing_privacy._accepted_conversations", return_value=[]):
        yield
    app.dependency_overrides.clear()


async def call(method, path, uid=None, **kwargs):
    overrides = {extract_firebase_user_uid: lambda: uid, get_optional_firebase_uid: lambda: uid} if uid else {}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with patch.dict(app.dependency_overrides, overrides):
            return await client.request(method.upper(), path, **kwargs)


async def set_status(owner, category, listing_id, status):
    response = await call("patch", f"/api/listings/{category}/{listing_id}", owner,
                          data={"listing": json.dumps({"status": status, "imagesMetadata": []})})
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("category", ["books", "clothes", "others"])
async def test_a_paused_listing_is_only_visible_to_its_owner(create_db_pool, category):
    owner, stranger = await add_user(create_db_pool), await add_user(create_db_pool)
    listing_id = await add_listing(create_db_pool, owner, category, num_images=0)
    photo = f"{category}/{listing_id}.jpg"
    await create_db_pool.execute(
        "INSERT INTO images (owner_firebase_uid, listing_id, category, public_url, cdn_url, is_hero, sort_order)"
        " VALUES ($1, $2, $3, $4, $5, TRUE, 0)",
        owner, listing_id, category,
        f"https://storage.googleapis.com/swapwithus-listing-images/{photo}", f"https://cdn.swapwithus.com/{photo}",
    )
    path = f"/api/listings/{category}/{listing_id}"

    await set_status(owner, category, listing_id, "paused")

    assert (await call("get", path, stranger)).status_code == 404
    assert (await call("get", path)).status_code == 404  # logged out
    owner_view = await call("get", path, owner)
    assert owner_view.status_code == 200
    assert owner_view.json()["status"] == "paused"
    assert len(owner_view.json()["images"]) == 1  # pausing keeps the photo

    await set_status(owner, category, listing_id, "published")

    assert (await call("get", path, stranger)).status_code == 200
    assert (await call("get", path)).status_code == 200
