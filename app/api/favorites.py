import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request

from app.constants import LIVE_CATEGORIES
from app.database.connection import get_pool_from_request
from app.database.listing_lookup import find_listing_category
from app.services.moderation import not_from_banned_owner_sql
from app.middleware.auth import extract_firebase_user_uid
from app.middleware.rate_limit import limiter
from app.services.listing_privacy import strip_private_listing_fields
from app.utils.cdn_auth import build_cdn_image_url

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

router = APIRouter(prefix="/favorites", tags=["favorites"])



@router.delete("/{listing_id}")
@limiter.limit("50/minute")
async def remove_favorite(
    request: Request,
    listing_id: str,
    user_id: str = Depends(extract_firebase_user_uid),
):
    logger.info(f"Removing favorite for listing {listing_id}, user {user_id}")
    if not listing_id:
        raise HTTPException(status_code=400, detail="listing_id is required")
    try:
        uuid.UUID(listing_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="listing_id is not valid")

    remove_favorite_query = """
  DELETE FROM favorites
  WHERE owner_firebase_uid = $1 AND listing_id = $2
  """
    async with get_pool_from_request(request).acquire() as conn:
        try:
            await conn.execute(remove_favorite_query, user_id, listing_id)
            return {"message": "Listing removed from favorites"}
        except Exception as e:
            logger.error(f"Error removing favorite: {e}")
            raise HTTPException(status_code=500, detail="Failed to remove favorite")


@router.post("")
@limiter.limit("50/minute")
async def add_favorite(
    request: Request,
    user_id: str = Depends(extract_firebase_user_uid),
):
    body = await request.json()
    listing_id = body.get("listing_id")
    logger.info(f"Adding favorite for listing {listing_id}, user {user_id}")
    if not listing_id:
        raise HTTPException(status_code=400, detail="listing_id is required")
    try:
        uuid.UUID(str(listing_id))
    except ValueError:
        raise HTTPException(status_code=400, detail="listing_id is not valid")

    add_favorite_query = """
  INSERT INTO favorites (owner_firebase_uid, listing_id, category, created_at)
  Values ($1, $2, $3, NOW())
  ON CONFLICT (owner_firebase_uid, listing_id) DO NOTHING
  """
    async with get_pool_from_request(request).acquire() as conn:
        # Which table is the listing in? This also proves it exists.
        category = await find_listing_category(conn, listing_id)
        if category not in LIVE_CATEGORIES:
            raise HTTPException(status_code=404, detail="Listing not found")
        # category is a listing table name (from find_listing_category), safe in the SQL
        owner = await conn.fetchval(f"SELECT owner_firebase_uid FROM {category} WHERE listing_id = $1", listing_id)
        if owner == user_id:
            raise HTTPException(status_code=400, detail="You can't favorite your own listing")
        try:
            await conn.execute(add_favorite_query, user_id, listing_id, category)
            return {"message": "Listing added to favorites"}
        except Exception as e:
            logger.error(f"Error adding favorite: {e}")
            raise HTTPException(status_code=500, detail="Failed to add favorite")


@router.get("")
@limiter.limit("50/minute")
async def get_favorites(
    request: Request,
    user_id: str = Depends(extract_firebase_user_uid),
):
    async with get_pool_from_request(request).acquire() as conn:
        try:
            # One query per category: each favorite row says which table its listing is in
            favorites = []
            for category in LIVE_CATEGORIES:  # favorites of homes and caravans stay hidden
                rows = await conn.fetch(
                    f"""
                    SELECT l.*,
                    f.listing_id,
                    f.created_at AS favorited_at,
                    i.public_url AS hero_image_url
                    FROM favorites f
                    JOIN {category} l ON l.listing_id = f.listing_id
                    LEFT JOIN images i ON i.listing_id = f.listing_id AND i.is_hero = TRUE
                    WHERE f.owner_firebase_uid = $1 AND f.category = '{category}'
                      AND {not_from_banned_owner_sql('l')}
                    """,
                    user_id,
                )
                for row in rows:
                    favorite = strip_private_listing_fields(dict(row))
                    favorite["category"] = category
                    favorites.append(favorite)
            favorites.sort(key=lambda f: f["favorited_at"], reverse=True)  # newest like first
            for favorite in favorites:
                if favorite.get("hero_image_url"):
                    favorite["cdn_url"] = build_cdn_image_url(favorite["hero_image_url"])
            return favorites
        except Exception as e:
            logger.error(f"Error fetching favorites: {e}")
            raise HTTPException(status_code=500, detail="Failed to fetch favorites")
