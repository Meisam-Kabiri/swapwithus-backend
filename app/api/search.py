"""
One search box over all categories in the first version (books, clothes, caravans, others).

Postgres does the searching with the search_vector and search_text columns from migration
e1f2a3b4c5d6 (rebuilt in b4c5d6e7f8a9 to hold the country name too): word search on the
title, details, country name and description, plus typo-tolerant matching on the title,
details and country name ("finlnd" still finds Finland). Like browse, only available listings with a photo from
owners who aren't banned are shown, without private fields.
"""
import json
import logging
import math

from fastapi import APIRouter, HTTPException, Query, Request

from app.constants import CATEGORY_NOT_OPEN, LIVE_CATEGORIES, SEARCH_CATEGORIES
from app.database.connection import get_pool_from_request
from app.middleware.rate_limit import limiter
from app.models.listing_registry import LISTING_MODELS
from app.services.listing_privacy import PRIVATE_LISTING_FIELDS
from app.services.moderation import not_from_banned_owner_sql
from app.utils.cdn_auth import cdn_url_sql

logger = logging.getLogger(__name__)

router = APIRouter()

# How close a word must be to count as a typo match (0 to 1). "oversised" scores 0.6
# against "oversized"; unrelated words score near 0.
TYPO_THRESHOLD = 0.5


def _search_sql(categories: tuple[str, ...]) -> str:
    """Matches from each category, best first, with their photos and the total count.
    $1 the search text, $2 page size, $3 offset."""
    matches = " UNION ALL ".join(
        f"""
        SELECT '{cat}' AS listing_category, l.listing_id, l.created_at,
               to_jsonb(l.*) - 'search_vector' - 'search_text' AS data,
               ts_rank(l.search_vector, q.words) + word_similarity(q.raw, l.search_text) AS score
        FROM {cat} l, q
        WHERE l.status = 'published' AND {not_from_banned_owner_sql('l')}
          AND (l.search_vector @@ q.words OR q.raw <% l.search_text)
        """
        for cat in categories
    )
    return f"""
        WITH q AS (SELECT websearch_to_tsquery('english', $1) AS words, lower($1) AS raw),
        matches AS ({matches})
        SELECT
            m.listing_category,
            m.data,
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
            ) AS images,
            COUNT(*) OVER () AS total
        FROM matches m
        INNER JOIN images i ON i.listing_id = m.listing_id
        GROUP BY m.listing_id, m.listing_category, m.data, m.score, m.created_at
        ORDER BY m.score DESC, m.created_at DESC
        LIMIT $2 OFFSET $3;
    """


@router.get("/search")
@limiter.limit("30/minute")
async def search_listings(
    request: Request,
    q: str = Query(..., min_length=2, max_length=100, description="What to search for, e.g. 'oversized'"),
    category: str | None = Query(None, description="Only this category; all of them if left out"),
    page: int = Query(1, ge=1, description="Page number (starts at 1)"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page (max 100)"),
):
    """Search available listings by words in the title, details (brand, fit, author...) and
    description. Small typos still match. Best matches first, then newest."""
    query_text = q.strip()
    if len(query_text) < 2:
        raise HTTPException(status_code=422, detail="Search needs at least 2 characters.")

    if category is None or category.lower() == "all":
        categories = tuple(c for c in SEARCH_CATEGORIES if c in LIVE_CATEGORIES)
    elif category.lower() in SEARCH_CATEGORIES and category.lower() not in LIVE_CATEGORIES:
        raise HTTPException(status_code=400, detail=CATEGORY_NOT_OPEN)
    elif category.lower() in SEARCH_CATEGORIES:
        categories = (category.lower(),)
    else:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid category. Must be 'all' or one of: {', '.join(SEARCH_CATEGORIES)}.",
        )

    offset = (page - 1) * page_size
    try:
        async with get_pool_from_request(request).acquire() as conn:
            async with conn.transaction():
                # Only for this search; the default (0.6) misses common typos
                await conn.execute(f"SET LOCAL pg_trgm.word_similarity_threshold = {TYPO_THRESHOLD}")
                rows = await conn.fetch(_search_sql(categories), query_text, page_size, offset)
    except Exception as e:
        logger.error(f"Error in search: {type(e).__name__}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Search failed. Please try again.")

    listings = []
    for row in rows:
        data = row["data"]
        if isinstance(data, str):
            data = json.loads(data)
        images = row["images"]
        if isinstance(images, str):
            images = json.loads(images)
        cat = row["listing_category"]
        model = LISTING_MODELS[cat].response.model_validate({**data, "images": images})
        item = model.model_dump(by_alias=True, exclude=PRIVATE_LISTING_FIELDS)
        item["category"] = cat
        listings.append(item)

    # The total comes with each row (so a page past the end reports 0)
    total_items = rows[0]["total"] if rows else 0

    total_pages = math.ceil(total_items / page_size) if total_items else 0
    logger.info(f"Search in {','.join(categories)}: {len(listings)} of {total_items} results")
    return {
        "query": query_text,
        "category": category.lower() if category else "all",
        "listings": listings,
        "pagination": {
            "page": page,
            "page_size": page_size,
            "total_items": total_items,
            "total_pages": total_pages,
            "has_next": page < total_pages,
            "has_previous": page > 1,
        },
    }

