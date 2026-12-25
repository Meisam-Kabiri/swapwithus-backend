"""Chats of a deleted account: closed, media deleted now, everything expires after 90 days.

Firestore is replaced by a small in-memory copy (FakeFirestore below) so the tests check what is
actually stored; storage is faked. The 90-day deletion itself is done by Firestore's TTL policy
(terraform/firebase.tf), so here we check that every document gets the right expire_at.
"""

from datetime import datetime, timedelta, timezone
from test.factories import add_listing, add_user
from unittest.mock import AsyncMock, patch

import pytest
from firebase_admin import firestore
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.middleware.auth import extract_firebase_user_uid
from app.services.chat_cleanup import close_chats_of_deleted_user


# ---------- a tiny in-memory Firestore ----------

class FakeDoc:
    def __init__(self, store, path):
        self.reference = FakeRef(store, path)
        self.id = path.rsplit("/", 1)[-1]
        self.exists = path in store
        self._data = dict(store.get(path, {}))

    def to_dict(self):
        return dict(self._data)


class FakeRef:
    def __init__(self, store, path):
        self.store, self.path, self.id = store, path, path.rsplit("/", 1)[-1]

    def collection(self, name):
        return FakeCollection(self.store, f"{self.path}/{name}")

    def get(self):
        return FakeDoc(self.store, self.path)

    def update(self, data):
        apply_update(self.store[self.path], data)


class FakeCollection:
    def __init__(self, store, path, test=lambda data: True):
        self.store, self.path, self.test = store, path, test

    def document(self, doc_id=None):
        return FakeRef(self.store, f"{self.path}/{doc_id}")

    def order_by(self, *args, **kwargs):  # the test data is already in order
        return self

    def limit(self, n):
        return self

    def where(self, field, op, value):
        assert op == "array_contains"
        return FakeCollection(self.store, self.path, lambda data: value in data.get(field, []))

    def stream(self):
        depth = self.path.count("/") + 1
        return [FakeDoc(self.store, p) for p in sorted(self.store)
                if p.startswith(self.path + "/") and p.count("/") == depth and self.test(self.store[p])]


class FakeBatch:
    def __init__(self, store, fail):
        self.store, self.fail, self.ops = store, fail, []

    def update(self, ref, data):
        self.ops.append((ref, data))

    def commit(self):
        if self.fail:
            raise RuntimeError("Firestore is down")
        for ref, data in self.ops:
            apply_update(self.store[ref.path], data)


def apply_update(doc, data):
    for key, value in data.items():
        if value is firestore.DELETE_FIELD:
            doc.pop(key, None)
        elif isinstance(value, firestore.ArrayUnion):
            doc[key] = doc.get(key, []) + [v for v in value.values if v not in doc.get(key, [])]
        else:
            doc[key] = value


class FakeFirestore:
    def __init__(self):
        self.store, self.fail = {}, False

    def collection(self, name):
        return FakeCollection(self.store, name)

    def batch(self):
        return FakeBatch(self.store, self.fail)


# ---------- setup ----------

X, ANNA, BOB = "x_uid", "anna_uid", "bob_uid"


@pytest.fixture
def chats():
    """X has a chat with Anna (a text, a photo, a video) and one with Bob; Anna and Bob have one too."""
    app.state.limiter.enabled = False
    db = FakeFirestore()
    db.store.update({
        "conversations/c_anna": {"participants": [X, ANNA], "requester_uid": X, "recipient_uid": ANNA},
        "conversations/c_anna/messages/m1": {"sender_uid": X, "text": "Hi Anna"},
        "conversations/c_anna/messages/m2": {"sender_uid": ANNA, "text": "Photo", "media_path": "conversations/c_anna/p.jpg",
                                             "media_type": "image"},
        "conversations/c_anna/messages/m3": {"sender_uid": X, "text": "First", "media_url": "conversations/c_anna/v.mp4",
                                             "media_type": "video"},
        "conversations/c_bob": {"participants": [BOB, X], "requester_uid": BOB, "recipient_uid": X},
        "conversations/c_bob/messages/m1": {"sender_uid": BOB, "text": "Hello"},
        "conversations/c_other": {"participants": [ANNA, BOB], "requester_uid": ANNA, "recipient_uid": BOB},
        "conversations/c_other/messages/m1": {"sender_uid": ANNA, "text": "Not about X"},
    })
    with patch("app.api.messaging.db", db), \
         patch("app.services.messaging_media_service.delete_conversation_media", return_value=1) as media:
        db.delete_media = media
        yield db
    app.dependency_overrides.clear()


def client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def assert_expires_in_90_days(doc):
    expected = datetime.now(timezone.utc) + timedelta(days=90)
    assert abs(doc["expire_at"] - expected) < timedelta(minutes=1)


# ---------- closing the chats ----------

def test_every_chat_of_the_deleted_user_is_closed_and_expires_in_90_days(chats):
    result = close_chats_of_deleted_user(X)

    assert result == {"chats_closed": 2, "chat_media_deleted": 2}
    s = chats.store
    for conv in ("conversations/c_anna", "conversations/c_bob"):
        assert s[conv]["deleted_participants"] == [X]
        assert_expires_in_90_days(s[conv])
    for message in ("c_anna/messages/m1", "c_anna/messages/m2", "c_anna/messages/m3", "c_bob/messages/m1"):
        assert_expires_in_90_days(s[f"conversations/{message}"])
    # the messages stay readable until then
    assert s["conversations/c_anna/messages/m1"]["text"] == "Hi Anna"


def test_chat_media_is_deleted_now_and_the_message_says_so(chats):
    close_chats_of_deleted_user(X)

    for message in ("m2", "m3"):  # a photo sent in the chat (media_path), a video sent first (media_url)
        stored = chats.store[f"conversations/c_anna/messages/{message}"]
        assert "media_path" not in stored and "media_url" not in stored
        assert stored["media_removed"] is True
    assert chats.store["conversations/c_anna/messages/m2"]["text"] == "Photo"
    assert "media_removed" not in chats.store["conversations/c_anna/messages/m1"]
    assert sorted(c.args[0] for c in chats.delete_media.call_args_list) == ["c_anna", "c_bob"]


def test_chats_between_other_people_are_untouched(chats):
    close_chats_of_deleted_user(X)

    assert chats.store["conversations/c_other"] == {
        "participants": [ANNA, BOB], "requester_uid": ANNA, "recipient_uid": BOB,
    }
    assert "expire_at" not in chats.store["conversations/c_other/messages/m1"]


def test_running_it_twice_changes_nothing_more(chats):
    close_chats_of_deleted_user(X)
    close_chats_of_deleted_user(X)

    assert chats.store["conversations/c_anna"]["deleted_participants"] == [X]


def test_a_user_without_chats_is_fine(chats):
    assert close_chats_of_deleted_user("nobody") == {"chats_closed": 0, "chat_media_deleted": 0}


# ---------- a closed chat can't be used ----------

@pytest.fixture
def anna_in_closed_chat(chats):
    close_chats_of_deleted_user(X)
    app.dependency_overrides[extract_firebase_user_uid] = lambda: ANNA
    return chats


@pytest.mark.parametrize("uid", [ANNA, X])
async def test_nobody_can_set_a_chat_status(chats, uid):
    """The old PATCH .../status let the person asked mark a chat "accepted" without any swap, and
    that status reveals the other person's full name, photo and home address. Only swaps set it now."""
    app.dependency_overrides[extract_firebase_user_uid] = lambda: uid
    async with client() as c:
        for method in ("PATCH", "PUT", "POST"):
            r = await c.request(method, "/api/messaging/conversations/c_anna/status", json={"status": "accepted"})
            assert r.status_code in (404, 405), (method, r.status_code)

    assert "status" not in chats.store["conversations/c_anna"]


async def test_no_new_messages_in_a_closed_chat(anna_in_closed_chat):
    with patch("app.api.messaging.upload_message_media", new=AsyncMock()) as upload:
        async with client() as c:
            response = await c.post("/api/messaging/conversations/c_anna/messages", data={"text": "Are you there?"})

    assert response.status_code == 403
    assert "closed" in response.json()["detail"]
    upload.assert_not_called()
    assert len([p for p in anna_in_closed_chat.store if p.startswith("conversations/c_anna/messages/")]) == 3


async def test_no_media_links_in_a_closed_chat(anna_in_closed_chat):
    async with client() as c:
        links = await c.post("/api/messaging/conversations/c_anna/media-links", json={"refs": ["conversations/c_anna/p.jpg"]})

    assert links.status_code == 403


async def test_open_chats_still_work(chats):
    app.dependency_overrides[extract_firebase_user_uid] = lambda: ANNA
    with patch("app.api.messaging.sign_message_media", new=AsyncMock(return_value={})):
        async with client() as c:
            response = await c.post("/api/messaging/conversations/c_other/media-links", json={"refs": []})

    assert response.status_code == 200, response.text


async def test_messaging_a_user_who_does_not_exist_is_refused(create_db_pool, chats):
    anna = await add_user(create_db_pool)
    app.dependency_overrides[extract_firebase_user_uid] = lambda: anna

    async with client() as c:
        response = await c.post(
            "/api/messaging/conversations", json={"recipientUid": "deleted_or_made_up", "initialMessage": "Hi"}
        )

    assert response.status_code == 404


async def test_writing_again_into_a_closed_chat_through_a_new_request_is_refused(create_db_pool, chats):
    # the "start a chat" request reuses an existing chat for the same people and listings
    anna, still_here = await add_user(create_db_pool), await add_user(create_db_pool)
    chats.store["conversations/c_closed"] = {
        "participants": [anna, still_here], "requester_uid": anna, "recipient_uid": still_here,
        "deleted_participants": ["someone"],
    }
    app.dependency_overrides[extract_firebase_user_uid] = lambda: anna

    async with client() as c:
        response = await c.post("/api/messaging/conversations", json={"recipientUid": still_here, "initialMessage": "Hi"})

    assert response.status_code == 403


# ---------- deleting an account closes the chats first ----------

async def test_delete_my_account_closes_my_chats(create_db_pool, chats):
    me = await add_user(create_db_pool)
    chats.store["conversations/c_me"] = {"participants": [me, ANNA], "requester_uid": me, "recipient_uid": ANNA}
    app.dependency_overrides[extract_firebase_user_uid] = lambda: me

    with patch("app.api.users.delete_all_images_from_storage", new=AsyncMock()):
        async with client() as c:
            response = await c.delete("/api/users/me")

    assert response.status_code == 200, response.text
    assert chats.store["conversations/c_me"]["deleted_participants"] == [me]
    assert await create_db_pool.fetchval(
        "SELECT deleted_at IS NOT NULL FROM users WHERE owner_firebase_uid = $1", me
    ) is True  # closed, the record kept hidden


async def test_if_the_chats_cannot_be_closed_nothing_is_deleted(create_db_pool, chats):
    me = await add_user(create_db_pool)
    book = await add_listing(create_db_pool, me, "books", num_images=0)
    chats.store["conversations/c_me"] = {"participants": [me, ANNA], "requester_uid": me, "recipient_uid": ANNA}
    chats.fail = True
    app.dependency_overrides[extract_firebase_user_uid] = lambda: me

    with patch("app.api.users.delete_all_images_from_storage", new=AsyncMock()) as storage:
        async with client() as c:
            response = await c.delete("/api/users/me")

    assert response.status_code == 503
    assert "try again" in response.json()["detail"]
    assert await create_db_pool.fetchval("SELECT 1 FROM users WHERE owner_firebase_uid = $1", me) == 1
    assert await create_db_pool.fetchval("SELECT 1 FROM books WHERE listing_id = $1", book) == 1
    storage.assert_not_called()


async def test_admin_delete_also_stops_if_the_chats_cannot_be_closed(create_db_pool, chats):
    admin = await add_user(create_db_pool, is_admin=True)
    user = await add_user(create_db_pool)
    chats.store["conversations/c_user"] = {"participants": [user, ANNA], "requester_uid": user, "recipient_uid": ANNA}
    chats.fail = True
    app.dependency_overrides[extract_firebase_user_uid] = lambda: admin

    async with client() as c:
        response = await c.post(f"/api/admin/users/{user}/delete", json={"reason": "Deletion asked by email"})

    assert response.status_code == 503
    assert await create_db_pool.fetchval("SELECT 1 FROM users WHERE owner_firebase_uid = $1", user) == 1
    assert await create_db_pool.fetchval("SELECT COUNT(*) FROM admin_actions WHERE target_id = $1", user) == 0


async def test_the_other_person_sees_which_messages_lost_their_photo(anna_in_closed_chat):
    with patch("app.api.messaging.sign_message_media", new=AsyncMock(return_value={})):
        async with client() as c:
            response = await c.get("/api/messaging/conversations/c_anna/messages")

    assert response.status_code == 200, response.text
    removed = {m["text"]: m.get("mediaRemoved") for m in response.json()["messages"]}
    assert removed == {"Hi Anna": None, "Photo": True, "First": True}
