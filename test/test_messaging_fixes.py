"""
Messaging fixes:
- marking as read works (the frontend used the wrong HTTP method)
- deleting a conversation also deletes its media files
- Firestore writes are split into batches of at most 450 (Firestore allows 500)
- blocking Firestore calls never run on the event loop (they would freeze every request)
"""
import threading
from unittest.mock import MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.api import messaging
from app.main import app
from app.middleware.auth import extract_firebase_user_uid

CONV = "conversation_1"
ME = "me_uid"
OTHER = "other_uid"


def conversation_doc():
    doc = MagicMock(id=CONV, exists=True)
    doc.to_dict.return_value = {
        "participants": [ME, OTHER],
        "requester_uid": ME,
        "recipient_uid": OTHER,
        "status": "accepted",
    }
    return doc


@pytest.fixture
def firestore_db():
    app.state.limiter.enabled = False
    app.dependency_overrides[extract_firebase_user_uid] = lambda: ME
    db = MagicMock()
    conv_ref = db.collection.return_value.document.return_value
    conv_ref.get.return_value = conversation_doc()
    with patch("app.api.messaging.db", db):
        yield db
    app.dependency_overrides.clear()


def client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def messages(n):
    return [MagicMock(id=f"m{i}") for i in range(n)]


async def test_mark_as_read_marks_unread_messages(firestore_db):
    conv_ref = firestore_db.collection.return_value.document.return_value
    conv_ref.collection.return_value.where.return_value.where.return_value.stream.return_value = messages(3)

    async with client() as c:
        response = await c.post(f"/api/messaging/conversations/{CONV}/read")

    assert response.status_code == 200, response.text
    assert response.json() == {"message": "Marked 3 messages as read"}
    conv_ref.update.assert_called_once_with({"unread_count_requester": 0})


async def test_deleting_a_conversation_deletes_its_media(firestore_db):
    conv_ref = firestore_db.collection.return_value.document.return_value
    conv_ref.collection.return_value.stream.return_value = messages(2)

    with patch("app.api.messaging.delete_conversation_media", return_value=2) as delete_media:
        async with client() as c:
            response = await c.delete(f"/api/messaging/conversations/{CONV}")

    assert response.status_code == 200, response.text
    assert response.json()["deletedMessages"] == 2
    delete_media.assert_called_once_with(CONV)


async def test_conversation_is_deleted_even_if_media_deletion_fails(firestore_db):
    conv_ref = firestore_db.collection.return_value.document.return_value
    conv_ref.collection.return_value.stream.return_value = messages(1)

    with patch("app.api.messaging.delete_conversation_media", side_effect=RuntimeError("storage down")):
        async with client() as c:
            response = await c.delete(f"/api/messaging/conversations/{CONV}")

    assert response.status_code == 200, response.text


async def test_non_participant_cannot_delete(firestore_db):
    app.dependency_overrides[extract_firebase_user_uid] = lambda: "stranger"
    with patch("app.api.messaging.delete_conversation_media") as delete_media:
        async with client() as c:
            response = await c.delete(f"/api/messaging/conversations/{CONV}")

    assert response.status_code == 403
    delete_media.assert_not_called()


def test_media_of_one_conversation_only_is_deleted():
    bucket = MagicMock()
    blobs = [MagicMock(), MagicMock()]
    bucket.list_blobs.return_value = blobs
    with patch("app.services.messaging_media_service.storage.bucket", return_value=bucket):
        from app.services.messaging_media_service import delete_conversation_media
        assert delete_conversation_media(CONV) == 2

    bucket.list_blobs.assert_called_once_with(prefix=f"conversations/{CONV}/")
    for blob in blobs:
        blob.delete.assert_called_once()


def test_writes_are_split_into_batches_firestore_accepts():
    db = MagicMock()
    with patch("app.api.messaging.db", db):
        messaging._commit_in_batches([("delete", MagicMock()) for _ in range(1000)])

    # 1000 writes -> batches of 450, 450, 100
    assert db.batch.return_value.commit.call_count == 3
    assert db.batch.return_value.delete.call_count == 1000


async def test_firestore_is_never_called_on_the_event_loop(firestore_db):
    """A blocking Firestore call on the event loop thread would freeze every other request."""
    loop_thread = threading.get_ident()
    calls_on_loop = []

    def record(*args, **kwargs):
        if threading.get_ident() == loop_thread:
            calls_on_loop.append(True)
        return conversation_doc()

    conv_ref = firestore_db.collection.return_value.document.return_value
    conv_ref.get.side_effect = record
    conv_ref.collection.return_value.where.return_value.where.return_value.stream.return_value = []
    conv_ref.collection.return_value.order_by.return_value.limit.return_value.stream.return_value = []

    with patch("app.api.messaging.sign_message_media", return_value={}):
        async with client() as c:
            for method, path, kwargs in [
                ("get", f"/api/messaging/conversations/{CONV}/messages", {}),
                ("post", f"/api/messaging/conversations/{CONV}/read", {}),
                ("post", f"/api/messaging/conversations/{CONV}/media-links", {"json": {"refs": []}}),
                ("post", f"/api/messaging/conversations/{CONV}/messages", {"data": {"text": "hi"}}),
            ]:
                response = await getattr(c, method)(path, **kwargs)
                assert response.status_code == 200, (path, response.text)

    assert conv_ref.get.call_count == 4
    assert calls_on_loop == []
