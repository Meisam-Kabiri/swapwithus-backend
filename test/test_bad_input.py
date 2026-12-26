"""
Bad input gets a clear 4xx, never a 500: broken listing JSON, a listing id that isn't a UUID,
photo details without caption or tag, chat messages over 2,000 characters, and chat files whose
content doesn't match their type (a text or HTML file labelled image/png).
"""
import io
import json
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException, UploadFile
from httpx import ASGITransport, AsyncClient
from starlette.datastructures import Headers

from app.main import app
from app.middleware.auth import FirebaseUser, extract_firebase_user_uid, get_firebase_user
from app.services.messaging_media_service import _matches_type, upload_message_media
from test.factories import add_listing, add_user

JPEG = b"\xff\xd8\xff\xe0" + b"rest of a photo"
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


def login_as(uid):
    app.dependency_overrides[extract_firebase_user_uid] = lambda: uid
    app.dependency_overrides[get_firebase_user] = lambda: FirebaseUser(uid, f"{uid}@example.com", True)


def client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def create(listing_field: str):
    async with client() as c:
        return await c.post(
            "/api/listings", data={"listing": listing_field},
            files=[("images", ("photo.jpg", io.BytesIO(JPEG), "image/jpeg"))],
        )


@pytest.mark.parametrize("listing_field", ['{"category": "clothes", ', "not json", "[1, 2]", '"clothes"'])
async def test_broken_listing_json_is_422_not_500(create_db_pool, listing_field):
    login_as(await add_user(create_db_pool))
    response = await create(listing_field)
    assert response.status_code in (400, 422), response.text


async def test_photo_details_with_a_bad_caption_are_422_not_500(create_db_pool):
    login_as(await add_user(create_db_pool))
    listing = {**NEW_LISTING, "imagesMetadata": [{"caption": "x" * 201, "isHero": True, "sortOrder": 0}]}
    response = await create(json.dumps(listing))
    assert response.status_code == 422, response.text


async def test_photo_details_without_caption_or_tag_work(create_db_pool):
    owner = await add_user(create_db_pool)
    login_as(owner)
    listing = {**NEW_LISTING, "imagesMetadata": [{"isHero": True, "sortOrder": 0}]}
    response = await create(json.dumps(listing))
    assert response.status_code == 200, response.text
    row = await create_db_pool.fetchrow("SELECT tag, caption FROM images WHERE listing_id = $1", response.json()["id"])
    assert row["tag"] is None and row["caption"] is None


@pytest.mark.parametrize("method,path", [
    ("GET", "/api/listings/books/not-a-uuid"),
    ("DELETE", "/api/listings/books/not-a-uuid"),
    ("POST", "/api/listings/books/not-a-uuid/returned"),
])
async def test_a_listing_id_that_is_not_a_uuid_is_404(create_db_pool, method, path):
    login_as(await add_user(create_db_pool))
    async with client() as c:
        response = await c.request(method, path)
    assert response.status_code == 404, response.text


async def test_editing_a_listing_id_that_is_not_a_uuid_is_404(create_db_pool):
    login_as(await add_user(create_db_pool))
    async with client() as c:
        response = await c.patch(
            "/api/listings/clothes/not-a-uuid", data={"listing": json.dumps({"title": "x", "imagesMetadata": []})}
        )
    assert response.status_code == 404, response.text


async def test_a_real_listing_page_still_works(create_db_pool):
    owner = await add_user(create_db_pool)
    listing_id = await add_listing(create_db_pool, owner, "books", num_images=0)
    async with client() as c:
        response = await c.get(f"/api/listings/books/{listing_id}")
    assert response.status_code == 200, response.text


async def test_a_chat_message_over_2000_characters_is_refused(create_db_pool):
    login_as(await add_user(create_db_pool))
    async with client() as c:
        response = await c.post("/api/messaging/conversations/any-chat/messages", data={"text": "y" * 2001})
    assert response.status_code == 422
    assert "2000" in response.json()["detail"]


@pytest.mark.site_categories
async def test_browse_with_an_unknown_category_lists_only_open_categories():
    async with client() as c:
        response = await c.get("/api/browse", params={"category": "pets"})
    assert response.status_code == 400
    assert "books" in response.json()["detail"] and "homes" not in response.json()["detail"]


@pytest.mark.parametrize("content_type,head,ok", [
    ("image/jpeg", b"\xff\xd8\xff\xe0rest", True),
    ("image/png", b"\x89PNG\r\n\x1a\nrest", True),
    ("image/gif", b"GIF89a rest", True),
    ("image/webp", b"RIFF\x00\x00\x00\x00WEBPVP8 ", True),
    ("video/mp4", b"\x00\x00\x00\x18ftypmp42", True),
    ("video/quicktime", b"\x00\x00\x00\x14ftypqt  ", True),
    ("video/webm", b"\x1a\x45\xdf\xa3rest", True),
    ("audio/webm", b"\x1a\x45\xdf\xa3rest", True),
    ("audio/mpeg", b"ID3\x04rest", True),
    ("audio/mpeg", b"\xff\xfb\x90\x00", True),
    ("audio/wav", b"RIFF\x00\x00\x00\x00WAVEfmt ", True),
    ("audio/ogg", b"OggS\x00rest", True),
    ("image/png", b"not an image at all", False),
    ("image/webp", b"<script>alert(1)</script>", False),
    ("image/jpeg", b"\x89PNG\r\n\x1a\nrest", False),   # label doesn't match the file
    ("video/mp4", b"<html></html>", False),
    ("audio/ogg", b"", False),
    ("application/pdf", b"%PDF-1.4", False),
])
def test_chat_file_content_must_match_its_type(content_type, head, ok):
    assert _matches_type(content_type, head) is ok


async def test_a_text_file_labelled_as_an_image_is_not_uploaded_to_a_chat():
    file = UploadFile(io.BytesIO(b"not an image at all"), filename="x.png", size=19,
                      headers=Headers({"content-type": "image/png"}))
    with patch("app.services.messaging_media_service._blocking_upload_media") as upload, \
            pytest.raises(HTTPException) as refused:
        await upload_message_media(file, "chat-1")
    assert refused.value.status_code == 400
    upload.assert_not_called()
