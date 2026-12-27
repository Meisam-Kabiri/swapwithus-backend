import asyncio
import logging

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse

from app.database.connection import get_pool_from_request
from app.database.query_builder import QueryBuilder
from app.constants import ACCOUNT_HAS_NO_EMAIL, LISTING_CATEGORIES, LIVE_CATEGORIES, PHOTO_ONLY_BY_UPLOAD
from app.services.moderation import ACTIVE_BAN_SQL, not_from_banned_owner_sql
from app.services.swap_chain_service import status_after_completion
from app.middleware.auth import (FirebaseUser, extract_firebase_user_uid, get_firebase_user,
                                 get_optional_firebase_uid)
from app.middleware.rate_limit import limiter
from app.models.user import UserCreate, UserUpdate
from app.services.account_data import close_account
from app.services.chat_cleanup import close_chats_of_deleted_user
from app.services.gcp_image_service import delete_all_images_from_storage
from app.services.profile_photo_service import (delete_profile_photo, is_link_to, photo_link,
                                                upload_profile_photo)
from app.services.listing_privacy import can_view_full_identity, first_name_only
from app.utils.cdn_auth import cdn_url_sql
from app.utils.image_check import check_image

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


# IDs of every listing a user owns, in all category tables ($1 = the user's uid)
router = APIRouter(prefix="/users", tags=["users"])


@router.get("/me")
@limiter.limit("100/minute")
async def get_my_user_data(
    request: Request,
    firebase_user: FirebaseUser = Depends(get_firebase_user),
):
    """
    Get current user's own profile data
    UID is extracted from Firebase token, not from URL

    Also keeps users.is_email_verified in step with the token: it is saved at sign-up and
    otherwise never changes, but Firebase marks an email verified later (verification link,
    password reset link) and unverified again after an email change.
    """
    query = """
        SELECT owner_firebase_uid, email, name, profile_image, phone_country_code, phone_number,
               linkedin_url, instagram_id, facebook_id, languages, created_at, updated_at,
               is_email_verified
        FROM users
        WHERE owner_firebase_uid = $1
    """
    async with get_pool_from_request(request).acquire() as conn:
        user_row = await conn.fetchrow(query, firebase_user.uid)
        if not user_row:
            raise HTTPException(status_code=404, detail="User not found")
        if user_row["is_email_verified"] != firebase_user.email_verified:
            await conn.execute(
                "UPDATE users SET is_email_verified = $1 WHERE owner_firebase_uid = $2",
                firebase_user.email_verified,
                firebase_user.uid,
            )
        return {
            **dict(user_row),
            "profile_image": await photo_link(user_row["profile_image"]),
            "is_email_verified": firebase_user.email_verified,
        }


@router.patch("/me")
@limiter.limit("10/minute")
async def update_my_user_data(
    request: Request,
    user: UserUpdate,
    firebase_user: FirebaseUser = Depends(get_firebase_user),
):
    """
    Update current user's own profile data
    UID is extracted from Firebase token, not from URL

    All 8 fields must be sent (see UserUpdate); an empty field clears it.
    The photo is set by POST /me/photo. Here it may only stay as it is, be cleared, or be
    the person's own Google/Facebook photo from their token: any other address is refused.
    """
    uid = firebase_user.uid
    query = """
        UPDATE users
        SET
            name = $1,
            phone_country_code = $2,
            phone_number = $3,
            linkedin_url = $4,
            instagram_id = $5,
            facebook_id = $6,
            profile_image = $7,
            languages = $8,
            updated_at = NOW()
        WHERE owner_firebase_uid = $9
    """
    logger.info(f"Updating profile of user {uid}")

    try:
        async with get_pool_from_request(request).acquire() as conn:
            old_photo = await conn.fetchval(
                "SELECT profile_image FROM users WHERE owner_firebase_uid = $1", uid
            )
            new_photo = user.profile_image
            if new_photo == old_photo or is_link_to(new_photo, old_photo):
                new_photo = old_photo  # unchanged (the frontend sends back what it was shown)
            elif new_photo is not None and new_photo != firebase_user.picture:
                raise HTTPException(status_code=422, detail=PHOTO_ONLY_BY_UPLOAD)
            result = await conn.execute(
                query,
                user.name,
                user.phone_country_code,
                user.phone_number,
                user.linkedin_url,
                user.instagram_id,
                user.facebook_id,
                new_photo,
                user.languages,
                uid,
            )
            if result == "UPDATE 0":
                raise HTTPException(status_code=404, detail="User not found")
        if new_photo != old_photo:
            await delete_profile_photo(old_photo)

        logger.info(f"Successfully updated user: {uid}")
        return JSONResponse(status_code=200, content={"message": "User updated successfully"})

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating user {uid}: {type(e).__name__}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to update user. Please try again.")

     
@router.post("/me/photo")
@limiter.limit("10/hour")
async def upload_my_photo(
    request: Request,
    photo: UploadFile = File(...),
    uid: str = Depends(extract_firebase_user_uid),
):
    """Upload a new profile photo (JPEG/PNG under 5 MB). Replaces and deletes an uploaded one."""
    check_image(photo)
    pool = get_pool_from_request(request)
    async with pool.acquire() as conn:
        old_photo = await conn.fetchval(
            "SELECT profile_image FROM users WHERE owner_firebase_uid = $1", uid
        )
    try:
        new_photo = await upload_profile_photo(photo)
    except Exception as e:
        logger.error(f"Profile photo upload failed for {uid}: {type(e).__name__}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to upload photo. Please try again.")
    try:
        async with pool.acquire() as conn:
            result = await conn.execute(
                "UPDATE users SET profile_image = $1, updated_at = NOW() WHERE owner_firebase_uid = $2",
                new_photo, uid,
            )
    except Exception as e:
        logger.error(f"Saving profile photo failed for {uid}: {type(e).__name__}: {e}", exc_info=True)
        await delete_profile_photo(new_photo)
        raise HTTPException(status_code=500, detail="Failed to upload photo. Please try again.")
    if result == "UPDATE 0":
        await delete_profile_photo(new_photo)
        raise HTTPException(status_code=404, detail="User not found")
    await delete_profile_photo(old_photo)
    return {"profileImage": await photo_link(new_photo)}


@router.delete("/me/photo")
@limiter.limit("20/hour")
async def remove_my_photo(
    request: Request,
    uid: str = Depends(extract_firebase_user_uid),
):
    """Remove the profile photo (uploaded or Google/Facebook): the site shows the first letter."""
    async with get_pool_from_request(request).acquire() as conn:
        old_photo = await conn.fetchval(
            "UPDATE users u SET profile_image = NULL, updated_at = NOW()"
            " FROM (SELECT profile_image FROM users WHERE owner_firebase_uid = $1) old"
            " WHERE u.owner_firebase_uid = $1 RETURNING old.profile_image",
            uid,
        )
    await delete_profile_photo(old_photo)
    return {"profileImage": None}


@router.get("/{uid}")
@limiter.limit("100/minute")
async def get_user_data(
    uid: str,
    request: Request,
    viewer_uid: str | None = Depends(get_optional_firebase_uid),
):
    """
    Get another user's PUBLIC profile data (for viewing their listings)
    Returns limited public information + stats calculated from reviews.
    Full name only for the user themselves and the other side of an accepted swap; everyone
    else gets the first name. The photo and the LinkedIn link are shown to any logged-in member
    (a face builds trust before a swap; decided 2026-12-27; LinkedIn shows the full name, so the
    same rule), never to logged-out visitors. Member since and email verified: everyone.
    """
    async with get_pool_from_request(request).acquire() as conn:
        # Get basic user info
        user_row = await conn.fetchrow(
            "SELECT owner_firebase_uid, name, profile_image, languages, linkedin_url, created_at,"
            " is_email_verified FROM users"
            " WHERE owner_firebase_uid = $1 AND deleted_at IS NULL",  # a deleted account has no profile
            uid
        )
        if not user_row:
            raise HTTPException(status_code=404, detail="User not found")

        # Calculate stats dynamically from reviews table
        stats_row = await conn.fetchrow(
            """
            SELECT
                COUNT(*) FILTER (WHERE kind = 'review')::INTEGER as total_reviews,
                COALESCE(AVG(rating) FILTER (WHERE kind = 'review'), 0)::DECIMAL(3,2) as average_rating,
                COUNT(*) FILTER (WHERE kind = 'thanks')::INTEGER as total_thanks
            FROM reviews
            WHERE reviewee_uid = $1
            """,
            uid
        )

        # Completed swaps the user took part in, and items they gave away for free
        # (a gift is a completed chain with one leg, where this user is the giver)
        swaps_row = await conn.fetchrow(
            """
            WITH mine AS (
                SELECT c.chain_id,
                       (SELECT COUNT(*) FROM swap_legs x WHERE x.chain_id = c.chain_id) AS legs,
                       bool_or(l.from_user = $1) AS gave
                FROM swap_chains c JOIN swap_legs l ON l.chain_id = c.chain_id
                WHERE c.status = 'completed' AND (l.from_user = $1 OR l.to_user = $1)
                GROUP BY c.chain_id
            )
            SELECT COUNT(*) FILTER (WHERE legs > 1)::INTEGER AS total_swaps,
                   COUNT(*) FILTER (WHERE legs = 1 AND gave)::INTEGER AS items_given
            FROM mine
            """,
            uid
        )

        # Build response with camelCase field names
        total_reviews = stats_row["total_reviews"] if stats_row else 0
        average_rating = float(stats_row["average_rating"]) if stats_row and stats_row["average_rating"] else 0.0
        total_swaps = swaps_row["total_swaps"] if swaps_row else 0
        items_given = swaps_row["items_given"] if swaps_row else 0
        total_thanks = stats_row["total_thanks"] if stats_row else 0
        trust_score = int((average_rating * 10) + total_reviews) if average_rating > 0 else 0

        show_full_identity = await can_view_full_identity(conn, viewer_uid, uid)

        user_data = {
            "owner_firebase_uid": user_row["owner_firebase_uid"],
            "name": user_row["name"] if show_full_identity else first_name_only(user_row["name"]),
            "profileImage": await photo_link(user_row["profile_image"]) if viewer_uid else None,
            "languages": user_row["languages"],
            "linkedinUrl": user_row["linkedin_url"] if viewer_uid else None,
            "memberSince": user_row["created_at"].strftime("%Y-%m") if user_row["created_at"] else None,
            "emailVerified": bool(user_row["is_email_verified"]),
            "totalReviews": total_reviews,
            "averageRating": average_rating,
            "totalSwapsCompleted": total_swaps,
            "itemsGiven": items_given,  # given away for free
            "totalThanks": total_thanks,  # thank-you notes received
            "trustScore": trust_score
        }

        return user_data


@router.get("/{uid}/listings")
@limiter.limit("100/minute")
async def get_user_listings(uid: str, request: Request):
    """
    Get all public listings for a specific user
    Returns listings from the live categories (homes and caravans aren't open yet)
    """
    try:
        async with get_pool_from_request(request).acquire() as conn:
            # Get listings from all category tables. Only public columns: never the address
            all_listings = []
            for category in LIVE_CATEGORIES:  # homes and caravans aren't open yet
                rows = await conn.fetch(
                    f"""
                    SELECT listing_id, '{category}' as category, title, city, country, created_at, status,
                           (SELECT {cdn_url_sql('public_url')} FROM images WHERE listing_id = l.listing_id AND is_hero = TRUE LIMIT 1) as hero_image_url
                    FROM {category} l
                    -- available ones and the history (swapped, given, lent), not paused or drafts
                    WHERE owner_firebase_uid = $1 AND status IN ('published', 'swapped', 'given', 'lent')
                      AND {not_from_banned_owner_sql('l')}
                    ORDER BY created_at DESC
                    """,
                    uid,
                )
                for row in rows:
                    listing_dict = dict(row)
                    listing_dict["listingId"] = str(listing_dict.pop("listing_id"))
                    # camelCase like listingId: the profile page reads heroImageUrl (it showed
                    # "No image" on every card while this was sent as hero_image_url)
                    listing_dict["heroImageUrl"] = listing_dict.pop("hero_image_url")
                    all_listings.append(listing_dict)

            # Items this user gave in a completed swap whose listing they deleted since: only the
            # line ("Red dress, Clothes, given"), from the title saved on the swap. No photo or place
            listing_gone = " AND ".join(
                f"NOT EXISTS (SELECT 1 FROM {c} WHERE listing_id = l.listing_id)" for c in LISTING_CATEGORIES
            )
            past = await conn.fetch(
                f"""
                SELECT l.listing_id, l.category, l.listing_title, c.completed_at,
                       (SELECT COUNT(*) FROM swap_legs x WHERE x.chain_id = c.chain_id) AS legs
                FROM swap_legs l JOIN swap_chains c ON c.chain_id = l.chain_id
                WHERE c.status = 'completed' AND l.from_user = $1 AND {listing_gone}
                  AND NOT EXISTS (SELECT 1 FROM users u WHERE u.owner_firebase_uid = $1 AND {ACTIVE_BAN_SQL})
                """,
                uid,
            )
            for row in past:
                status = status_after_completion(row["category"], row["legs"], None)
                if status == "published":  # a home or caravan stay: not an item that changed hands
                    continue
                all_listings.append({
                    "listingId": str(row["listing_id"]),
                    "category": row["category"],
                    "title": row["listing_title"],
                    "city": None,
                    "country": None,
                    "created_at": row["completed_at"],
                    # a deleted book's loan setting is gone with it, so it counts as swapped or given
                    "status": status,
                    "heroImageUrl": None,
                    "deleted": True,  # the listing page no longer exists: show the line, no link
                })

            # Sort all listings by created_at desc
            all_listings.sort(key=lambda x: x["created_at"], reverse=True)

            # Convert datetime to ISO string
            for listing in all_listings:
                if listing.get("created_at"):
                    listing["created_at"] = listing["created_at"].isoformat()

            return JSONResponse(status_code=200, content={"listings": all_listings})

    except Exception as e:
        logger.error(f"Error fetching listings for user {uid}: {type(e).__name__}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch user listings. Please try again.")


@router.post("")
@limiter.limit("5/hour")
async def create_user(
    request: Request,
    user: UserCreate,
    firebase_user: FirebaseUser = Depends(get_firebase_user),
):
    """
    Create a new user account.

    Called after Firebase signup (email/password, Google, or Facebook).
    Verifies Firebase token and creates user record in database.
    The UID, email and verified status come from the token, never the request.
    """
    if not firebase_user.email:
        raise HTTPException(400, ACCOUNT_HAS_NO_EMAIL)

    try:
        user_dict = user.model_dump()
        user_dict["owner_firebase_uid"] = firebase_user.uid
        user_dict["email"] = firebase_user.email
        user_dict["is_email_verified"] = firebase_user.email_verified
        # The starting photo is the Google/Facebook one from the token (none for a password
        # account), copied once; after that only /me/photo changes it (decided 2026-12-27)
        user_dict["profile_image"] = firebase_user.picture

        # Build insert query. Safe to call again: a second sign-up (Google sign-up clicked
        # twice, a retry after a network error) changes nothing and answers 200, not 500.
        insert_query, insert_values = QueryBuilder.build_insert_query(user_dict, "users")
        insert_query += " ON CONFLICT (owner_firebase_uid) DO NOTHING RETURNING owner_firebase_uid"

        # Execute with pool
        async with get_pool_from_request(request).acquire() as conn:
            created = await conn.fetchval(insert_query, *insert_values)
        if not created:
            return JSONResponse(
                status_code=200,
                content={"uid": firebase_user.uid, "message": "User already exists"},
            )

        logger.info("New user UID from DB: %s", user_dict.get("owner_firebase_uid"))
        return JSONResponse(
            status_code=201,
            content={
                "uid": user_dict.get("owner_firebase_uid"),
                "message": "User created successfully",
            },
        )
    except Exception as e:
        logger.error(f"Error creating user: {type(e).__name__}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to create user. Please try again.")


@router.delete("/me")
@limiter.limit("3/hour")
async def delete_my_account(
    request: Request,
    uid: str = Depends(extract_firebase_user_uid),
):
    """Delete the logged-in user's account (UID from the Firebase token).

    The account is closed, not erased: listings, photos, favourites, wishlists and open swaps go,
    chats close, and the record is kept hidden (see account_data.py).
    The frontend deletes the Firebase login afterwards. Calling it again is harmless.
    """
    try:
        async with get_pool_from_request(request).acquire() as conn:
            # None: no account row (sign-up never finished); False: already deleted (e.g. a retry)
            is_open = await conn.fetchval(
                "SELECT deleted_at IS NULL FROM users WHERE owner_firebase_uid = $1", uid
            )
            if not is_open:
                logger.info(f"User {uid} not in database or already deleted, nothing to do")
                return JSONResponse(
                    status_code=200,
                    content={"message": "User not in database but deleted successfully"},
                )

            # Chats first: if Firestore fails, nothing is deleted and the user can simply retry
            try:
                await asyncio.to_thread(close_chats_of_deleted_user, uid)
            except Exception as e:
                logger.error(f"Closing chats of {uid} failed: {type(e).__name__}: {e}", exc_info=True)
                raise HTTPException(
                    status_code=503, detail="Couldn't delete your account. Please try again."
                )

            deleted = await close_account(conn, uid)
            if deleted is None:  # deleted at the same moment by another request
                raise HTTPException(status_code=404, detail="User not found")

            # Delete images from storage after DB transaction
            await delete_all_images_from_storage(deleted["photo_urls"])
            await delete_profile_photo(deleted["profile_photo"])

            logger.info(f"Successfully deleted user and images for userID: {uid}")
            return JSONResponse(
                status_code=200, content={"message": "User and related data deleted successfully"}
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting user {uid}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete user. Please try again.")
