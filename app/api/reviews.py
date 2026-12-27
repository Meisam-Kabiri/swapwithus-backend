import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from app.database.connection import get_pool_from_request
from app.middleware.auth import extract_firebase_user_uid, get_optional_firebase_uid, require_verified_email
from app.middleware.rate_limit import limiter
from app.models.swap import ReviewCreate, ReviewUpdate
from app.services.listing_privacy import first_name_only

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


router = APIRouter(prefix="/reviews", tags=["reviews"])


async def _swap_for_review(conn, chain_id: str, uid: str) -> dict:
    """
    What this user may write about a swap chain:
      status        the chain's status (only 'completed' can be reviewed)
      is_gift       a 1-leg chain: something given for free
      counterparts  the people this user gave to or received from
      kind          'thanks' for a gift (only its receiver writes one, to the giver),
                    'review' for a swap
    Raises 404 if the chain doesn't exist, 403 if the user isn't in it.
    """
    try:
        uuid.UUID(str(chain_id))
    except ValueError:
        raise HTTPException(status_code=404, detail="Swap not found")
    status = await conn.fetchval("SELECT status FROM swap_chains WHERE chain_id = $1", chain_id)
    if status is None:
        raise HTTPException(status_code=404, detail="Swap not found")
    legs = await conn.fetch("SELECT from_user, to_user FROM swap_legs WHERE chain_id = $1", chain_id)
    if not any(uid in (leg["from_user"], leg["to_user"]) for leg in legs):
        raise HTTPException(status_code=403, detail="You are not a participant in this swap")

    is_gift = len(legs) == 1
    if is_gift:
        # only the receiver thanks the giver
        counterparts = {leg["from_user"] for leg in legs if leg["to_user"] == uid}
    else:
        counterparts = {leg["to_user"] for leg in legs if leg["from_user"] == uid} | {
            leg["from_user"] for leg in legs if leg["to_user"] == uid
        }
    return {
        "status": status,
        "is_gift": is_gift,
        "counterparts": counterparts,
        "kind": "thanks" if is_gift else "review",
    }


async def _refresh_review_stats(conn, uid: str) -> None:
    """Recalculate a user's review stats. Only star reviews count; thank-you notes have no stars."""
    await conn.execute(
        """
        UPDATE users
        SET total_reviews = (
                SELECT COUNT(*)::INTEGER FROM reviews WHERE reviewee_uid = $1 AND kind = 'review'
            ),
            average_rating = COALESCE(
                (SELECT AVG(rating)::DECIMAL(3,2) FROM reviews WHERE reviewee_uid = $1 AND kind = 'review'),
                0.00
            ),
            trust_score = COALESCE(
                (SELECT (AVG(rating) * 10 + COUNT(*))::INTEGER FROM reviews
                 WHERE reviewee_uid = $1 AND kind = 'review'),
                0
            )
        WHERE owner_firebase_uid = $1
        """,
        uid,
    )


@router.post("", dependencies=[Depends(require_verified_email)])
@limiter.limit("10/hour")
async def create_review(
    request: Request,
    review: ReviewCreate,
    reviewer_uid: str = Depends(extract_firebase_user_uid),
):
    """
    Create a review for a completed swap.
    Can only review if swap is completed and haven't reviewed yet.
    """
    # Verify reviewer is not reviewing themselves
    if reviewer_uid == review.reviewee_uid:
        raise HTTPException(status_code=400, detail="Cannot review yourself")

    try:
        async with get_pool_from_request(request).acquire() as conn:
            async with conn.transaction():
                # The swap (chain) must exist, include the reviewer and be completed
                swap = await _swap_for_review(conn, review.swap_id, reviewer_uid)
                if swap["status"] != "completed":
                    raise HTTPException(status_code=400, detail="Can only review completed swaps")
                if review.kind != swap["kind"]:
                    detail = (
                        "This was a gift: leave a thank-you note instead of stars"
                        if swap["is_gift"] else "Thank-you notes are for gifts; rate this swap instead"
                    )
                    raise HTTPException(status_code=400, detail=detail)
                if review.reviewee_uid not in swap["counterparts"]:
                    raise HTTPException(
                        status_code=400,
                        detail="You can only write about someone you swapped with in this swap",
                    )

                # Check if already written
                existing_review = await conn.fetchval(
                    "SELECT 1 FROM reviews WHERE reviewer_uid = $1 AND reviewee_uid = $2 AND swap_id = $3",
                    reviewer_uid, review.reviewee_uid, review.swap_id,
                )
                if existing_review:
                    raise HTTPException(status_code=400, detail="You have already written about this person for this swap")

                # Insert review
                review_dict = review.model_dump()
                review_row = await conn.fetchrow(
                    """
                    INSERT INTO reviews (reviewer_uid, reviewee_uid, swap_id, kind, rating,
                                        communication_rating, item_condition_rating, timeliness_rating, comment)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                    RETURNING review_id, created_at, updated_at, reviewer_uid, reviewee_uid, swap_id, kind,
                              rating, communication_rating, item_condition_rating, timeliness_rating, comment
                    """,
                    reviewer_uid,
                    review_dict["reviewee_uid"],
                    review_dict["swap_id"],
                    review_dict["kind"],
                    review_dict["rating"],
                    review_dict.get("communication_rating"),
                    review_dict.get("item_condition_rating"),
                    review_dict.get("timeliness_rating"),
                    review_dict.get("comment"),
                )

                # Update reviewee's stats (star reviews only)
                await _refresh_review_stats(conn, review.reviewee_uid)

                result = dict(review_row)
                # Convert UUID to string
                result["review_id"] = str(result["review_id"])
                result["swap_id"] = str(result["swap_id"])
                # Convert datetime to ISO string
                result["created_at"] = result["created_at"].isoformat()
                result["updated_at"] = result["updated_at"].isoformat()

                logger.info(f"User {reviewer_uid} created review for {review.reviewee_uid} on swap {review.swap_id}")
                return JSONResponse(status_code=201, content=result)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating review: {type(e).__name__}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to create review. Please try again.")


@router.get("/user/{user_uid}")
@limiter.limit("100/minute")
async def get_user_reviews(
    request: Request,
    user_uid: str,
    _viewer: str | None = Depends(get_optional_firebase_uid),  # public: visitors see reviews too
):
    """
    Get all reviews for a specific user (reviews they received), and their stats.
    Public, like the rest of the profile: writers are shown by first name only.
    """
    try:
        async with get_pool_from_request(request).acquire() as conn:
            # A deleted account has no profile: the reviews about it are kept hidden (fraud history)
            if await conn.fetchval(
                "SELECT deleted_at IS NOT NULL FROM users WHERE owner_firebase_uid = $1", user_uid
            ):
                raise HTTPException(status_code=404, detail="User not found")

            reviews_rows = await conn.fetch(
                """
                SELECT r.review_id, r.created_at, r.updated_at, r.reviewer_uid, r.reviewee_uid,
                       r.swap_id, r.kind, r.rating, r.communication_rating, r.item_condition_rating,
                       r.timeliness_rating, r.comment,
                       u.name as reviewer_name,
                       (r.reviewer_uid IS NULL OR u.deleted_at IS NOT NULL) AS reviewer_deleted
                FROM reviews r
                LEFT JOIN users u ON r.reviewer_uid = u.owner_firebase_uid
                WHERE r.reviewee_uid = $1
                ORDER BY r.created_at DESC
                """,
                user_uid,
            )

            reviews = []
            for row in reviews_rows:
                # The writer deleted their account: the review stays, shown as "Deleted user"
                gone = row["reviewer_deleted"]
                review_dict = {
                    "reviewId": str(row["review_id"]),
                    "swapId": str(row["swap_id"]),
                    "kind": row["kind"],  # "review" or "thanks"
                    "reviewerUid": None if gone else row["reviewer_uid"],
                    "revieweeUid": row["reviewee_uid"],
                    "rating": row["rating"],
                    "communicationRating": row["communication_rating"],
                    "itemConditionRating": row["item_condition_rating"],
                    "timelinessRating": row["timeliness_rating"],
                    "comment": row["comment"],
                    "reviewerName": None if gone else first_name_only(row["reviewer_name"]),
                    "reviewerDeleted": gone,
                    "createdAt": row["created_at"].isoformat(),
                    "updatedAt": row["updated_at"].isoformat(),
                }
                reviews.append(review_dict)

            # Get stats
            stats_row = await conn.fetchrow(
                """
                SELECT total_reviews, average_rating, total_swaps_completed, trust_score
                FROM users
                WHERE owner_firebase_uid = $1
                """,
                user_uid,
            )

            if stats_row:
                stats = {
                    "total_reviews": stats_row["total_reviews"] or 0,
                    "average_rating": float(stats_row["average_rating"]) if stats_row["average_rating"] else 0.0,
                    "total_swaps_completed": stats_row["total_swaps_completed"] or 0,
                    "trust_score": stats_row["trust_score"] or 0
                }
            else:
                stats = {"total_reviews": 0, "average_rating": 0.0, "total_swaps_completed": 0, "trust_score": 0}

            return JSONResponse(status_code=200, content={"reviews": reviews, "stats": stats})

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching reviews for user {user_uid}: {type(e).__name__}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch reviews. Please try again.")


@router.get("/my-reviews")
@limiter.limit("100/minute")
async def get_my_reviews(
    request: Request,
    uid: str = Depends(extract_firebase_user_uid),
):
    """
    Get all reviews written by the current user (reviews they gave).
    """
    try:
        async with get_pool_from_request(request).acquire() as conn:
            reviews_rows = await conn.fetch(
                """
                SELECT r.review_id, r.created_at, r.updated_at, r.reviewer_uid, r.reviewee_uid,
                       r.swap_id, r.kind, r.rating, r.communication_rating, r.item_condition_rating,
                       r.timeliness_rating, r.comment,
                       u.name as reviewee_name, u.deleted_at IS NOT NULL AS reviewee_deleted
                FROM reviews r
                LEFT JOIN users u ON r.reviewee_uid = u.owner_firebase_uid
                WHERE r.reviewer_uid = $1
                ORDER BY r.created_at DESC
                """,
                uid,
            )

            reviews = []
            for row in reviews_rows:
                review_dict = {
                    "reviewId": str(row["review_id"]),
                    "swapId": str(row["swap_id"]),
                    "kind": row["kind"],  # "review" or "thanks"
                    "reviewerUid": row["reviewer_uid"],
                    "revieweeUid": row["reviewee_uid"],
                    "rating": row["rating"],
                    "communicationRating": row["communication_rating"],
                    "itemConditionRating": row["item_condition_rating"],
                    "timelinessRating": row["timeliness_rating"],
                    "comment": row["comment"],
                    # the person reviewed deleted their account: no name or profile to show
                    "revieweeName": None if row["reviewee_deleted"] else row["reviewee_name"],
                    "revieweeDeleted": bool(row["reviewee_deleted"]),
                    "createdAt": row["created_at"].isoformat(),
                    "updatedAt": row["updated_at"].isoformat(),
                }
                reviews.append(review_dict)

            return JSONResponse(status_code=200, content={"reviews": reviews})

    except Exception as e:
        logger.error(f"Error fetching reviews by user {uid}: {type(e).__name__}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch reviews. Please try again.")


@router.get("/can-review/{swap_id}")
@limiter.limit("100/minute")
async def can_review_swap(
    request: Request,
    swap_id: str,
    uid: str = Depends(extract_firebase_user_uid),
):
    """
    Check if current user can review a swap.
    Returns can_review boolean and reason if not.
    """
    try:
        async with get_pool_from_request(request).acquire() as conn:
            try:
                swap = await _swap_for_review(conn, swap_id, uid)
            except HTTPException as e:
                return JSONResponse(status_code=200, content={"can_review": False, "reason": e.detail})

            if swap["status"] != "completed":
                return JSONResponse(
                    status_code=200, content={"can_review": False, "reason": "Swap must be completed before reviewing"}
                )

            written = {
                row["reviewee_uid"]
                for row in await conn.fetch(
                    "SELECT reviewee_uid FROM reviews WHERE reviewer_uid = $1 AND swap_id = $2", uid, swap_id
                )
            }
            remaining = sorted(swap["counterparts"] - written)
            if not remaining:
                reason = "You have already written about this swap" if written else "Nothing to review in this swap"
                return JSONResponse(status_code=200, content={"can_review": False, "reason": reason})

            # kind tells the frontend which form to show: stars ("review") or a note ("thanks")
            return JSONResponse(
                status_code=200, content={"can_review": True, "kind": swap["kind"], "reviewees": remaining}
            )

    except Exception as e:
        logger.error(f"Error checking review eligibility for swap {swap_id}: {type(e).__name__}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to check review eligibility. Please try again.")


@router.patch("/{review_id}")
@limiter.limit("10/hour")
async def update_review(
    request: Request,
    review_id: str,
    review_update: ReviewUpdate,
    uid: str = Depends(extract_firebase_user_uid),
):
    """
    Update an existing review.
    Only the reviewer can update their own review.
    """
    try:
        async with get_pool_from_request(request).acquire() as conn:
            async with conn.transaction():
                # Verify review exists and user is reviewer
                review_row = await conn.fetchrow(
                    "SELECT reviewer_uid, reviewee_uid, rating, kind FROM reviews WHERE review_id = $1", review_id
                )

                if not review_row:
                    raise HTTPException(status_code=404, detail="Review not found")

                if review_row["reviewer_uid"] != uid:
                    raise HTTPException(status_code=403, detail="You can only update your own reviews")

                # Build update query dynamically
                update_dict = review_update.model_dump(exclude_none=True)
                if not update_dict:
                    raise HTTPException(status_code=400, detail="No fields to update")
                if review_row["kind"] == "thanks" and set(update_dict) - {"comment"}:
                    raise HTTPException(status_code=400, detail="A thank-you note has no stars")

                set_clauses = []
                values = []
                param_num = 1

                for key, value in update_dict.items():
                    set_clauses.append(f"{key} = ${param_num}")
                    values.append(value)
                    param_num += 1

                set_clauses.append(f"updated_at = NOW()")
                values.append(review_id)

                query = f"UPDATE reviews SET {', '.join(set_clauses)} WHERE review_id = ${param_num}"

                result = await conn.execute(query, *values)

                if result == "UPDATE 0":
                    raise HTTPException(status_code=404, detail="Review not found")

                # Recalculate reviewee's stats if rating changed
                if "rating" in update_dict:
                    await _refresh_review_stats(conn, review_row["reviewee_uid"])

                logger.info(f"User {uid} updated review {review_id}")
                return JSONResponse(status_code=200, content={"message": "Review updated successfully"})

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating review {review_id}: {type(e).__name__}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to update review. Please try again.")


@router.delete("/{review_id}")
@limiter.limit("10/hour")
async def delete_review(
    request: Request,
    review_id: str,
    uid: str = Depends(extract_firebase_user_uid),
):
    """
    Delete a review.
    Only the reviewer can delete their own review.
    """
    try:
        async with get_pool_from_request(request).acquire() as conn:
            async with conn.transaction():
                # Verify review exists and user is reviewer
                review_row = await conn.fetchrow(
                    "SELECT reviewer_uid, reviewee_uid FROM reviews WHERE review_id = $1", review_id
                )

                if not review_row:
                    raise HTTPException(status_code=404, detail="Review not found")

                if review_row["reviewer_uid"] != uid:
                    raise HTTPException(status_code=403, detail="You can only delete your own reviews")

                reviewee_uid = review_row["reviewee_uid"]

                # Delete review
                result = await conn.execute("DELETE FROM reviews WHERE review_id = $1", review_id)

                if result == "DELETE 0":
                    raise HTTPException(status_code=404, detail="Review not found")

                # Update reviewee's stats
                await _refresh_review_stats(conn, reviewee_uid)

                logger.info(f"User {uid} deleted review {review_id}")
                return JSONResponse(status_code=200, content={"message": "Review deleted successfully"})

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting review {review_id}: {type(e).__name__}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete review. Please try again.")
