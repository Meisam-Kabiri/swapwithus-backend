import json
from datetime import datetime
from typing import Annotated, List, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.constants import OfferType, ListingStatus, OwnerSettableStatus
from app.models.image import ImageMetadataItem
from app.models.utils import make_partial, snake_to_camel


class BookListingCreate(BaseModel):
    model_config = ConfigDict(alias_generator=snake_to_camel, populate_by_name=True, extra="ignore")

    # Primary key (will be generated as UUID in backend)
    listing_id: UUID | None = None

    # email: EmailStr | None = None
    # name: Annotated[str, Field(max_length=100, min_length=2)] | None = None
    # profile_image: str | None = None

    # Book Details (Required)
    title: Annotated[str, Field(max_length=100, min_length=1)]
    author: Annotated[str, Field(max_length=100, min_length=1)]

    # Location (Required)
    city: Annotated[str, Field(max_length=100, min_length=2)]
    country: Annotated[str, Field(max_length=100, min_length=2)]

    # Exchange Details (Required)
    exchange_method: Literal["pickup_only", "shipping_possible", "both"]
    # What the owner wants in return (swap, free, or either). Not sent = "swap" (database default)
    offer_type: OfferType | None = None
    exchange_mode: Literal["permanent", "loan"]

    # Book Metadata (Required)
    language: Literal["en", "fr", "de", "es", "it", "sv", "no", "da", "fi", "is", "fa", "other"]
    format: Literal["paperback", "hardcover", "ebook", "audiobook"]

    # Optional fields
    condition: Literal["like_new", "good", "acceptable", "for_parts"] | None = None
    description: Annotated[str, Field(max_length=5000)] | None = None
    publication_year: Annotated[int, Field(ge=1000, le=2100)] | None = None
    genre_tags: List[str] | None = Field(default_factory=list)

    # Status (will default in DB)
    # Owners can only publish or pause (database default: published)
    status: OwnerSettableStatus | None = None


class BookListingResponse(BookListingCreate):
    """Book listing with images for API responses"""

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
BookListingUpdate = make_partial(BookListingCreate)
