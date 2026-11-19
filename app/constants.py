"""
Application-wide constants for category management and database configuration.
"""

from typing import Literal, get_args

# Valid listing categories — single source of truth.
# ListingCategory is the typing form (use it for Literal annotations / Pydantic
# fields); LISTING_CATEGORIES is the runtime list, derived from it so the two
# can never drift apart.
ListingCategory = Literal["homes", "books", "clothes", "caravans", "others"]
LISTING_CATEGORIES = list(get_args(ListingCategory))

# What the owner wants in return. Not for homes: homes can't be given away for free.
# (Different from exchange_method, which is how the item gets there: pickup or shipping.)
#   swap          the owner wants something back (the default, what every listing was before)
#   free          just take it
#   swap_or_free  a swap is nice, but it's fine to just take it
OfferType = Literal["swap", "free", "swap_or_free"]
OFFER_TYPE_CATEGORIES = ["books", "clothes", "caravans", "others"]

ACCOUNT_HAS_NO_EMAIL = (
    "Your login didn't share an email address. Please sign up with one, or allow access to it."
)

# Valid table names (includes listings categories + supporting tables)
VALID_TABLE_NAMES = ["homes", "books", "clothes", "caravans", "others", "users", "listings"]

# JSONB fields by table for query builder
JSONB_FIELDS_BY_TABLE = {
    "homes": {"amenities", "car_details"},
    "books": set(),
    "clothes": set(),
    "caravans": set(),
    "others": set(),
    "users": set(),
}

# Listing fields concatenated into the searchable text per category, used by the
# wishlist matcher to keyword-match new listings against active wishlists.
SEARCHABLE_FIELDS_BY_CATEGORY = {
    "books": ["title", "author", "description", "genre_tags"],
    "clothes": ["title", "brand", "color", "material", "description"],
    "caravans": ["title", "make", "model", "description"],
    "homes": ["title", "description"],
    "others": ["title", "item_type", "brand", "model", "description"],
}

# Guard against silent drift: every listing category must have searchable fields,
# otherwise wishlist keyword matching for that category would quietly never match.
_missing_searchable = set(LISTING_CATEGORIES) - set(SEARCHABLE_FIELDS_BY_CATEGORY)
assert not _missing_searchable, (
    f"SEARCHABLE_FIELDS_BY_CATEGORY is missing categories: {_missing_searchable}. "
    "Add them or wishlist matching will silently fail for those categories."
)
