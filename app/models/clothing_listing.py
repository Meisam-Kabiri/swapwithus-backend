import json
from datetime import datetime
from typing import Annotated, List, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.constants import OfferType, ListingStatus, OwnerSettableStatus
from app.models.image import ImageMetadataItem
from app.models.utils import make_partial, snake_to_camel


class ClothingListingCreate(BaseModel):
    model_config = ConfigDict(alias_generator=snake_to_camel, populate_by_name=True, extra="ignore")

    # Primary key (will be generated as UUID in backend)
    listing_id: UUID | None = None


    # Basic Info (Required)
    title: Annotated[str, Field(max_length=200, min_length=1)]
    clothing_category: Literal[
        "tshirt",
        "shirt",
        "dress",
        "trousers",
        "jeans",
        "coat",
        "jacket",
        "sweater",
        "hoodie",
        "sportswear",
        "shoes",
        "bag",
        "accessory",
        "other",
    ]
    size: Annotated[str, Field(max_length=20)]  # Free text: S, M, 38, etc.
    condition: Literal["new", "like_new", "very_good", "good", "used"]

    # Location (Required)
    city: Annotated[str, Field(max_length=100, min_length=2)]
    country: Annotated[str, Field(max_length=100, min_length=2)]

    # Exchange Details (Required)
    exchange_method: Literal["pickup_only", "shipping_possible", "both"]
    # What the owner wants in return (swap, free, or either). Not sent = "swap" (database default)
    offer_type: OfferType | None = None

    # Optional Clothing Details
    gender: Literal["women", "men", "unisex", "kids"] | None = None
    brand: Annotated[str, Field(max_length=100)] | None = None
    color: Annotated[str, Field(max_length=50)] | None = None
    material: Annotated[str, Field(max_length=200)] | None = None
    season: Literal["all", "spring", "summer", "autumn", "winter"] | None = None
    kids_age_range: Annotated[str, Field(max_length=50)] | None = None
    fit: Literal["regular", "oversized", "slim"] | None = None
    defects: Annotated[str, Field(max_length=500)] | None = None

    # Description
    description: Annotated[str, Field(max_length=5000)] | None = None

    # Status (will default in DB)
    # Owners can only publish or pause (database default: published)
    status: OwnerSettableStatus | None = None


class ClothingListingResponse(ClothingListingCreate):
    """Clothing listing with images for API responses"""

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


# Create Update model with all fields optional for PATCH/PUT operations
# This allows partial updates without requiring all mandatory fields
ClothingListingUpdate = make_partial(ClothingListingCreate)
