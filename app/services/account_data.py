"""
Everything we hold about one user: export it (right of access and portability), close the account
when it's deleted, and delete it for good after the keep period.

Used by "Delete my account" (DELETE /api/users/me) and by the admin endpoints
(GET /api/admin/users/{id}/export, POST /api/admin/users/{id}/delete), so both always cover
the same data. Table names come from fixed lists below, never from a request.

Deleting an account closes it (close_account): what other people saw of them goes (listings,
photos, favourites, wishlists, open swaps; chats in chat_cleanup.py), and the record is kept hidden
(users.deleted_at) with their name, email, phone, reviews, reports, bans and finished swaps, so fraud
can be recognised. Deleting it for good (within 2 years, as the privacy policy says) is done by hand.
"""

import asyncio
import json
from datetime import datetime, timezone

from fastapi.encoders import jsonable_encoder

from app.constants import LISTING_CATEGORIES
from app.services.chat_status import update_chat_status

# Listing ids owned by user $1, across every category
OWN_LISTING_IDS_SQL = " UNION ALL ".join(
    f"SELECT listing_id FROM {category} WHERE owner_firebase_uid = $1" for category in LISTING_CATEGORIES
)

# Export: section name -> query for user $1. Other people's ids are left out where they would
# reveal who did something to this user (who reported them).
EXPORT_QUERIES = {
    "favorites": "SELECT * FROM favorites WHERE owner_firebase_uid = $1 ORDER BY created_at",
    "photos": "SELECT * FROM images WHERE owner_firebase_uid = $1 ORDER BY created_at",
    "wishlists": "SELECT * FROM wishlists WHERE owner_firebase_uid = $1",
    "wishlist_matches": (
        "SELECT * FROM wishlist_matches WHERE giver_firebase_uid = $1 OR wanter_firebase_uid = $1"
    ),
    "swaps": """
        SELECT c.*, (SELECT json_agg(l.*) FROM swap_legs l WHERE l.chain_id = c.chain_id) AS legs
        FROM swap_chains c
        WHERE EXISTS (SELECT 1 FROM swap_legs l WHERE l.chain_id = c.chain_id
                      AND (l.from_user = $1 OR l.to_user = $1))
        ORDER BY c.created_at
    """,
    "reviews_written": "SELECT * FROM reviews WHERE reviewer_uid = $1 ORDER BY created_at",
    "reviews_received": "SELECT * FROM reviews WHERE reviewee_uid = $1 ORDER BY created_at",
    "reports_made": "SELECT * FROM reports WHERE reporter_uid = $1 ORDER BY created_at",
    "reports_about_them": """
        SELECT id, reported_uid, reported_listing_id, reported_swap_id, report_type, status, created_at
        FROM reports WHERE reported_uid = $1 ORDER BY created_at
    """,
    "bank_checks": "SELECT * FROM bank_checks WHERE user_uid = $1 ORDER BY created_at",
    "moderation_history": """
        SELECT action, reason, created_at FROM admin_actions
        WHERE target_type = 'user' AND target_id = $1 ORDER BY created_at
    """,
}


def _rows(records) -> list[dict]:
    rows = []
    for record in records:
        row = dict(record)
        for key, value in row.items():
            if isinstance(value, str) and key in ("legs", "details") and value[:1] in "[{":
                row[key] = json.loads(value)
        rows.append(row)
    return rows


def _conversations_of(uid: str) -> list[dict]:
    """The user's chats from Firestore, with every message (blocking: run in a thread)."""
    from app.api.messaging import db

    conversations = []
    for conv in db.collection("conversations").where("participants", "array_contains", uid).stream():
        messages = [
            {"id": m.id, **m.to_dict()}
            for m in conv.reference.collection("messages").order_by("created_at").stream()
        ]
        conversations.append({"id": conv.id, **conv.to_dict(), "messages": messages})
    return conversations


async def export_user_data(conn, uid: str) -> dict | None:
    """Everything about this user as plain JSON, or None if there's no such user."""
    account = await conn.fetchrow("SELECT * FROM users WHERE owner_firebase_uid = $1", uid)
    if not account:
        return None

    data = {
        "exported_at": datetime.now(timezone.utc),
        "user_id": uid,
        "account": dict(account),
        "listings": {
            category: _rows(await conn.fetch(
                f"SELECT * FROM {category} WHERE owner_firebase_uid = $1 ORDER BY created_at", uid
            ))
            for category in LISTING_CATEGORIES
        },
    }
    for section, query in EXPORT_QUERIES.items():
        data[section] = _rows(await conn.fetch(query, uid))
    data["conversations"] = await asyncio.to_thread(_conversations_of, uid)
    return jsonable_encoder(data)


CLOSED_ACCOUNT_CANCEL_REASON = "The other member deleted their account"


async def close_account(conn, uid: str) -> dict | None:
    """Close a deleted account in one transaction: remove what others saw, keep the record hidden.

    Removed: listings, listing photos (rows; the caller deletes the files from storage with the
    returned URLs), favourites (theirs and others' of their listings), wishlists and their matches,
    profile photo and social links. Open swaps are cancelled.
    Kept, hidden (up to 2 years): name, email, phone, reviews they wrote and received,
    reports, bans, finished swaps, bank checks. Firestore chats are not touched here (chat_cleanup.py).

    Returns what was removed, or None if there's no open account with this id.
    """
    async with conn.transaction():
        if not await conn.fetchval(
            "SELECT 1 FROM users WHERE owner_firebase_uid = $1 AND deleted_at IS NULL FOR UPDATE", uid
        ):
            return None
        photo_urls = [r["public_url"] for r in await conn.fetch(
            "SELECT public_url FROM images WHERE owner_firebase_uid = $1", uid
        )]
        profile_photo = await conn.fetchval(
            "SELECT profile_image FROM users WHERE owner_firebase_uid = $1", uid
        )
        listings = await conn.fetchval(f"SELECT COUNT(*) FROM ({OWN_LISTING_IDS_SQL}) l", uid)

        # Other people's favourites and wishlist matches of their listings (no foreign key)
        await conn.execute(f"DELETE FROM favorites WHERE listing_id IN ({OWN_LISTING_IDS_SQL})", uid)
        await conn.execute(
            "DELETE FROM wishlist_matches WHERE giver_firebase_uid = $1 OR wanter_firebase_uid = $1", uid
        )
        for table in ("favorites", "wishlists", "images", *LISTING_CATEGORIES):
            await conn.execute(f"DELETE FROM {table} WHERE owner_firebase_uid = $1", uid)

        cancelled_ids = [row["chain_id"] for row in await conn.fetch(
            """
            UPDATE swap_chains
            SET status = 'cancelled', cancelled_at = NOW(), cancelled_by = $1, cancel_reason = $2,
                updated_at = NOW()
            WHERE status IN ('pending', 'accepted')
              AND chain_id IN (SELECT chain_id FROM swap_legs WHERE from_user = $1 OR to_user = $1)
            RETURNING chain_id
            """,
            uid, CLOSED_ACCOUNT_CANCEL_REASON,
        )]
        cancelled = len(cancelled_ids)
        await conn.execute(
            """
            UPDATE users
            SET deleted_at = NOW(), updated_at = NOW(), profile_image = NULL, is_admin = FALSE,
                linkedin_url = NULL, instagram_id = NULL, facebook_id = NULL
            WHERE owner_firebase_uid = $1
            """,
            uid,
        )

    await update_chat_status(conn, cancelled_ids)
    return {
        "listings": listings,
        "photos": len(photo_urls),
        "photo_urls": photo_urls,
        "profile_photo": profile_photo,  # the caller deletes it (profile_photo_service) if uploaded
        "swaps_cancelled": cancelled,
    }

