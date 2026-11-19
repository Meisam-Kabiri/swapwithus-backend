"""
Find which table (category) a listing is in.

Listings live in one table per category. Listing IDs are unique across them, so one query
finds the category. listing_id is each table's primary key, so this is one index lookup per
table, well under a millisecond.
"""
import uuid

from app.constants import LISTING_CATEGORIES

FIND_LISTING_CATEGORY_SQL = " UNION ALL ".join(
    f"SELECT '{category}' FROM {category} WHERE listing_id = $1" for category in LISTING_CATEGORIES
)


def is_uuid(value) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except ValueError:
        return False


async def find_listing_category(conn, listing_id) -> str | None:
    """The listing's category, or None if no listing has this ID (or it isn't a valid ID)."""
    if not is_uuid(listing_id):
        return None
    return await conn.fetchval(FIND_LISTING_CATEGORY_SQL, str(listing_id))
