"""
Chat messages store the file path, and the browser asks for fresh 1-hour links.
"""
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.middleware.auth import extract_firebase_user_uid
from app.services import messaging_media_service
from app.services.messaging_media_service import media_path_from_stored

BUCKET = "swapwithus-project.firebasestorage.app"
CONV = "conversation_1"
PATH = f"conversations/{CONV}/20261101_abc123.jpg"
SENDER = "sender_uid"
RECEIVER = "receiver_uid"


# ---------- checking the path ----------

def test_a_file_of_this_conversation_is_allowed():
    assert media_path_from_stored(PATH, CONV) == PATH


@pytest.mark.parametrize("value", [
    "conversations/other_conversation/x.jpg",                 # another chat's file
    f"conversations/{CONV}/../other_conversation/x.jpg",      # escaping the folder
    "listing-images/homes/x.jpg",                             # not a chat file
    f"https://storage.googleapis.com/{BUCKET}/{PATH}",        # a URL, not a path
    "",
])
def test_files_outside_this_conversation_are_refused(value):
    assert media_path_from_stored(value, CONV) is None


def test_links_are_signed_for_one_hour():
    bucket = MagicMock()
    with patch.object(messaging_media_service.storage, "bucket", return_value=bucket):
        messaging_media_service._blocking_sign_media([PATH])

    bucket.blob.assert_called_once_with(PATH)
    kwargs = bucket.blob.return_value.generate_signed_url.call_args.kwargs
    assert kwargs["expiration"] == timedelta(hours=1)
    assert kwargs["method"] == "GET"


# ---------- API ----------

def conversation_doc(participants):
    doc = MagicMock(id=CONV, exists=True)
    doc.to_dict.return_value = {
        "participants": participants,
        "requester_uid": participants[0],
        "recipient_uid": participants[1],
        "status": "accepted",
    }
    return doc


@pytest.fixture
def firestore_db():
    app.state.limiter.enabled = False
    app.dependency_overrides[extract_firebase_user_uid] = lambda: SENDER
    db = MagicMock()
    db.collection.return_value.document.return_value.get.return_value = conversation_doc([SENDER, RECEIVER])
    with patch("app.api.messaging.db", db):
        yield db
    app.dependency_overrides.clear()


def client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_sent_media_is_saved_as_a_path_not_a_link(firestore_db):
    upload = AsyncMock(return_value=(PATH, "image"))
    with patch("app.api.messaging.upload_message_media", new=upload):
        async with client() as c:
            response = await c.post(
                f"/api/messaging/conversations/{CONV}/messages",
                files={"media": ("photo.jpg", b"x", "image/jpeg")},
            )

    assert response.status_code == 200, response.text
    saved = firestore_db.collection.return_value.document.return_value.collection.return_value.add.call_args.args[0]
    assert saved["media_path"] == PATH
    assert "media_url" not in saved


async def test_participant_gets_fresh_links_only_for_this_conversations_files(firestore_db):
    sign = AsyncMock(side_effect=lambda paths: {p: f"https://signed.example/{p}" for p in paths})
    with patch("app.api.messaging.sign_message_media", new=sign):
        async with client() as c:
            response = await c.post(
                f"/api/messaging/conversations/{CONV}/media-links",
                json={"refs": [PATH, "conversations/other_conversation/x.jpg"]},
            )

    assert response.status_code == 200, response.text
    links = response.json()["links"]
    assert links == {PATH: f"https://signed.example/{PATH}"}
    signed_paths = sign.call_args.args[0]
    assert "conversations/other_conversation/x.jpg" not in signed_paths


async def test_non_participant_gets_no_links(firestore_db):
    firestore_db.collection.return_value.document.return_value.get.return_value = conversation_doc(
        ["someone_else", RECEIVER]
    )
    sign = AsyncMock(return_value={})
    with patch("app.api.messaging.sign_message_media", new=sign):
        async with client() as c:
            response = await c.post(
                f"/api/messaging/conversations/{CONV}/media-links", json={"refs": [PATH]}
            )

    assert response.status_code == 403
    sign.assert_not_called()


async def test_too_many_refs_are_rejected(firestore_db):
    async with client() as c:
        response = await c.post(
            f"/api/messaging/conversations/{CONV}/media-links", json={"refs": [PATH] * 101}
        )
    assert response.status_code == 422
