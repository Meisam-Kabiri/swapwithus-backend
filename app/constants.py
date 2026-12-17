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

# Categories open on the site. Browse "all" shows only these. Keep in step with `live` in
# swapwithus-web/src/constants/categories.ts.
LIVE_CATEGORIES = ["books", "clothes", "others"]

# What the owner wants in return. Not for homes: homes can't be given away for free.
# (Different from exchange_method, which is how the item gets there: pickup or shipping.)
#   swap          the owner wants something back (the default, what every listing was before)
#   free          just take it
#   swap_or_free  a swap is nice, but it's fine to just take it
OfferType = Literal["swap", "free", "swap_or_free"]
OFFER_TYPE_CATEGORIES = ["books", "clothes", "caravans", "others"]

# Where a listing is in its life. Listings never change owner: when a swap completes they get
# a status and are hidden from browse (see migration a7b8c9d0e1f2).
#   published  available, shown in browse     paused  hidden by the owner for a while
#   swapped    swapped away for good          given   given away for free
#   lent       lent out, comes back           draft   not finished (nothing creates it yet)
#   removed    taken down by an admin; only an admin can restore it
ListingStatus = Literal["draft", "published", "paused", "swapped", "given", "lent", "removed"]
# The only statuses an owner can set by editing a listing. swapped/given/lent come from a
# completed swap, and lent goes back to published through "mark as returned".
OwnerSettableStatus = Literal["published", "paused"]
# Listings that are part of swap history: hidden from browse and can't be deleted
HISTORY_STATUSES = ("swapped", "given", "lent")
# Statuses the owner can't change by editing the listing
OWNER_LOCKED_STATUSES = (*HISTORY_STATUSES, "removed")
# Swaps of these are a stay or a trip: the listing stays published after the swap
TEMPORARY_SWAP_CATEGORIES = ("homes", "caravans")

# Categories the search box covers. Homes are not part of the first version, so they have
# no search columns (see migration e1f2a3b4c5d6).
SEARCH_CATEGORIES = ("books", "clothes", "caravans", "others")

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
