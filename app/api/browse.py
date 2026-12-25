import json
import logging
import math
import time
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request

from app.constants import CATEGORY_NOT_OPEN, LISTING_CATEGORIES, LIVE_CATEGORIES, OFFER_TYPE_CATEGORIES
from app.database.connection import get_pool_from_request
from app.middleware.rate_limit import limiter
from app.models.listing_registry import LISTING_MODELS
from app.services.listing_privacy import PRIVATE_LISTING_FIELDS
from app.services.moderation import not_from_banned_owner_sql
from app.utils.cdn_auth import cdn_url_sql

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

router = APIRouter()

# Offer filter -> the offer types that match it. "Free or swap" listings match both.
OFFER_FILTERS = {
    "swap": ["swap", "swap_or_free"],
    "free": ["free", "swap_or_free"],
}

# Near the user: same city 1, same country 2, the rest 3 ($1 = city, $2 = country)
NEARNESS_SQL = """
    CASE
        WHEN $1::text IS NOT NULL AND LOWER(city) = LOWER($1) THEN 1
        WHEN $2::text IS NOT NULL AND (LOWER(country) = LOWER($2) OR UPPER(country) = UPPER($2)) THEN 2
        ELSE 3
    END"""

# Sort option -> ORDER BY. listing_id last so paging is stable when the dates are equal.
SORTS = {
    "featured": "nearness, created_at DESC, listing_id",  # nearest first, newest within each
    "newest": "created_at DESC, listing_id",
    "guests": "max_guests DESC NULLS LAST, created_at DESC, listing_id",
}

MAX_IDS = 200


def get_client_country(request: Request) -> str | None:
    """Extract client country code from cloud proxy headers (Cloudflare, GCP, AWS)."""
    return (
        request.headers.get("CF-IPCountry")
        or request.headers.get("X-Client-Geo-Country")
        or request.headers.get("CloudFront-Viewer-Country")
        or request.headers.get("X-Country-Code")
    )


def _listings_sql(categories: list[str]) -> str:
    """Published listings with at least one photo, from these categories, in one shape.

    Listings without a photo are never shown, so they aren't counted either.
    Categories without an offer type count as "swap"; without max_guests, as unknown.
    """
    parts = []
    for cat in categories:
        fields = LISTING_MODELS[cat].response.model_fields
        offer_type = "l.offer_type" if cat in OFFER_TYPE_CATEGORIES else "'swap'"
        max_guests = "l.max_guests" if "max_guests" in fields else "NULL::int"
        parts.append(
            f"SELECT '{cat}' AS listing_category, l.listing_id, l.city, l.country, l.created_at, "
            f"{offer_type} AS offer_type, {max_guests} AS max_guests, to_jsonb(l.*) AS data "
            f"FROM {cat} l "
            f"WHERE l.status = 'published' AND {not_from_banned_owner_sql('l')} "
            f"AND EXISTS (SELECT 1 FROM images i WHERE i.listing_id = l.listing_id)"
        )
    return " UNION ALL ".join(parts)


def _filters_sql(offer_param: str, ids_param: str) -> str:
    """Offer types allowed (NULL = any) and only these listing ids (NULL = any)."""
    return (
        f"({offer_param}::text[] IS NULL OR offer_type = ANY({offer_param})) "
        f"AND ({ids_param}::uuid[] IS NULL OR listing_id = ANY({ids_param}))"
    )


@router.get("/browse")
@limiter.limit("30/minute")
async def browse_homes(
    request: Request,
    category: str | None = Query(None),  # one of LISTING_CATEGORIES, or None/"all" for the live ones
    user_city: str | None = Query(None, description="User's city for location sorting"),
    user_country: str | None = Query(None, description="User's country for location sorting"),
    offer: Literal["all", "swap", "free"] = Query(
        "all", description="swap: owner takes a swap. free: can be taken for free. 'Free or swap' matches both"
    ),
    sort: Literal["featured", "newest", "guests"] = Query("featured"),
    ids: list[UUID] | None = Query(
        None, max_length=MAX_IDS, description="Only these listings (e.g. the user's favourites)"
    ),
    page: int = Query(1, ge=1, description="Page number (starts at 1)"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page (max 100)"),
):
    """
    Browse available listings (status 'published') one page at a time.
    Paused, swapped, given and lent listings are never shown here.

    Filtering, sorting and the total count are done here, so the site only loads the page it
    shows. "all" means the live categories (LIVE_CATEGORIES); another category is refused.
    Featured order: same city, then same country (parameter or cloud edge geo header), then
    the rest of the world.
    """
    selected_category = category.lower() if category else "all"
    if selected_category != "all" and selected_category not in LISTING_CATEGORIES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid category. Must be 'all' or one of: {', '.join(LISTING_CATEGORIES)}.",
        )
    if selected_category != "all" and selected_category not in LIVE_CATEGORIES:
        raise HTTPException(status_code=400, detail=CATEGORY_NOT_OPEN)
    categories = LIVE_CATEGORIES if selected_category == "all" else [selected_category]

    tick = time.time()
    try:
        offset = (page - 1) * page_size
        target_city = user_city.strip() if user_city else None
        target_country = user_country.strip() if user_country else get_client_country(request)
        offer_types = OFFER_FILTERS.get(offer)

        logger.info(
            f"Browse {selected_category}: page={page}, page_size={page_size}, offer={offer}, "
            f"sort={sort}, ids={len(ids) if ids is not None else None}, "
            f"target_city={target_city}, target_country={target_country}"
        )

        listings_sql = _listings_sql(categories)
        query_count = f"""
            WITH combined AS ({listings_sql})
            SELECT COUNT(*) FROM combined WHERE {_filters_sql("$1", "$2")}
        """
        query_listings = f"""
            WITH combined AS ({listings_sql}),
            page AS (
                SELECT *, row_number() OVER (ORDER BY {SORTS[sort]}) AS pos
                FROM (SELECT *, {NEARNESS_SQL} AS nearness FROM combined) ranked
                WHERE {_filters_sql("$3", "$4")}
                ORDER BY pos
                LIMIT $5 OFFSET $6
            )
            SELECT
                p.listing_category,
                p.data,
                json_agg(
                    json_build_object(
                        'id', i.listing_id,
                        'public_url', i.public_url,
                        'cdn_url', {cdn_url_sql()},
                        'tag', i.tag,
                        'caption', i.caption,
                        'is_hero', i.is_hero,
                        'sort_order', i.sort_order
                    ) ORDER BY i.is_hero DESC
                ) AS images
            FROM page p
            INNER JOIN images i ON i.listing_id = p.listing_id
            GROUP BY p.pos, p.listing_category, p.data
            ORDER BY p.pos
        """
        async with get_pool_from_request(request).acquire() as conn:
            total_count = await conn.fetchval(query_count, offer_types, ids) or 0
            rows = await conn.fetch(
                query_listings, target_city, target_country, offer_types, ids, page_size, offset
            )

        listings = []
        for row in rows:
            data = row["data"]
            if isinstance(data, str):
                data = json.loads(data)
            images = row["images"]
            if isinstance(images, str):
                images = json.loads(images)
            cat_name = row["listing_category"]
            validated = LISTING_MODELS[cat_name].response.model_validate({**data, "images": images})
            listing = validated.model_dump(by_alias=True, exclude=PRIVATE_LISTING_FIELDS)
            listing["category"] = cat_name
            listings.append(listing)

        logger.info(f"Browse {selected_category} took {time.time() - tick:.2f}s - returned {len(listings)} items")

        total_pages = math.ceil(total_count / page_size) if total_count > 0 else 0
        return {
            "category": selected_category,
            "listings": listings,
            "pagination": {
                "page": page,
                "page_size": page_size,
                "total_items": total_count,
                "total_pages": total_pages,
                "has_next": page < total_pages,
                "has_previous": page > 1,
            },
        }

    except Exception as e:
        logger.error(f"Error in browse: {type(e).__name__}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to browse listings. Please try again.")
