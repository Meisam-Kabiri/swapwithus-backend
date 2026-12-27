from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.constants import LANGUAGE_CODES, MAX_PROFILE_LANGUAGES
from app.models.utils import snake_to_camel


class UserCreate(BaseModel):
    model_config = ConfigDict(
        alias_generator=snake_to_camel,
        populate_by_name=True,
    )
    name: Annotated[str, Field(max_length=100, min_length=2)]
    profile_image: Annotated[str, Field(max_length=500)] | None = None


class UserUpdate(BaseModel):
    """The whole profile, as the Edit Profile form sends it on every save.

    All 8 fields must be in the request, so a field left out can't be wiped by accident:
    a missing one is a 422. An empty box ("", spaces or null) clears that field.
    The name can't be empty. languages is a list of ISO 639-1 codes (["en", "fi"]); null or []
    clears it.
    """

    model_config = ConfigDict(
        alias_generator=snake_to_camel,
        populate_by_name=True,
    )
    name: Annotated[str, Field(max_length=100, min_length=2)] | None
    phone_country_code: Annotated[str, Field(max_length=5, min_length=2)] | None
    phone_number: Annotated[str, Field(pattern=r"^\d{4,15}$")] | None
    linkedin_url: Annotated[str, Field(max_length=200, min_length=5)] | None
    instagram_id: Annotated[str, Field(max_length=100, min_length=2)] | None
    facebook_id: Annotated[str, Field(max_length=100, min_length=2)] | None
    profile_image: Annotated[str, Field(max_length=2048)] | None  # sent back as shown: a 1-hour signed link is ~1000 chars
    languages: list[str] | None

    @field_validator("*", mode="before")
    @classmethod
    def empty_means_clear(cls, value):
        if isinstance(value, str):
            value = value.strip()
            return value or None
        return value

    @field_validator("languages", mode="after")
    @classmethod
    def known_language_codes(cls, codes):
        cleaned = list(dict.fromkeys(code.strip().lower() for code in codes or []))  # no repeats
        unknown = [code for code in cleaned if code not in LANGUAGE_CODES]
        if unknown:
            raise ValueError(f"Unknown language code: {', '.join(unknown)}")
        if len(cleaned) > MAX_PROFILE_LANGUAGES:
            raise ValueError(f"At most {MAX_PROFILE_LANGUAGES} languages")
        return cleaned

    @model_validator(mode="after")
    def name_cannot_be_empty(self):
        if self.name is None:
            raise ValueError("Name can't be empty")
        return self
