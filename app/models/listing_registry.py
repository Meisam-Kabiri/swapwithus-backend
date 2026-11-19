"""
One place that says which models belong to which listing category.

Endpoints look models up here instead of repeating "if homes / elif books / ..." chains,
so adding a category means adding one line here (plus its table and model file).
"""
from typing import NamedTuple

from pydantic import BaseModel

from app.constants import LISTING_CATEGORIES
from app.models.book_listing import BookListingCreate, BookListingResponse, BookListingUpdate
from app.models.caravan_listing import (CaravanListingCreate, CaravanListingResponse,
                                        CaravanListingUpdate)
from app.models.clothing_listing import (ClothingListingCreate, ClothingListingResponse,
                                         ClothingListingUpdate)
from app.models.home_listing import HomeListingCreate, HomeListingResponse, HomeListingUpdate
from app.models.other_listing import OtherListingCreate, OtherListingResponse, OtherListingUpdate


class ListingModels(NamedTuple):
    create: type[BaseModel]
    update: type[BaseModel]
    response: type[BaseModel]


LISTING_MODELS: dict[str, ListingModels] = {
    "homes": ListingModels(HomeListingCreate, HomeListingUpdate, HomeListingResponse),
    "books": ListingModels(BookListingCreate, BookListingUpdate, BookListingResponse),
    "clothes": ListingModels(ClothingListingCreate, ClothingListingUpdate, ClothingListingResponse),
    "caravans": ListingModels(CaravanListingCreate, CaravanListingUpdate, CaravanListingResponse),
    "others": ListingModels(OtherListingCreate, OtherListingUpdate, OtherListingResponse),
}

# Guard against drift: every category in LISTING_CATEGORIES must have models, and no extras
assert set(LISTING_MODELS) == set(LISTING_CATEGORIES), (
    f"LISTING_MODELS {sorted(LISTING_MODELS)} doesn't match LISTING_CATEGORIES {sorted(LISTING_CATEGORIES)}"
)
