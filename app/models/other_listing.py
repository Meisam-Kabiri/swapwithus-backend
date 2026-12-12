"""
"Other" listings: everything that isn't a home, book, clothes or caravan
(electronics, toys, tools, furniture, ...). Table: others.
"""
import json
from datetime import datetime
from typing import Annotated, List, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.constants import OfferType, ListingStatus, OwnerSettableStatus
from app.models.image import ImageMetadataItem
from app.models.utils import make_partial, snake_to_camel

# Fixed lists, not free text, so browse filters and wishlist matching are reliable.
# Must match the CHECK rules in migration f6a7b8c9d0e1.
ItemType = Literal[
    "electronics",
    "toys_games",
    "sports_outdoors",
    "tools_diy",
    "kitchen_home",
    "furniture",
    "music_instruments",
    "baby_kids",
    "garden",
    "art_crafts",
    "other",
]
# "for_parts": broken items (for example electronics) are still useful to someone
OtherCondition = Literal["new", "like_new", "very_good", "good", "used", "for_parts"]
# Plain words for logistics: what matters is "can I carry this home?"
ItemSize = Literal["fits_in_hand", "fits_in_bag", "fits_in_car", "needs_a_van"]


class OtherListingCreate(BaseModel):
    model_config = ConfigDict(alias_generator=snake_to_camel, populate_by_name=True, extra="ignore")

    # Primary key (generated as UUID in the backend)
    listing_id: UUID | None = None

    # What it is (required)
    title: Annotated[str, Field(max_length=200, min_length=1)]
    item_type: ItemType
    condition: OtherCondition

    # Location (required). City and country only, never an exact address
    city: Annotated[str, Field(max_length=100, min_length=2)]
    country: Annotated[str, Field(max_length=100, min_length=2)]

    # How it gets there (required) and what the owner wants back (default "swap")
    exchange_method: Literal["pickup_only", "shipping_possible", "both"]
    offer_type: OfferType | None = None

    # Optional details
    item_size: ItemSize | None = None
    brand: Annotated[str, Field(max_length=100)] | None = None
    model: Annotated[str, Field(max_length=100)] | None = None
    defects: Annotated[str, Field(max_length=500)] | None = None
    description: Annotated[str, Field(max_length=5000)] | None = None

    # Owners can only publish or pause (database default: published)
    status: OwnerSettableStatus | None = None


class OtherListingResponse(OtherListingCreate):
    """Other listing with images for API responses"""

    owner_firebase_uid: str
    # Every status, including the ones a completed swap sets (swapped, given, lent)
    status: ListingStatus | None = None
    # The last completed swap this listing was part of
    swap_chain_id: UUID | None = None
    # When the listing was created, so clients can sort across categories
    created_at: datetime | None = None
    images: List[ImageMetadataItem] | None = Field(default_factory=list)

    @field_validator("images", mode="before")
    @classmethod
    def parse_json_string_images(cls, v):
        if isinstance(v, str):
            return json.loads(v)
        return v


# All fields optional, for PATCH (only changed fields are sent)
OtherListingUpdate = make_partial(OtherListingCreate)
