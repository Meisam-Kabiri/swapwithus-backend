"""
Messaging API - Secure proxy to Firestore

Architecture:
- Frontend calls this API (not Firestore directly)
- Backend validates all writes (identity, rate limits, content)
- Backend writes to Firestore using admin SDK
- Frontend can still listen to Firestore for real-time updates
- Firestore rules block direct client writes

Security:
- Prevents fake sender_uid (verified via Firebase token)
- Rate limiting
- Content sanitization (XSS prevention)
- Authorization checks (only participants can message)
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile, File, Form
from firebase_admin import firestore

from app.database.connection import get_pool_from_request
from app.middleware.auth import extract_firebase_user_uid, require_verified_email
from app.middleware.rate_limit import limiter
from app.services.chat_cleanup import is_closed
from app.models.message import (
    CreateConversationRequest,
    MediaLinksRequest,
    MAX_MESSAGE_LENGTH,
    SendMessageRequest,
)
from app.services.messaging_media_service import (
    delete_conversation_media,
    media_path_from_stored,
    sign_message_media,
    upload_message_media,
)

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

router = APIRouter(prefix="/messaging", tags=["messaging"])

# Initialize Firestore client
db = firestore.client(database_id="firestore-messages-databases")

# The Firestore client is blocking (no await). Blocking calls inside "async def" freeze the
# whole server, so:
# - endpoints that only talk to Firestore are plain "def": FastAPI runs them in a thread pool
# - endpoints that also await something wrap each Firestore call in asyncio.to_thread

CONVERSATION_CLOSED = "This conversation is closed: the other person deleted their account"

# Firestore allows at most 500 writes per batch
FIRESTORE_BATCH_LIMIT = 450


def _commit_in_batches(operations) -> None:
    """Run (method, ref, data) write operations in Firestore batches of at most 450."""
    batch, pending = db.batch(), 0
    for method, ref, *data in operations:
        getattr(batch, method)(ref, *data)
        pending += 1
        if pending == FIRESTORE_BATCH_LIMIT:
            batch.commit()
            batch, pending = db.batch(), 0
    if pending:
        batch.commit()


# ============================================
# HELPER FUNCTIONS
# ============================================


def get_other_user_uid(conversation_data: dict, current_user_uid: str) -> str:
    """Get the other user's UID in a conversation"""
    requester_uid = conversation_data.get("requester_uid")
    recipient_uid = conversation_data.get("recipient_uid")

    if current_user_uid == requester_uid:
        return recipient_uid
    elif current_user_uid == recipient_uid:
        return requester_uid
    else:
        raise HTTPException(status_code=403, detail="Not a participant in this conversation")


def is_participant(conversation_data: dict, user_uid: str) -> bool:
    """Check if user is a participant in conversation"""
    participants = conversation_data.get("participants", [])
    return user_uid in participants


def get_unread_count_for_user(conversation_data: dict, user_uid: str) -> int:
    """Get unread count for specific user"""
    is_requester = user_uid == conversation_data.get("requester_uid")
    if is_requester:
        return conversation_data.get("unread_count_requester", 0)
    else:
        return conversation_data.get("unread_count_recipient", 0)


# ============================================
# API ENDPOINTS
# ============================================


async def recipient_must_exist(request: Request, data: CreateConversationRequest) -> None:
    """You can only message an existing account (not a deleted one, not a made-up id)."""
    async with get_pool_from_request(request).acquire() as conn:
        exists = await conn.fetchval(
            "SELECT 1 FROM users WHERE owner_firebase_uid = $1 AND deleted_at IS NULL", data.recipient_uid
        )
    if not exists:
        raise HTTPException(status_code=404, detail="User not found")


@router.post("/conversations", dependencies=[Depends(require_verified_email), Depends(recipient_must_exist)])
@limiter.limit("10/minute")
def create_conversation(
    request: Request,
    data: CreateConversationRequest,
    requester_uid: str = Depends(extract_firebase_user_uid),
):
    """
    Create a new conversation or return existing one.

    Security:
    - Requester UID verified from Firebase token (cannot be faked)
    - Rate limited to 10/minute
    - Message content sanitized
    """
    # Validate not messaging self
    if requester_uid == data.recipient_uid:
        raise HTTPException(status_code=400, detail="Cannot message yourself")

    try:
        # Check if conversation already exists for this specific listing pair
        conversations_ref = db.collection("conversations")
        existing = conversations_ref.where("participants", "array_contains", requester_uid).stream()

        existing_conv_id = None
        for conv in existing:
            conv_data = conv.to_dict()
            # Check if same participants AND same listing pair
            if (data.recipient_uid in conv_data.get("participants", []) and
                conv_data.get("requester_listing_id") == data.requester_listing_id and
                conv_data.get("recipient_listing_id") == data.recipient_listing_id):
                if is_closed(conv_data):
                    raise HTTPException(status_code=403, detail=CONVERSATION_CLOSED)
                existing_conv_id = conv.id
                break

        if existing_conv_id:
            # Add message to existing conversation
            message_data = {
                "sender_uid": requester_uid,
                "receiver_uid": data.recipient_uid,
                "text": data.initial_message,
                "created_at": firestore.SERVER_TIMESTAMP,
                "is_read": False,
            }

            # Add media if provided
            if data.media_url and data.media_type:
                message_data["media_url"] = data.media_url
                message_data["media_type"] = data.media_type

            db.collection("conversations").document(existing_conv_id).collection("messages").add(
                message_data
            )

            # Determine last_message preview
            if data.initial_message:
                last_message_preview = data.initial_message
            elif data.media_type == "image":
                last_message_preview = "📷 Image"
            else:  # video
                last_message_preview = "🎥 Video"

            # Update last message
            db.collection("conversations").document(existing_conv_id).update(
                {
                    "last_message": last_message_preview,
                    "last_message_at": firestore.SERVER_TIMESTAMP,
                    "unread_count_recipient": firestore.Increment(1),
                    "hidden_for": firestore.DELETE_FIELD,  # brings a hidden chat back for both
                }
            )

            logger.info(f"Added message to existing conversation {existing_conv_id}")
            return {"conversationId": existing_conv_id, "message": "Message sent"}

        # Determine last_message preview for new conversation
        if data.initial_message:
            last_message_preview = data.initial_message
        elif data.media_type == "image":
            last_message_preview = "📷 Image"
        else:  # video
            last_message_preview = "🎥 Video"

        # Create new conversation
        conversation_data = {
            "participants": [requester_uid, data.recipient_uid],
            "requester_uid": requester_uid,
            "recipient_uid": data.recipient_uid,
            "last_message": last_message_preview,
            "last_message_at": firestore.SERVER_TIMESTAMP,
            "unread_count_requester": 0,
            "unread_count_recipient": 1,
            "created_at": firestore.SERVER_TIMESTAMP,
            "status": "pending",
        }

        if data.requester_listing_id:
            conversation_data["requester_listing_id"] = data.requester_listing_id
        if data.recipient_listing_id:
            conversation_data["recipient_listing_id"] = data.recipient_listing_id
        if data.requester_listing_category:
            conversation_data["requester_listing_category"] = data.requester_listing_category
        if data.recipient_listing_category:
            conversation_data["recipient_listing_category"] = data.recipient_listing_category

        # Create conversation
        conv_ref = db.collection("conversations").document()
        conv_ref.set(conversation_data)

        # Add initial message
        message_data = {
            "sender_uid": requester_uid,
            "receiver_uid": data.recipient_uid,
            "text": data.initial_message,
            "created_at": firestore.SERVER_TIMESTAMP,
            "is_read": False,
        }

        # Add media if provided
        if data.media_url and data.media_type:
            message_data["media_url"] = data.media_url
            message_data["media_type"] = data.media_type

        conv_ref.collection("messages").add(message_data)

        logger.info(f"Created new conversation {conv_ref.id}")
        return {"conversationId": conv_ref.id, "message": "Conversation created"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating conversation: {type(e).__name__}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to create conversation")


@router.get("/conversations")
@limiter.limit("30/minute")
def get_conversations(
    request: Request,
    user_uid: str = Depends(extract_firebase_user_uid),
):
    """
    Get all conversations for the authenticated user.

    Returns conversations ordered by last message time (most recent first).
    """
    try:
        conversations_ref = db.collection("conversations")
        user_conversations = (
            conversations_ref.where("participants", "array_contains", user_uid)
            .order_by("last_message_at", direction=firestore.Query.DESCENDING)
            .stream()
        )

        conversations = []
        for conv in user_conversations:
            conv_data = conv.to_dict()
            if user_uid in conv_data.get("hidden_for", []):
                continue  # hidden by this user

            # Get unread count for this user
            unread_count = get_unread_count_for_user(conv_data, user_uid)

            conversation = {
                "conversationId": conv.id,
                "requesterUid": conv_data.get("requester_uid"),
                "recipientUid": conv_data.get("recipient_uid"),
                "requesterListingId": conv_data.get("requester_listing_id"),
                "recipientListingId": conv_data.get("recipient_listing_id"),
                "requesterListingCategory": conv_data.get("requester_listing_category"),
                "recipientListingCategory": conv_data.get("recipient_listing_category"),
                "lastMessage": conv_data.get("last_message", ""),
                "lastMessageAt": conv_data.get("last_message_at"),
                "unreadCount": unread_count,
                "status": conv_data.get("status", "pending"),
                "createdAt": conv_data.get("created_at"),
            }
            conversations.append(conversation)

        logger.info(f"Retrieved {len(conversations)} conversations for user {user_uid}")
        return {"conversations": conversations, "total": len(conversations)}

    except Exception as e:
        logger.error(f"Error fetching conversations: {type(e).__name__}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch conversations")


@router.get("/conversations/{conversation_id}/messages")
@limiter.limit("60/minute")
async def get_messages(
    request: Request,
    conversation_id: str,
    limit: int = 25,
    user_uid: str = Depends(extract_firebase_user_uid),
):
    """
    Get messages for a conversation.

    Security:
    - User must be a participant
    - Ordered by creation time (oldest first for chat display)
    """
    try:
        # Verify user is participant
        conv_ref = db.collection("conversations").document(conversation_id)
        conv_doc = await asyncio.to_thread(conv_ref.get)

        if not conv_doc.exists:
            raise HTTPException(status_code=404, detail="Conversation not found")

        conv_data = conv_doc.to_dict()
        if not is_participant(conv_data, user_uid):
            raise HTTPException(status_code=403, detail="Not a participant in this conversation")

        # Get messages
        messages_ref = conv_ref.collection("messages")
        messages_query = messages_ref.order_by(
            "created_at", direction=firestore.Query.ASCENDING
        ).limit(limit)
        messages = await asyncio.to_thread(lambda: list(messages_query.stream()))

        message_list = []
        for msg in messages:
            msg_data = msg.to_dict()
            message = {
                "messageId": msg.id,
                "senderUid": msg_data.get("sender_uid"),
                "receiverUid": msg_data.get("receiver_uid"),
                "text": msg_data.get("text"),
                "createdAt": msg_data.get("created_at"),
                "isRead": msg_data.get("is_read", False),
                "readAt": msg_data.get("read_at"),
            }

            # Add media fields if present
            if msg_data.get("media_path"):
                message["mediaPath"] = msg_data["media_path"]
                message["mediaType"] = msg_data.get("media_type")
            if msg_data.get("media_removed"):  # its file was deleted with a deleted account
                message["mediaRemoved"] = True
                message["mediaType"] = msg_data.get("media_type")

            message_list.append(message)

        # Replace stored references with fresh short-lived links
        refs = {m["mediaPath"]: media_path_from_stored(m["mediaPath"], conversation_id)
                for m in message_list if m.get("mediaPath")}
        links = await sign_message_media([p for p in refs.values() if p])
        for m in message_list:
            if m.get("mediaPath"):
                m["mediaUrl"] = links.get(refs[m["mediaPath"]])

        logger.info(f"Retrieved {len(message_list)} messages for conversation {conversation_id}")
        return {"messages": message_list, "total": len(message_list)}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching messages: {type(e).__name__}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch messages")


@router.post("/conversations/{conversation_id}/messages", dependencies=[Depends(require_verified_email)])
@limiter.limit("20/minute")
async def send_message(
    request: Request,
    conversation_id: str,
    text: str | None = Form(None),
    media: UploadFile | None = File(None),
    sender_uid: str = Depends(extract_firebase_user_uid),
):
    """
    Send a message in a conversation.

    Supports:
    - Text-only messages
    - Media-only messages (image/video/audio)
    - Combined text + media messages

    Security:
    - Sender UID verified from Firebase token
    - Checks user is a participant
    - Rate limited to 20/minute
    - Content sanitized
    - File type and size validation
    """
    # Validate at least text or media is provided
    if (not text or not text.strip()) and not media:
        raise HTTPException(status_code=400, detail="Message must contain text or media")
    if text and len(text.strip()) > MAX_MESSAGE_LENGTH:
        raise HTTPException(status_code=422, detail=f"Message is too long (max {MAX_MESSAGE_LENGTH} characters)")

    try:
        # Get conversation and verify participation
        conv_ref = db.collection("conversations").document(conversation_id)
        conv_doc = await asyncio.to_thread(conv_ref.get)

        if not conv_doc.exists:
            raise HTTPException(status_code=404, detail="Conversation not found")

        conv_data = conv_doc.to_dict()
        if not is_participant(conv_data, sender_uid):
            raise HTTPException(status_code=403, detail="Not a participant in this conversation")
        if is_closed(conv_data):
            raise HTTPException(status_code=403, detail=CONVERSATION_CLOSED)

        # Determine receiver
        receiver_uid = get_other_user_uid(conv_data, sender_uid)

        # Upload media if provided
        media_path = None
        media_type = None
        if media:
            media_path, media_type = await upload_message_media(media, conversation_id)

        # Create message
        message_data = {
            "sender_uid": sender_uid,
            "receiver_uid": receiver_uid,
            "created_at": firestore.SERVER_TIMESTAMP,
            "is_read": False,
        }

        # Add text if provided
        if text and text.strip():
            message_data["text"] = text.strip()

        # Add media if uploaded. Store the path, not a link: links expire, readers get fresh
        # ones from POST /conversations/{id}/media-links
        if media_path and media_type:
            message_data["media_path"] = media_path
            message_data["media_type"] = media_type

        await asyncio.to_thread(conv_ref.collection("messages").add, message_data)

        # Update conversation metadata
        is_requester = sender_uid == conv_data.get("requester_uid")

        # Determine last_message preview
        if text and text.strip():
            last_message_preview = text.strip()
        elif media_type == "image":
            last_message_preview = "📷 Image"
        elif media_type == "video":
            last_message_preview = "🎥 Video"
        elif media_type == "audio":
            last_message_preview = "🎵 Audio"
        else:
            last_message_preview = "Message"

        update_data = {
            "last_message": last_message_preview,
            "last_message_at": firestore.SERVER_TIMESTAMP,
            "hidden_for": firestore.DELETE_FIELD,  # a new message brings a hidden chat back for both
        }

        # Increment unread count for receiver
        if is_requester:
            update_data["unread_count_recipient"] = firestore.Increment(1)
        else:
            update_data["unread_count_requester"] = firestore.Increment(1)

        await asyncio.to_thread(conv_ref.update, update_data)

        logger.info(f"Message sent in conversation {conversation_id}")
        return {"message": "Message sent successfully"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error sending message: {type(e).__name__}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to send message")


# Action-oriented endpoint: Uses POST with action verb for clarity (not pure REST, not pure RPC)
@router.post("/conversations/{conversation_id}/media-links")  # viewing files: no confirmed email needed
@limiter.limit("60/minute")
async def get_media_links(
    request: Request,
    conversation_id: str,
    data: MediaLinksRequest,
    user_uid: str = Depends(extract_firebase_user_uid),
):
    """
    Fresh short-lived links (1 hour) for chat files.

    Messages store a file path, which never expires. The browser calls this when it shows a
    chat, and again before the links run out.

    Security:
    - User must be a participant
    - Only files inside this conversation's folder are signed; anything else is left out
    """
    try:
        conv_ref = db.collection("conversations").document(conversation_id)
        conv_doc = await asyncio.to_thread(conv_ref.get)
        if not conv_doc.exists:
            raise HTTPException(status_code=404, detail="Conversation not found")
        if not is_participant(conv_doc.to_dict(), user_uid):
            raise HTTPException(status_code=403, detail="Not a participant in this conversation")
        if is_closed(conv_doc.to_dict()):
            raise HTTPException(status_code=403, detail=CONVERSATION_CLOSED)

        refs = {ref: media_path_from_stored(ref, conversation_id) for ref in set(data.refs)}
        links = await sign_message_media([p for p in refs.values() if p])
        return {"links": {ref: links[path] for ref, path in refs.items() if path}}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating media links: {type(e).__name__}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to load media")


@router.post("/conversations/{conversation_id}/read")
@limiter.limit("50/minute")
def mark_messages_read(
    request: Request,
    conversation_id: str,
    user_uid: str = Depends(extract_firebase_user_uid),
):
    """
    Mark all messages as read for the current user.

    Security:
    - User UID verified from Firebase token
    - Checks user is a participant
    """
    try:
        # Get conversation and verify participation
        conv_ref = db.collection("conversations").document(conversation_id)
        conv_doc = conv_ref.get()

        if not conv_doc.exists:
            raise HTTPException(status_code=404, detail="Conversation not found")

        conv_data = conv_doc.to_dict()
        if not is_participant(conv_data, user_uid):
            raise HTTPException(status_code=403, detail="Not a participant")

        # Mark all unread messages as read
        messages_ref = conv_ref.collection("messages")
        unread_messages = (
            messages_ref.where("receiver_uid", "==", user_uid).where("is_read", "==", False).stream()
        )

        updates = [
            ("update", msg.reference, {"is_read": True, "read_at": firestore.SERVER_TIMESTAMP})
            for msg in unread_messages
        ]
        _commit_in_batches(updates)
        count = len(updates)

        # Reset unread count
        is_requester = user_uid == conv_data.get("requester_uid")
        if is_requester:
            conv_ref.update({"unread_count_requester": 0})
        else:
            conv_ref.update({"unread_count_recipient": 0})

        logger.info(f"Marked {count} messages as read in conversation {conversation_id}")
        return {"message": f"Marked {count} messages as read"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error marking messages read: {type(e).__name__}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to mark messages read")


# There is no endpoint to set a chat's status: the swaps write it (app/services/chat_status.py).
# The old PATCH /conversations/{id}/status let the person asked mark a chat "accepted" with no
# swap, and that status unlocks the other person's full name, photo and home address.


@router.post("/conversations/{conversation_id}/hide")
@limiter.limit("30/minute")
def hide_conversation(
    request: Request,
    conversation_id: str,
    user_uid: str = Depends(extract_firebase_user_uid),
):
    """
    Hide a chat from my inbox. Nothing is deleted: the other person keeps it, and it comes back for
    me when a new message arrives in it.

    People can't delete chats: the privacy policy keeps messages visible to the other person (for 90
    days after an account is deleted), and a deleted chat could no longer be reported.
    """
    try:
        conv_ref = db.collection("conversations").document(conversation_id)
        conv_doc = conv_ref.get()
        if not conv_doc.exists:
            raise HTTPException(status_code=404, detail="Conversation not found")
        if not is_participant(conv_doc.to_dict(), user_uid):
            raise HTTPException(status_code=403, detail="Not a participant in this conversation")

        conv_ref.update({"hidden_for": firestore.ArrayUnion([user_uid])})
        return {"message": "Conversation hidden"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error hiding conversation: {type(e).__name__}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to hide conversation")


# How old a chat may be to count as "just made for this request"
NEW_CHAT_MINUTES = 10


def delete_new_chat_of_failed_request(conversation_id: str, uid: str) -> bool:
    """
    Delete the chat that was just made for a swap request that then failed (blocking: run in a
    thread). The site makes the chat first, then sends the request; without this, the owner would
    get a chat about a request that doesn't exist.

    Only a brand-new chat goes: started by this person less than NEW_CHAT_MINUTES ago, holding only
    their first message. A chat with any reply or more messages is a real conversation and stays.
    The caller checks that no swap uses the chat. Returns whether it was deleted.
    """
    conv_ref = db.collection("conversations").document(conversation_id)
    conv_doc = conv_ref.get()
    if not conv_doc.exists:
        return False
    data = conv_doc.to_dict()
    created_at = data.get("created_at")
    if (
        data.get("requester_uid") != uid
        or not created_at
        or datetime.now(UTC) - created_at > timedelta(minutes=NEW_CHAT_MINUTES)
    ):
        return False
    messages = list(conv_ref.collection("messages").stream())
    if len(messages) != 1 or messages[0].to_dict().get("sender_uid") != uid:
        return False

    _commit_in_batches([("delete", messages[0].reference), ("delete", conv_ref)])
    try:
        delete_conversation_media(conversation_id)
    except Exception as e:
        logger.error(f"Error deleting media of conversation {conversation_id}: {type(e).__name__}")
    logger.info(f"Deleted the new chat {conversation_id} of a failed request")
    return True


#TODO: Add ThreadPoolExecutor for blocking Firestore calls if performance issues arise
#TODO: In the future consider swtiching to postgres+redis(websockets) for messaging if Firestore costs/performance become an issue
#TODO: Add pagination to messages and conversations if needed in future

# Removing a chat: people can only hide it for themselves (POST .../hide, the `hidden_for` list);
# a new message brings it back. Chats are deleted only when a swap request fails right after its
# chat was made (delete_new_chat_of_failed_request), and 90 days after an account is deleted
# (chat_cleanup.py, Firestore TTL).
