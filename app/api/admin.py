"""
Admin API endpoints for platform management and moderation.

Security
- Every endpoint here requires an admin (router-level dependency verify_admin): a valid login
  token, not banned, and users.is_admin = TRUE read from the database on every request.
- Granting or removing admin rights needs an OWNER account (SWAPWITHUS_OWNER_UIDS in the server
  configuration), so a stolen admin login can't create more admins. Owners can't be banned or
  demoted, and the last admin can't be removed.
- Every action is written to the admin_actions audit log in the same transaction.
- All values reach SQL as $n parameters. Table names and sort fields only ever come from fixed
  allowlists (LISTING_CATEGORIES, _USER_SORT_FIELDS), never from the request.
- Responses use snake_case field names (the admin dashboard reads them that way).
"""

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Literal

import asyncpg  # type: ignore
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request

from app.constants import LISTING_CATEGORIES
from app.database.connection import get_db_conn
from app.database.listing_lookup import find_listing_category, is_uuid
from app.middleware.admin import verify_admin
from app.middleware.rate_limit import limiter
from app.models.admin import (AdminNotes, AdminReason, BanUserRequest, DashboardStats,
                              PaginatedResponse, SwapManagement, UserManagement)
from app.models.report import ReportResolve, ReportWithDetails
from app.services import account_data, moderation
from app.services.chat_cleanup import close_chats_of_deleted_user
from app.services.chat_status import update_chat_status
from app.services.gcp_image_service import delete_all_images_from_storage
from app.services.profile_photo_service import delete_profile_photo

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(verify_admin)])

SwapStatus = Literal["pending", "accepted", "completed", "cancelled"]
ReportStatus = Literal["pending", "in_review", "resolved", "dismissed", "all"]
# "all", "active", "banned" and "admin" are open accounts; "deleted" lists closed ones (kept 2 years)
UserStatus = Literal["all", "active", "banned", "admin", "deleted"]
ListingStatusFilter = Literal["all", "draft", "published", "paused", "swapped", "given", "lent", "removed"]

# Allowlist: the only sort columns users can be ordered by (never interpolate request values)
_USER_SORT_FIELDS = {"created_at": "u.created_at", "trust_score": "u.trust_score", "total_swaps": "total_swaps"}

ADMIN_CANCEL_PREFIX = "Cancelled by SwapWithUs: "
LISTING_REMOVED_SWAP_REASON = "The item was removed by SwapWithUs"


def _like_pattern(text: str) -> str:
    """Search text for ILIKE ... ESCAPE '\\': % and _ match themselves, not 'anything'."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _check_uuid(value: str, what: str) -> str:
    if not is_uuid(value):
        raise HTTPException(status_code=404, detail=f"{what} not found")
    return value


def _check_category(category: str) -> str:
    if category not in LISTING_CATEGORIES:
        raise HTTPException(status_code=400, detail="Invalid category")
    return category


def _moderation_http(e: moderation.ModerationError):
    raise HTTPException(status_code=e.status_code, detail=str(e))


def _sum_over_categories(where: str = "") -> str:
    """SELECT (count of homes + count of books + ...) with an optional WHERE (uses $n params)."""
    return "SELECT (" + " + ".join(f"(SELECT COUNT(*) FROM {c} {where})" for c in LISTING_CATEGORIES) + ")"


def _daily_listing_counts_sql() -> str:
    """New listings per day and category since $1, built from LISTING_CATEGORIES."""
    return " UNION ALL ".join(
        f"SELECT DATE(created_at) as date, '{category}' as category, COUNT(*) as count "
        f"FROM {category} WHERE created_at >= $1 GROUP BY DATE(created_at)"
        for category in LISTING_CATEGORIES
    )


def _listing_counts_sql() -> str:
    """Total and published listings per category, built from LISTING_CATEGORIES."""
    return " UNION ALL ".join(
        f"SELECT '{category}' as category, COUNT(*) as total_listings, "
        f"COUNT(*) FILTER (WHERE status = 'published') as active_listings FROM {category}"
        for category in LISTING_CATEGORIES
    )


# Swaps a user takes part in (as giver or receiver), for a users row aliased "u"
_USER_SWAPS_SQL = """
    (SELECT COUNT(DISTINCT c.chain_id) FROM swap_chains c JOIN swap_legs l ON l.chain_id = c.chain_id
     WHERE (l.from_user = u.owner_firebase_uid OR l.to_user = u.owner_firebase_uid)
       AND c.status IN ('accepted', 'completed')) AS total_swaps,
    (SELECT COUNT(DISTINCT c.chain_id) FROM swap_chains c JOIN swap_legs l ON l.chain_id = c.chain_id
     WHERE (l.from_user = u.owner_firebase_uid OR l.to_user = u.owner_firebase_uid)
       AND c.status = 'completed') AS completed_swaps,
    (SELECT AVG(r.rating) FROM reviews r WHERE r.reviewee_uid = u.owner_firebase_uid AND r.kind = 'review')
        AS average_rating
"""


# How many listings the user owns (any status), in every category, for a users row aliased "u"
_USER_LISTINGS_SQL = (
    "(" + " + ".join(
        f"(SELECT COUNT(*) FROM {c} WHERE owner_firebase_uid = u.owner_firebase_uid)"
        for c in LISTING_CATEGORIES
    ) + ") AS total_listings"
)


def _user_row(row) -> UserManagement:
    data = dict(row)
    data["is_owner"] = moderation.is_owner(data["owner_firebase_uid"])
    return UserManagement(**data)


# ==================== DASHBOARD & STATS ====================


@router.get("/stats", response_model=DashboardStats)
@limiter.limit("60/minute")
async def get_dashboard_stats(
    request: Request,
    conn: asyncpg.Connection = Depends(get_db_conn),
):
    """Overview counts for users, listings, swaps and reports."""
    users = await conn.fetchrow(
        f"""
        SELECT COUNT(*) FILTER (WHERE u.deleted_at IS NULL) AS total,
               COUNT(*) FILTER (WHERE u.deleted_at IS NULL AND NOT ({moderation.ACTIVE_BAN_SQL})) AS active,
               COUNT(*) FILTER (WHERE u.deleted_at IS NULL AND {moderation.ACTIVE_BAN_SQL}) AS banned,
               COUNT(*) FILTER (WHERE u.deleted_at IS NOT NULL) AS deleted,
               COUNT(*) FILTER (WHERE u.deleted_at IS NULL AND u.created_at > NOW() - INTERVAL '7 days') AS new_7d,
               COUNT(*) FILTER (WHERE u.deleted_at IS NULL AND u.created_at > NOW() - INTERVAL '30 days') AS new_30d
        FROM users u
        """
    )
    swaps = await conn.fetchrow(
        """
        SELECT COUNT(*) AS total,
               COUNT(*) FILTER (WHERE status = 'pending') AS pending,
               COUNT(*) FILTER (WHERE status = 'accepted') AS accepted,
               COUNT(*) FILTER (WHERE status = 'completed') AS completed,
               COUNT(*) FILTER (WHERE status = 'cancelled') AS cancelled,
               COUNT(*) FILTER (WHERE created_at > NOW() - INTERVAL '7 days') AS new_7d
        FROM swap_chains
        """
    )
    return DashboardStats(
        total_users=users["total"],
        active_users=users["active"],
        banned_users=users["banned"],
        deleted_users=users["deleted"],
        total_listings=await conn.fetchval(_sum_over_categories()) or 0,
        active_listings=await conn.fetchval(_sum_over_categories("WHERE status = 'published'")) or 0,
        total_swaps=swaps["total"],
        swaps_pending=swaps["pending"],
        swaps_active=swaps["accepted"],
        swaps_completed=swaps["completed"],
        swaps_cancelled=swaps["cancelled"],
        pending_reports=await conn.fetchval("SELECT COUNT(*) FROM reports WHERE status = 'pending'") or 0,
        new_users_7d=users["new_7d"],
        new_users_30d=users["new_30d"],
        new_listings_7d=await conn.fetchval(
            _sum_over_categories("WHERE created_at > NOW() - INTERVAL '7 days'")
        ) or 0,
        new_swaps_7d=swaps["new_7d"],
    )


# ==================== USER MANAGEMENT ====================


@router.get("/users")
@limiter.limit("100/minute")
async def get_users(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    search: str | None = Query(None, max_length=100),
    status: UserStatus = Query("all"),
    sort_by: Literal["created_at", "trust_score", "total_swaps"] = Query("created_at"),
    sort_order: Literal["asc", "desc"] = Query("desc"),
    conn: asyncpg.Connection = Depends(get_db_conn),
):
    """Paginated users, with search (email or name), status filter and sorting."""
    conditions, params = ["u.deleted_at IS NOT NULL" if status == "deleted" else "u.deleted_at IS NULL"], []
    if search:
        params.append(_like_pattern(search))
        conditions.append(f"(u.email ILIKE ${len(params)} ESCAPE '\\' OR u.name ILIKE ${len(params)} ESCAPE '\\')")
    if status == "banned":
        conditions.append(moderation.ACTIVE_BAN_SQL)
    elif status == "active":
        conditions.append(f"NOT ({moderation.ACTIVE_BAN_SQL})")
    elif status == "admin":
        conditions.append("u.is_admin = TRUE")
    where = "WHERE " + " AND ".join(conditions)

    total = await conn.fetchval(f"SELECT COUNT(*) FROM users u {where}", *params)
    order = f"{_USER_SORT_FIELDS[sort_by]} {sort_order.upper()}"  # both from allowlists
    rows = await conn.fetch(
        f"""
        SELECT u.owner_firebase_uid, u.email, u.name AS display_name, u.trust_score,
               ({moderation.ACTIVE_BAN_SQL}) AS is_banned, COALESCE(u.is_admin, FALSE) AS is_admin,
               u.ban_reason, u.banned_at, u.created_at, u.last_active, u.deleted_at,
               {_USER_SWAPS_SQL},
               {_USER_LISTINGS_SQL}
        FROM users u
        {where}
        ORDER BY {order} NULLS LAST
        LIMIT ${len(params) + 1} OFFSET ${len(params) + 2}
        """,
        *params, page_size, (page - 1) * page_size,
    )
    return PaginatedResponse(
        items=[_user_row(r) for r in rows],
        total=total,
        page=page,
        page_size=page_size,
        total_pages=(total + page_size - 1) // page_size,
    )


@router.get("/users/{user_id}")
@limiter.limit("100/minute")
async def get_user_details(
    request: Request,
    user_id: str,
    conn: asyncpg.Connection = Depends(get_db_conn),
):
    """One user: profile, swap stats, listings, reports and their recent swaps."""
    user = await conn.fetchrow(
        f"""
        SELECT u.owner_firebase_uid, u.email, u.name AS display_name, u.trust_score,
               ({moderation.ACTIVE_BAN_SQL}) AS is_banned, COALESCE(u.is_admin, FALSE) AS is_admin,
               u.ban_reason, u.banned_at, u.ban_duration_days, u.created_at, u.last_active, u.deleted_at,
               {_USER_SWAPS_SQL},
               {_USER_LISTINGS_SQL}
        FROM users u WHERE u.owner_firebase_uid = $1
        """,
        user_id,
    )
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    owned = _sum_over_categories("WHERE owner_firebase_uid = $1")
    published = _sum_over_categories("WHERE owner_firebase_uid = $1 AND status = 'published'")
    reports_made = await conn.fetch(
        "SELECT id, report_type, status, created_at FROM reports WHERE reporter_uid = $1 ORDER BY created_at DESC LIMIT 10",
        user_id,
    )
    reports_received = await conn.fetch(
        """
        SELECT id, report_type, status, created_at, resolved_at
        FROM reports WHERE reported_uid = $1 ORDER BY created_at DESC LIMIT 10
        """,
        user_id,
    )
    recent_swaps = await conn.fetch(
        """
        SELECT DISTINCT c.chain_id AS swap_id, c.status, c.created_at AS initiated_at, c.completed_at,
               c.cancel_reason
        FROM swap_chains c JOIN swap_legs l ON l.chain_id = c.chain_id
        WHERE l.from_user = $1 OR l.to_user = $1
        ORDER BY initiated_at DESC LIMIT 10
        """,
        user_id,
    )
    return {
        "user": _user_row(user),
        "ban_duration_days": user["ban_duration_days"],
        "total_listings": await conn.fetchval(owned, user_id) or 0,
        "active_listings": await conn.fetchval(published, user_id) or 0,
        "reports_made": [dict(r) for r in reports_made],
        "reports_received": [dict(r) for r in reports_received],
        "recent_swaps": [{**dict(s), "swap_id": str(s["swap_id"])} for s in recent_swaps],
    }


@router.post("/users/{user_id}/ban")
@limiter.limit("20/hour")
async def ban_user(
    request: Request,
    user_id: str,
    ban_request: BanUserRequest,
    admin_uid: str = Depends(verify_admin),
    conn: asyncpg.Connection = Depends(get_db_conn),
):
    """
    Ban a user: they can't use the site, their listings are hidden and their open swaps are
    cancelled. A permanent ban also disables their login. Admins and owners can't be banned.
    """
    try:
        result = await moderation.ban_user(
            conn, user_id, admin_uid, ban_request.reason, ban_request.duration_days
        )
    except moderation.ModerationError as e:
        _moderation_http(e)
    return {
        "success": True,
        "message": "User has been banned",
        "banned_by": admin_uid,
        "reason": ban_request.reason,
        "permanent": ban_request.duration_days is None,
        **result,
    }


@router.post("/users/{user_id}/unban")
@limiter.limit("20/hour")
async def unban_user(
    request: Request,
    user_id: str,
    admin_uid: str = Depends(verify_admin),
    conn: asyncpg.Connection = Depends(get_db_conn),
):
    """Lift a ban (and re-enable the login if it was disabled)."""
    try:
        await moderation.unban_user(conn, user_id, admin_uid)
    except moderation.ModerationError as e:
        _moderation_http(e)
    return {"success": True, "message": "User has been unbanned", "unbanned_by": admin_uid}


@router.get("/users/{user_id}/export")
@limiter.limit("20/hour")
async def export_user(
    request: Request,
    user_id: str,
    admin_uid: str = Depends(verify_admin),
    conn: asyncpg.Connection = Depends(get_db_conn),
):
    """
    Everything we hold about a user, as JSON, to answer a "give me my data" request (GDPR right
    of access and portability): account, listings, photos, favourites, wishlists, swaps,
    reviews, reports and chats with their messages. Logged in the audit log.
    """
    try:
        data = await account_data.export_user_data(conn, user_id)
    except Exception as e:
        logger.error(f"Export of user {user_id} failed: {type(e).__name__}: {e}", exc_info=True)
        raise HTTPException(status_code=503, detail="Couldn't collect all the data. Please try again.")
    if data is None:
        raise HTTPException(status_code=404, detail="User not found")
    await moderation.log_admin_action(conn, admin_uid, "export_user_data", "user", user_id)
    return data


@router.post("/users/{user_id}/delete")
@limiter.limit("10/hour")
async def delete_user(
    request: Request,
    user_id: str,
    body: AdminReason,
    admin_uid: str = Depends(verify_admin),
    conn: asyncpg.Connection = Depends(get_db_conn),
):
    """
    Delete a user, the same as "Delete my account" (for example someone under 18, or a deletion
    request by email): listings, photos, open swaps and the login go, chats close, and the record
    is kept hidden for 2 years (account_data.close_account), then deleted for good.
    Admins and owners can't be deleted here (remove the admin rights first), nor yourself.
    """
    if user_id == admin_uid:
        raise HTTPException(status_code=403, detail="Use Delete account to delete yourself")
    if moderation.is_owner(user_id):
        raise HTTPException(status_code=403, detail="Owner accounts can't be deleted")
    target = await conn.fetchrow(
        "SELECT is_admin, deleted_at FROM users WHERE owner_firebase_uid = $1", user_id
    )
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")
    if target["deleted_at"] is not None:
        raise HTTPException(status_code=409, detail="This account is already deleted")
    is_admin = target["is_admin"]
    if is_admin:
        raise HTTPException(status_code=403, detail="Admins can't be deleted; remove their admin rights first")

    # Chats first: if Firestore fails, nothing is deleted and the admin can simply retry
    try:
        chats = await asyncio.to_thread(close_chats_of_deleted_user, user_id)
    except Exception as e:
        logger.error(f"Closing chats of {user_id} failed: {type(e).__name__}: {e}", exc_info=True)
        raise HTTPException(status_code=503, detail="Couldn't close the user's chats. Nothing was deleted; please try again.")

    async with conn.transaction():  # the deletion and its audit log entry together
        deleted = await account_data.close_account(conn, user_id)
        if deleted is None:
            raise HTTPException(status_code=404, detail="User not found")
        photo_urls = deleted.pop("photo_urls")
        profile_photo = deleted.pop("profile_photo")
        await moderation.log_admin_action(conn, admin_uid, "delete_user", "user", user_id, body.reason, deleted)

    photos_removed = await delete_all_images_from_storage(photo_urls)
    await delete_profile_photo(profile_photo)
    login_deleted = await moderation._firebase(moderation.firebase_auth.delete_user, user_id)
    return {
        "success": True,
        "message": "User has been deleted",
        "deleted_by": admin_uid,
        "deleted_user_id": user_id,
        "deleted_listings": deleted["listings"],
        "deleted_photos": deleted["photos"],
        "swaps_cancelled": deleted["swaps_cancelled"],
        "photos_removed_from_storage": bool(photos_removed),
        "login_deleted": login_deleted,
        **chats,
    }


async def _set_admin(conn, admin_uid: str, user_id: str, make_admin: bool) -> None:
    """Grant or remove admin rights. Only owners may do this (see module docstring)."""
    if not moderation.is_owner(admin_uid):
        raise HTTPException(status_code=403, detail="Only owner accounts can change admin rights")
    if not make_admin and user_id == admin_uid:
        raise HTTPException(status_code=403, detail="Cannot remove your own admin privileges")
    if not make_admin and moderation.is_owner(user_id):
        raise HTTPException(status_code=403, detail="Owner accounts can't lose admin rights")

    async with conn.transaction():
        user = await conn.fetchrow(
            "SELECT COALESCE(is_admin, FALSE) AS is_admin, deleted_at FROM users"
            " WHERE owner_firebase_uid = $1 FOR UPDATE",
            user_id,
        )
        if user and make_admin and user["deleted_at"] is not None:
            raise HTTPException(status_code=409, detail="This account is deleted")
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        if make_admin:
            if user["is_admin"]:
                raise HTTPException(status_code=400, detail="User is already an admin")
            if await moderation.is_banned(conn, user_id):
                raise HTTPException(status_code=400, detail="A banned user can't be made an admin")
        else:
            if not user["is_admin"]:
                raise HTTPException(status_code=400, detail="User is not an admin")
            admins = await conn.fetchval("SELECT COUNT(*) FROM users WHERE is_admin = TRUE")
            if admins <= 1:
                raise HTTPException(status_code=400, detail="Can't remove the last admin")

        await conn.execute(
            "UPDATE users SET is_admin = $1 WHERE owner_firebase_uid = $2", make_admin, user_id
        )
        await moderation.log_admin_action(
            conn, admin_uid, "make_admin" if make_admin else "remove_admin", "user", user_id
        )


@router.post("/users/{user_id}/make-admin")
@limiter.limit("5/hour")
async def make_user_admin(
    request: Request,
    user_id: str,
    admin_uid: str = Depends(verify_admin),
    conn: asyncpg.Connection = Depends(get_db_conn),
):
    """Grant admin rights (owners only)."""
    await _set_admin(conn, admin_uid, user_id, make_admin=True)
    return {"success": True, "message": "User is now an admin", "granted_by": admin_uid}


@router.post("/users/{user_id}/remove-admin")
@limiter.limit("5/hour")
async def remove_admin_privileges(
    request: Request,
    user_id: str,
    admin_uid: str = Depends(verify_admin),
    conn: asyncpg.Connection = Depends(get_db_conn),
):
    """Remove admin rights (owners only; not from an owner, yourself or the last admin)."""
    await _set_admin(conn, admin_uid, user_id, make_admin=False)
    return {"success": True, "message": "Admin privileges removed", "removed_by": admin_uid}


# ==================== REPORT MANAGEMENT ====================

_REPORT_SELECT = """
    SELECT r.*,
           reporter.email AS reporter_email, reporter.name AS reporter_name,
           reported.email AS reported_user_email, reported.name AS reported_user_name
    FROM reports r
    LEFT JOIN users reporter ON r.reporter_uid = reporter.owner_firebase_uid
    LEFT JOIN users reported ON r.reported_uid = reported.owner_firebase_uid
"""


@router.get("/reports", response_model=list[ReportWithDetails], response_model_by_alias=False)
@limiter.limit("100/minute")
async def get_reports(
    request: Request,
    status: ReportStatus = Query("pending"),
    report_type: Literal["spam", "scam", "inappropriate", "harassment", "fraud", "other"] | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    conn: asyncpg.Connection = Depends(get_db_conn),
):
    """Reports, newest first, filtered by status and type."""
    conditions, params = [], []
    if status != "all":
        params.append(status)
        conditions.append(f"r.status = ${len(params)}")
    if report_type:
        params.append(report_type)
        conditions.append(f"r.report_type = ${len(params)}")
    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    rows = await conn.fetch(
        f"{_REPORT_SELECT} {where} ORDER BY r.created_at DESC LIMIT ${len(params) + 1} OFFSET ${len(params) + 2}",
        *params, page_size, (page - 1) * page_size,
    )
    return [ReportWithDetails(**dict(r)) for r in rows]


@router.get("/reports/{report_id}", response_model=ReportWithDetails, response_model_by_alias=False)
@limiter.limit("100/minute")
async def get_report_details(
    request: Request,
    report_id: int,
    conn: asyncpg.Connection = Depends(get_db_conn),
):
    report = await conn.fetchrow(f"{_REPORT_SELECT} WHERE r.id = $1", report_id)
    if not report:
        raise HTTPException(status_code=404, detail="Report not found")
    return ReportWithDetails(**dict(report))


async def _open_report(conn, report_id: int):
    """Lock an open report for an update, or fail."""
    report = await conn.fetchrow("SELECT * FROM reports WHERE id = $1 FOR UPDATE", report_id)
    if not report:
        raise HTTPException(status_code=404, detail="Report not found")
    if report["status"] in ("resolved", "dismissed"):
        raise HTTPException(status_code=400, detail="Report already resolved")
    return report


@router.post("/reports/{report_id}/review")
@limiter.limit("60/hour")
async def start_report_review(
    request: Request,
    report_id: int,
    admin_uid: str = Depends(verify_admin),
    conn: asyncpg.Connection = Depends(get_db_conn),
):
    """Mark a report as being looked at, so another admin doesn't handle it twice."""
    async with conn.transaction():
        await _open_report(conn, report_id)
        await conn.execute("UPDATE reports SET status = 'in_review' WHERE id = $1", report_id)
        await moderation.log_admin_action(conn, admin_uid, "review_report", "report", str(report_id))
    return {"success": True, "message": f"Report {report_id} is in review"}


@router.post("/reports/{report_id}/resolve")
@limiter.limit("30/hour")
async def resolve_report(
    request: Request,
    report_id: int,
    resolution: ReportResolve,
    admin_uid: str = Depends(verify_admin),
    conn: asyncpg.Connection = Depends(get_db_conn),
):
    """
    Resolve a report and act on it:
      ban_user        ban the reported user (not if they're an admin or owner)
      delete_content  remove the reported listing (status 'removed'; restorable by an admin)
      warn, other     recorded only
    """
    async with conn.transaction():
        report = await _open_report(conn, report_id)

        # Check the action is possible BEFORE marking the report resolved
        if resolution.action == "ban_user" and not report["reported_uid"]:
            raise HTTPException(status_code=400, detail="This report isn't about a user")
        if resolution.action == "delete_content" and not report["reported_listing_id"]:
            raise HTTPException(status_code=400, detail="Only reported listings can be removed")
        if resolution.action == "ban_user":
            target = report["reported_uid"]
            target_is_admin = await conn.fetchval(
                "SELECT COALESCE(is_admin, FALSE) FROM users WHERE owner_firebase_uid = $1", target
            )
            if target == admin_uid or moderation.is_owner(target) or target_is_admin:
                raise HTTPException(status_code=403, detail="This user can't be banned (admin, owner or yourself)")

        cancelled_swaps = []
        if resolution.action == "delete_content":
            _, cancelled_swaps = await _set_listing_removed(
                conn, admin_uid, str(report["reported_listing_id"]),
                f"Report #{report_id}: {resolution.notes or report['report_type']}", removed=True,
            )

        await conn.execute(
            """
            UPDATE reports
            SET status = 'resolved', resolution_action = $1, resolution_notes = $2,
                resolved_by = $3, resolved_at = NOW()
            WHERE id = $4
            """,
            resolution.action, resolution.notes, admin_uid, report_id,
        )
        await moderation.log_admin_action(
            conn, admin_uid, "resolve_report", "report", str(report_id), resolution.notes,
            {"action": resolution.action},
        )

    await update_chat_status(conn, cancelled_swaps)

    result = {
        "success": True,
        "message": f"Report {report_id} resolved",
        "action_taken": resolution.action,
        "resolved_by": admin_uid,
    }

    if resolution.action == "ban_user":
        # After the report transaction: banning has its own transaction and Firebase calls.
        # The report stays resolved even if the ban fails, so this answers 200 either way and
        # says in user_banned / ban_error whether the ban happened: the admin must see that.
        try:
            await moderation.ban_user(
                conn, report["reported_uid"], admin_uid,
                f"Report #{report_id}: {resolution.notes or report['report_type']}", None,
            )
            result["user_banned"] = True
        except moderation.ModerationError as e:
            result["user_banned"] = False
            result["ban_error"] = str(e)
            result["message"] = f"Report {report_id} resolved, but the user wasn't banned: {e}"

    return result


@router.post("/reports/{report_id}/dismiss")
@limiter.limit("30/hour")
async def dismiss_report(
    request: Request,
    report_id: int,
    body: AdminNotes | None = Body(None),
    notes: str | None = Query(None, max_length=1000),
    admin_uid: str = Depends(verify_admin),
    conn: asyncpg.Connection = Depends(get_db_conn),
):
    """Dismiss a report as not actionable. Notes come in the JSON body (or, older clients, the query)."""
    reason = (body.notes if body else None) or notes
    async with conn.transaction():
        await _open_report(conn, report_id)
        await conn.execute(
            """
            UPDATE reports
            SET status = 'dismissed', resolution_action = 'dismiss', resolution_notes = $1,
                resolved_by = $2, resolved_at = NOW()
            WHERE id = $3
            """,
            reason, admin_uid, report_id,
        )
        await moderation.log_admin_action(conn, admin_uid, "dismiss_report", "report", str(report_id), reason)
    return {"success": True, "message": f"Report {report_id} dismissed"}


# ==================== BANK CHECKS ====================


@router.get("/bank-checks")
@limiter.limit("100/minute")
async def list_bank_checks_to_review(request: Request, conn: asyncpg.Connection = Depends(get_db_conn)):
    """Paid 1 euro checks that need a person: name unclear or missing, or account used before."""
    rows = await conn.fetch(
        """
        SELECT b.payment_id, b.user_uid, b.payer_name, b.created_at, u.name AS profile_name, u.email,
               EXISTS (SELECT 1 FROM bank_checks o
                       WHERE o.account_hash = b.account_hash AND o.user_uid != b.user_uid) AS account_used_before
        FROM bank_checks b JOIN users u ON u.owner_firebase_uid = b.user_uid
        WHERE b.status = 'review' AND u.deleted_at IS NULL
        ORDER BY b.created_at LIMIT 100
        """
    )
    return [dict(r) for r in rows]


@router.post("/bank-checks/{payment_id}/{decision}")
@limiter.limit("60/hour")
async def decide_bank_check(
    request: Request,
    payment_id: str,
    decision: Literal["approve", "refuse"],
    admin_uid: str = Depends(verify_admin),
    conn: asyncpg.Connection = Depends(get_db_conn),
):
    """Give or refuse the badge. It can't be given when the bank sent no name."""
    async with conn.transaction():
        check = await conn.fetchrow(
            "SELECT user_uid, payer_name FROM bank_checks"
            " WHERE payment_id = $1 AND status = 'review' FOR UPDATE",
            payment_id,
        )
        if not check:
            raise HTTPException(status_code=404, detail="Nothing to review for this payment")
        if decision == "approve":
            if not check["payer_name"]:
                raise HTTPException(status_code=400, detail="The bank sent no name, so this can't be approved")
            await conn.execute(
                "UPDATE users SET is_banking_verified = TRUE WHERE owner_firebase_uid = $1", check["user_uid"]
            )
        await conn.execute(
            "UPDATE bank_checks SET status = $2, updated_at = NOW() WHERE payment_id = $1",
            payment_id, "passed" if decision == "approve" else "failed",
        )
        await moderation.log_admin_action(
            conn, admin_uid, f"{decision}_bank_check", "user", check["user_uid"], details={"payment_id": payment_id}
        )
    return {"success": True}


# ==================== SWAP MANAGEMENT ====================


async def _listing_titles(conn, legs) -> dict[str, str]:
    """listing_id -> title for the given legs, one query per category (allowlisted)."""
    ids_by_category: dict[str, list] = {}
    for leg in legs:
        if leg["category"] in LISTING_CATEGORIES:
            ids_by_category.setdefault(leg["category"], []).append(leg["listing_id"])
    titles = {}
    for category, ids in ids_by_category.items():
        for row in await conn.fetch(
            f"SELECT listing_id, title FROM {category} WHERE listing_id = ANY($1::uuid[])", ids
        ):
            titles[str(row["listing_id"])] = row["title"]
    return titles


@router.get("/swaps")
@limiter.limit("100/minute")
async def get_swaps(
    request: Request,
    status: SwapStatus | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    conn: asyncpg.Connection = Depends(get_db_conn),
):
    """
    Swaps (swap chains), newest first. The requester is whoever proposed it (their leg was
    accepted first) or, for a gift, the person receiving it.
    """
    chains = await conn.fetch(
        """
        SELECT chain_id, status, created_at, updated_at, completed_at, cancelled_at, cancel_reason
        FROM swap_chains WHERE ($1::text IS NULL OR status = $1)
        ORDER BY created_at DESC LIMIT $2 OFFSET $3
        """,
        status, page_size, (page - 1) * page_size,
    )
    if not chains:
        return []
    chain_ids = [c["chain_id"] for c in chains]
    legs = await conn.fetch(
        """
        SELECT chain_id, from_user, to_user, listing_id, category, accepted, accepted_at
        FROM swap_legs WHERE chain_id = ANY($1::uuid[]) ORDER BY accepted_at NULLS LAST, created_at
        """,
        chain_ids,
    )
    uids = {leg["from_user"] for leg in legs} | {leg["to_user"] for leg in legs}
    people = {
        r["owner_firebase_uid"]: r
        for r in await conn.fetch(
            "SELECT owner_firebase_uid, email, name FROM users WHERE owner_firebase_uid = ANY($1::text[])", list(uids)
        )
    }
    titles = await _listing_titles(conn, legs)

    result = []
    for chain in chains:
        chain_legs = [leg for leg in legs if leg["chain_id"] == chain["chain_id"]]
        if not chain_legs:
            continue
        is_gift = len(chain_legs) == 1
        if is_gift:
            requester, recipient = chain_legs[0]["to_user"], chain_legs[0]["from_user"]
        else:
            requester = chain_legs[0]["from_user"]  # the proposer's leg was accepted first
            recipient = next(leg["to_user"] for leg in chain_legs if leg["from_user"] == requester)
        received = next((leg for leg in chain_legs if leg["to_user"] == requester), None)
        given = next((leg for leg in chain_legs if leg["from_user"] == requester), None)
        first_accepts = [leg["accepted_at"] for leg in chain_legs if leg["accepted"] and leg["accepted_at"]]
        result.append(SwapManagement(
            id=str(chain["chain_id"]),
            requester_uid=requester,
            requester_email=people.get(requester, {}).get("email"),
            requester_name=people.get(requester, {}).get("name"),
            recipient_uid=recipient,
            recipient_email=people.get(recipient, {}).get("email"),
            recipient_name=people.get(recipient, {}).get("name"),
            status=chain["status"],
            requested_item_title=titles.get(str(received["listing_id"])) if received else None,
            offered_item_title=titles.get(str(given["listing_id"])) if given else None,
            initiated_at=chain["created_at"],
            accepted_at=max(first_accepts) if chain["status"] in ("accepted", "completed") and first_accepts else None,
            completed_at=chain["completed_at"],
            cancelled_at=chain["cancelled_at"],
            is_gift=is_gift,
            legs_count=len(chain_legs),
            cancel_reason=chain["cancel_reason"],
        ))
    return result


@router.post("/swaps/{swap_id}/cancel")
@limiter.limit("20/hour")
async def admin_cancel_swap(
    request: Request,
    swap_id: str,
    body: AdminReason | None = Body(None),
    reason: str | None = Query(None, min_length=10, max_length=500),
    admin_uid: str = Depends(verify_admin),
    conn: asyncpg.Connection = Depends(get_db_conn),
):
    """Force-cancel a swap that hasn't completed. The reason (10+ characters) goes in the JSON body."""
    why = (body.reason if body else None) or reason
    if not why:
        raise HTTPException(status_code=422, detail="A reason (at least 10 characters) is required")
    _check_uuid(swap_id, "Swap")
    async with conn.transaction():
        swap = await conn.fetchrow("SELECT status FROM swap_chains WHERE chain_id = $1 FOR UPDATE", swap_id)
        if not swap:
            raise HTTPException(status_code=404, detail="Swap not found")
        if swap["status"] in ("completed", "cancelled"):
            raise HTTPException(status_code=400, detail="Cannot cancel a completed or already cancelled swap")
        await conn.execute(
            """
            UPDATE swap_chains
            SET status = 'cancelled', cancelled_at = NOW(), cancelled_by = $2, cancel_reason = $3, updated_at = NOW()
            WHERE chain_id = $1
            """,
            swap_id, admin_uid, ADMIN_CANCEL_PREFIX + why,
        )
        await moderation.log_admin_action(conn, admin_uid, "cancel_swap", "swap", swap_id, why)
    await update_chat_status(conn, [swap_id])
    return {"success": True, "message": "Swap cancelled by admin", "reason": why, "cancelled_by": admin_uid}


# ==================== LISTING MODERATION ====================


async def _set_listing_removed(
    conn, admin_uid: str, listing_id: str, reason: str, removed: bool
) -> tuple[str, list]:
    """Remove (status 'removed') or restore (back to 'published') a listing. Call inside a transaction.

    Returns the category and the swaps it cancelled (update their chats after the transaction)."""
    category = await find_listing_category(conn, listing_id)
    if not category:
        raise HTTPException(status_code=404, detail="Listing not found")
    current = await conn.fetchval(
        f"SELECT status FROM {category} WHERE listing_id = $1 FOR UPDATE", listing_id
    )
    if removed and current == "removed":
        raise HTTPException(status_code=400, detail="Listing is already removed")
    if not removed and current != "removed":
        raise HTTPException(status_code=400, detail="Only a removed listing can be restored")

    await conn.execute(
        f"UPDATE {category} SET status = $1, updated_at = NOW() WHERE listing_id = $2",
        "removed" if removed else "published", listing_id,
    )
    cancelled = []
    if removed:
        # Nobody can go ahead with a swap for a removed item
        cancelled = await conn.fetch(
            """
            UPDATE swap_chains
            SET status = 'cancelled', cancelled_at = NOW(), cancelled_by = $2, cancel_reason = $3, updated_at = NOW()
            WHERE status IN ('pending', 'accepted')
              AND chain_id IN (SELECT chain_id FROM swap_legs WHERE listing_id = $1)
            RETURNING chain_id
            """,
            listing_id, admin_uid, LISTING_REMOVED_SWAP_REASON,
        )
    await moderation.log_admin_action(
        conn, admin_uid, "remove_listing" if removed else "restore_listing", "listing", listing_id, reason,
        {"category": category, "previous_status": current, "cancelled_swaps": [str(r["chain_id"]) for r in cancelled]},
    )
    return category, [r["chain_id"] for r in cancelled]


@router.get("/listings")
@limiter.limit("100/minute")
async def get_listings(
    request: Request,
    category: str | None = Query(None),
    status: ListingStatusFilter = Query("all"),
    search: str | None = Query(None, max_length=100),
    owner_uid: str | None = Query(None, max_length=128),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    conn: asyncpg.Connection = Depends(get_db_conn),
):
    """Listings of every status (including removed), newest first, for moderation."""
    categories = [_check_category(category)] if category else LISTING_CATEGORIES
    conditions, params = [], []
    if status != "all":
        params.append(status)
        conditions.append(f"l.status = ${len(params)}")
    if search:
        params.append(_like_pattern(search))
        conditions.append(f"l.title ILIKE ${len(params)} ESCAPE '\\'")
    if owner_uid:
        params.append(owner_uid)
        conditions.append(f"l.owner_firebase_uid = ${len(params)}")
    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    union = " UNION ALL ".join(
        f"SELECT '{c}' AS category, l.listing_id, l.title, l.status, l.owner_firebase_uid, l.created_at "
        f"FROM {c} l {where}"
        for c in categories
    )
    total = await conn.fetchval(f"SELECT COUNT(*) FROM ({union}) x", *params)
    rows = await conn.fetch(
        f"""
        SELECT x.*, u.email AS owner_email, u.name AS owner_name
        FROM ({union}) x LEFT JOIN users u ON u.owner_firebase_uid = x.owner_firebase_uid
        ORDER BY x.created_at DESC LIMIT ${len(params) + 1} OFFSET ${len(params) + 2}
        """,
        *params, page_size, (page - 1) * page_size,
    )
    return PaginatedResponse(
        items=[{**dict(r), "listing_id": str(r["listing_id"])} for r in rows],
        total=total,
        page=page,
        page_size=page_size,
        total_pages=(total + page_size - 1) // page_size,
    )


@router.post("/listings/{listing_id}/remove")
@limiter.limit("30/hour")
async def remove_listing(
    request: Request,
    listing_id: str,
    body: AdminReason,
    admin_uid: str = Depends(verify_admin),
    conn: asyncpg.Connection = Depends(get_db_conn),
):
    """Take a listing down: hidden everywhere, open swaps for it cancelled, owner can't republish it."""
    _check_uuid(listing_id, "Listing")
    async with conn.transaction():
        category, cancelled_swaps = await _set_listing_removed(conn, admin_uid, listing_id, body.reason, removed=True)
    await update_chat_status(conn, cancelled_swaps)
    return {"success": True, "message": "Listing removed", "category": category}


@router.post("/listings/{listing_id}/restore")
@limiter.limit("30/hour")
async def restore_listing(
    request: Request,
    listing_id: str,
    body: AdminReason,
    admin_uid: str = Depends(verify_admin),
    conn: asyncpg.Connection = Depends(get_db_conn),
):
    """Undo a removal: the listing is published again."""
    _check_uuid(listing_id, "Listing")
    async with conn.transaction():
        category, _ = await _set_listing_removed(conn, admin_uid, listing_id, body.reason, removed=False)
    return {"success": True, "message": "Listing restored", "category": category}


# ==================== AUDIT LOG ====================


@router.get("/actions")
@limiter.limit("100/minute")
async def get_admin_actions(
    request: Request,
    target_type: Literal["user", "listing", "report", "swap"] | None = Query(None),
    target_id: str | None = Query(None, max_length=128),
    admin_uid: str | None = Query(None, max_length=128),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    conn: asyncpg.Connection = Depends(get_db_conn),
):
    """The audit log: who did what, to what, when and why. Read-only; entries are never changed."""
    conditions, params = [], []
    for column, value in (("target_type", target_type), ("target_id", target_id), ("admin_uid", admin_uid)):
        if value:
            params.append(value)
            conditions.append(f"a.{column} = ${len(params)}")
    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    total = await conn.fetchval(f"SELECT COUNT(*) FROM admin_actions a {where}", *params)
    rows = await conn.fetch(
        f"""
        SELECT a.id, a.admin_uid, u.email AS admin_email, a.action, a.target_type, a.target_id,
               a.reason, a.details, a.created_at
        FROM admin_actions a LEFT JOIN users u ON u.owner_firebase_uid = a.admin_uid
        {where}
        ORDER BY a.created_at DESC, a.id DESC LIMIT ${len(params) + 1} OFFSET ${len(params) + 2}
        """,
        *params, page_size, (page - 1) * page_size,
    )
    return PaginatedResponse(
        items=[dict(r) for r in rows],
        total=total,
        page=page,
        page_size=page_size,
        total_pages=(total + page_size - 1) // page_size,
    )


# ==================== ANALYTICS ====================


@router.get("/analytics/growth")
@limiter.limit("60/minute")
async def get_growth_analytics(
    request: Request,
    days: int = Query(30, ge=7, le=365),
    conn: asyncpg.Connection = Depends(get_db_conn),
):
    """Daily signups, swaps and new listings for the last N days (7 to 365)."""
    start_date = datetime.now() - timedelta(days=days)
    user_signups = await conn.fetch(
        """
        SELECT DATE(created_at) AS date, COUNT(*) AS count
        FROM users WHERE created_at >= $1 GROUP BY DATE(created_at) ORDER BY date
        """,
        start_date,
    )
    swap_activity = await conn.fetch(
        """
        SELECT DATE(created_at) AS date, COUNT(*) AS total,
               COUNT(*) FILTER (WHERE status = 'completed') AS completed
        FROM swap_chains WHERE created_at >= $1 GROUP BY DATE(created_at) ORDER BY date
        """,
        start_date,
    )
    listing_activity = await conn.fetch(
        f"""
        SELECT date, category, SUM(count) AS count
        FROM ({_daily_listing_counts_sql()}) combined
        GROUP BY date, category ORDER BY date
        """,
        start_date,
    )
    return {
        "period_days": days,
        "start_date": start_date.isoformat(),
        "user_signups": [dict(row) for row in user_signups],
        "swap_activity": [dict(row) for row in swap_activity],
        "listing_activity": [dict(row) for row in listing_activity],
    }


@router.get("/analytics/categories")
@limiter.limit("60/minute")
async def get_category_analytics(
    request: Request,
    conn: asyncpg.Connection = Depends(get_db_conn),
):
    """Listings, swaps and success rate per category (a swap counts for each category it involves)."""
    rows = await conn.fetch(
        f"""
        SELECT category, total_listings, active_listings,
               COALESCE(total_swaps, 0) AS total_swaps,
               COALESCE(completed_swaps, 0) AS completed_swaps,
               CASE WHEN COALESCE(total_swaps, 0) > 0
                    THEN ROUND(100.0 * COALESCE(completed_swaps, 0) / total_swaps, 2) ELSE 0 END AS success_rate
        FROM ({_listing_counts_sql()}) listing_counts
        LEFT JOIN (
            SELECT l.category,
                   COUNT(DISTINCT c.chain_id) AS total_swaps,
                   COUNT(DISTINCT c.chain_id) FILTER (WHERE c.status = 'completed') AS completed_swaps
            FROM swap_legs l JOIN swap_chains c ON c.chain_id = l.chain_id
            GROUP BY l.category
        ) swap_counts USING (category)
        ORDER BY total_listings DESC
        """
    )
    return [dict(row) for row in rows]
