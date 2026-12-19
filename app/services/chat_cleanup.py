"""
Chats of a user who deletes their account (or is deleted by an admin).

For every conversation they are in:
- the conversation is closed: deleted_participants gets their id, nobody can send messages any
  more (the API checks is_closed(); the Firestore rules refuse direct writes too)
- every photo, video and voice message of that conversation is deleted from storage now, and
  the messages are marked media_removed (the other person sees "Photo removed")
- the conversation and every message get expire_at = now + CHAT_KEEP_DAYS. A Firestore TTL
  policy on expire_at (terraform/firebase.tf) deletes them by itself after that date

The messages themselves stay readable for the other person until then; the deleted user's
name shows as "Deleted user" because their profile no longer exists.
Running it twice is harmless: it sets the same values again.
"""

import logging
from datetime import datetime, timedelta, timezone

from firebase_admin import firestore

from app.constants import CHAT_KEEP_DAYS

logger = logging.getLogger(__name__)

# Where a message keeps its file: media_path (sent in a chat), media_url (the first message,
# sent when the chat is started)
MEDIA_FIELDS = ("media_path", "media_url")


def is_closed(conversation: dict) -> bool:
    """A conversation is closed once one of its people deleted their account."""
    return bool(conversation.get("deleted_participants"))


def close_chats_of_deleted_user(uid: str) -> dict:
    """Close every chat of this user (blocking: run in a thread). Raises if Firestore fails."""
    from app.api.messaging import _commit_in_batches, db
    from app.services.messaging_media_service import delete_conversation_media

    now = datetime.now(timezone.utc)
    expire_at = now + timedelta(days=CHAT_KEEP_DAYS)
    chats = media_files = 0

    for conv in db.collection("conversations").where("participants", "array_contains", uid).stream():
        writes = []
        for message in conv.reference.collection("messages").stream():
            change = {"expire_at": expire_at}
            data = message.to_dict()
            if any(data.get(field) for field in MEDIA_FIELDS):
                change.update({field: firestore.DELETE_FIELD for field in MEDIA_FIELDS})
                change["media_removed"] = True
            writes.append(("update", message.reference, change))
        # the conversation last, so a failure half-way leaves it open and a retry finds it again
        writes.append(("update", conv.reference, {
            "deleted_participants": firestore.ArrayUnion([uid]),
            "closed_at": now,
            "expire_at": expire_at,
        }))
        _commit_in_batches(writes)
        media_files += delete_conversation_media(conv.id)
        chats += 1

    logger.info(f"Closed {chats} chats of deleted user {uid}, deleted {media_files} media files")
    return {"chats_closed": chats, "chat_media_deleted": media_files}
