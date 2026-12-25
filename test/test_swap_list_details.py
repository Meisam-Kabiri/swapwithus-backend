"""
What the swaps page needs to show each swap (first names, item titles and cover photos),
and swap ids that aren't real ids (for example "undefined") answering 404, not 500.
"""
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.middleware.auth import extract_firebase_user_uid
from test.factories import add_listing, add_user


@pytest.fixture(autouse=True)
def setup():
    app.state.limiter.enabled = False
    yield
    app.dependency_overrides.clear()


async def call(method, path, uid, **kwargs):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with patch.dict(app.dependency_overrides, {extract_firebase_user_uid: lambda: uid}):
            return await getattr(client, method)(path, **kwargs)


async def ask_for_dress(pool, with_photo=True):
    giver = await add_user(pool, name="Amanda Hill")
    receiver = await add_user(pool, name="Jade Journey")
    dress = await add_listing(pool, giver, "clothes", num_images=0, offer_type="free", title="Blue dress")
    if with_photo:
        for order, (hero, name) in enumerate([(False, "back.jpg"), (True, "front.jpg")]):
            await pool.execute(
                "INSERT INTO images (owner_firebase_uid, listing_id, category, public_url, cdn_url, sort_order, is_hero)"
                " VALUES ($1, $2, 'clothes', $3, $3, $4, $5)",
                giver, dress, f"https://example.com/{name}", order, hero,
            )
    response = await call("post", "/api/swaps", receiver, json={"theirListingId": dress, "theirListingCategory": "clothes"})
    assert response.status_code == 201, response.text
    return giver, receiver, dress, response.json()["chain_id"]


async def test_swaps_list_shows_first_names_title_and_cover_photo(create_db_pool):
    giver, receiver, _, _ = await ask_for_dress(create_db_pool)

    for viewer in (giver, receiver):  # both people see the same details
        response = await call("get", "/api/swaps", viewer)
        assert response.status_code == 200
        leg = response.json()["swaps"][0]["legs"][0]
        assert leg["from_name"] == "Amanda" and leg["to_name"] == "Jade"  # first names only
        assert leg["from_deleted"] is False and leg["to_deleted"] is False
        assert leg["listing_title"] == "Blue dress"
        assert leg["listing_image"] == "https://example.com/front.jpg"  # the cover photo, not the first one added


async def test_one_swap_has_the_same_details(create_db_pool):
    _, receiver, _, chain_id = await ask_for_dress(create_db_pool, with_photo=False)
    leg = (await call("get", f"/api/swaps/{chain_id}", receiver)).json()["legs"][0]
    assert leg["listing_title"] == "Blue dress"
    assert leg["listing_image"] is None  # no photo: nothing, not a broken link


async def test_a_deleted_member_has_no_name(create_db_pool):
    giver, receiver, _, _ = await ask_for_dress(create_db_pool)
    await create_db_pool.execute("UPDATE users SET deleted_at = NOW() WHERE owner_firebase_uid = $1", giver)

    leg = (await call("get", "/api/swaps", receiver)).json()["swaps"][0]["legs"][0]
    assert leg["from_name"] is None and leg["from_deleted"] is True
    assert leg["to_name"] == "Jade"


async def test_a_listing_that_is_gone_keeps_its_title_but_has_no_photo(create_db_pool):
    """The title saved on the swap stays; the photos were deleted with the listing."""
    _, receiver, dress, _ = await ask_for_dress(create_db_pool)
    await create_db_pool.execute("DELETE FROM clothes WHERE listing_id = $1", dress)
    await create_db_pool.execute("DELETE FROM images WHERE listing_id = $1", dress)

    leg = (await call("get", "/api/swaps", receiver)).json()["swaps"][0]["legs"][0]
    assert leg["listing_title"] == "Blue dress" and leg["listing_image"] is None


@pytest.mark.parametrize("bad_id", ["undefined", "null", "abc", "123"])
@pytest.mark.parametrize("method, action", [
    ("get", ""), ("patch", "/accept"), ("post", "/accept"), ("patch", "/decline"),
    ("post", "/cancel"), ("patch", "/cancel"), ("post", "/confirm-receipt"),
])
async def test_an_id_that_is_not_a_swap_id_is_not_found(create_db_pool, bad_id, method, action):
    user = await add_user(create_db_pool)
    with patch("app.api.swaps.logger") as logger:
        response = await call(method, f"/api/swaps/{bad_id}{action}", user)
    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "Swap not found"
    logger.error.assert_not_called()  # not logged as a crash


async def test_a_real_swap_still_works(create_db_pool):
    giver, _, _, chain_id = await ask_for_dress(create_db_pool)
    response = await call("patch", f"/api/swaps/{chain_id}/accept", giver)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "accepted"
