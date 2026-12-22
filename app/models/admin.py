"""
Admin-specific models
"""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.utils import snake_to_camel


class DashboardStats(BaseModel):
    """Statistics for admin dashboard overview"""

    # snake_case in responses: the admin dashboard reads snake_case field names
    model_config = ConfigDict(extra="ignore")

    total_users: int
    active_users: int  # Non-banned users
    banned_users: int
    deleted_users: int = 0  # deleted accounts still kept (hidden) within the 2-year keep period
    total_listings: int  # Aggregate count from homes, books, caravans, clothes
    active_listings: int  # Count of published listings across all types
    total_swaps: int
    swaps_pending: int
    swaps_active: int
    swaps_completed: int
    swaps_cancelled: int
    pending_reports: int
    new_users_7d: int  # New users in last 7 days
    new_users_30d: int  # New users in last 30 days
    new_listings_7d: int  # New listings across all types in last 7 days
    new_swaps_7d: int


class UserManagement(BaseModel):
    """User information for admin management"""

    # snake_case in responses: the admin dashboard reads snake_case field names
    model_config = ConfigDict(extra="ignore", from_attributes=True)

    owner_firebase_uid: str  # This is the actual field name from database
    email: str
    display_name: str | None  # Will be mapped from 'name' in the query
    trust_score: int | None
    total_swaps: int
    completed_swaps: int
    total_listings: int = 0  # every listing they own, any status, all categories
    average_rating: float | None
    is_banned: bool
    is_admin: bool
    ban_reason: str | None
    banned_at: datetime | None
    created_at: datetime
    last_active: datetime | None
    # Owner accounts (SWAPWITHUS_OWNER_UIDS) can't be banned or demoted
    is_owner: bool = False
    # Set when the account was deleted: the record is kept hidden (up to 2 years)
    deleted_at: datetime | None = None


class BanUserRequest(BaseModel):
    """Request to ban a user"""

    model_config = ConfigDict(
        alias_generator=snake_to_camel,
        populate_by_name=True,
        extra="ignore"
    )

    reason: str = Field(
        ...,
        min_length=10,
        max_length=500,
        description="Reason for banning the user"
    )
    permanent: bool = Field(
        True,
        description="Whether the ban is permanent"
    )
    ban_duration_days: int | None = Field(
        None,
        ge=1,
        le=365,
        description="Duration of ban in days (if not permanent)"
    )

    @model_validator(mode="after")
    def duration_matches_permanent(self):
        if not self.permanent and self.ban_duration_days is None:
            raise ValueError("A temporary ban needs ban_duration_days")
        return self

    @property
    def duration_days(self) -> int | None:
        """None for a permanent ban."""
        return None if self.permanent else self.ban_duration_days


class SwapManagement(BaseModel):
    """Swap information for admin management"""

    # snake_case in responses: the admin dashboard reads snake_case field names
    model_config = ConfigDict(extra="ignore", from_attributes=True)

    id: str  # Changed from int to str since swap_id is UUID
    requester_uid: str
    requester_email: str | None
    requester_name: str | None
    recipient_uid: str
    recipient_email: str | None
    recipient_name: str | None
    status: str
    requested_item_title: str | None
    offered_item_title: str | None
    initiated_at: datetime
    accepted_at: datetime | None
    completed_at: datetime | None
    cancelled_at: datetime | None
    # gift = one item handed over for free, nothing back
    is_gift: bool = False
    legs_count: int = 2
    cancel_reason: str | None = None


class PaginatedResponse(BaseModel):
    """Generic paginated response"""

    # snake_case in responses: the admin dashboard reads snake_case field names
    model_config = ConfigDict(extra="ignore")

    items: list
    total: int
    page: int
    page_size: int
    total_pages: int


class AdminReason(BaseModel):
    """A reason for an admin action (cancelling a swap, removing or restoring a listing)."""

    model_config = ConfigDict(alias_generator=snake_to_camel, populate_by_name=True, extra="ignore")

    reason: str = Field(..., min_length=10, max_length=500)


class AdminNotes(BaseModel):
    """Optional notes, for example why a report was dismissed."""

    model_config = ConfigDict(alias_generator=snake_to_camel, populate_by_name=True, extra="ignore")

    notes: str | None = Field(None, max_length=1000)
