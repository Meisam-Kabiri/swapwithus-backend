"""
Aggregate listings API endpoint.

Returns all user's listings across all categories (homes, books, clothes, caravans, others).
"""

import asyncio
import json
import logging
import uuid
from typing import List

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, ValidationError

from app.constants import (ACCOUNT_HAS_NO_EMAIL, CATEGORY_NOT_OPEN, LISTING_CATEGORIES, LIVE_CATEGORIES,
                           OWNER_LOCKED_STATUSES)
from app.database.connection import get_pool_from_request
from app.database.query_builder import QueryBuilder
from app.middleware.auth import (FirebaseUser, extract_firebase_user_uid, get_firebase_user,
                                 get_optional_firebase_uid, require_verified_email)
from app.middleware.rate_limit import limiter
from app.models.image import ImageMetadataCollection
from app.models.listing_registry import LISTING_MODELS
from app.models.offer_rules import OFFER_RULE_COLUMNS, offer_rule_error
from app.services.places import place_error
from app.services.gcp_image_service import (delete_all_images_from_storage,
                                            delete_image_from_storage, upload_photo_to_storage)
from app.services.chat_status import update_chat_status
from app.services.moderation import is_banned
from app.services.swap_chain_service import (cancel_pending_requests_for_listing,
                                              listings_already_in_active_chain)
from app.services.listing_privacy import (OWNER_DETAIL_FIELDS, PRIVATE_LISTING_FIELDS,
                                          can_view_exact_location)
from app.services.wishlist_matcher import match_new_listing_against_wishlists
from app.utils.cdn_auth import build_cdn_image_url, cdn_url_sql

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

router = APIRouter(prefix="/listings", tags=["listings"])

# First bytes of every real JPEG and PNG file. The content type comes from the browser and
# can say anything, so the file itself is checked too.
IMAGE_SIGNATURES = {"image/jpeg": b"\xff\xd8\xff", "image/png": b"\x89PNG\r\n\x1a\n"}
MAX_IMAGE_BYTES = 5 * 1024 * 1024


def _check_image(image: UploadFile) -> None:
    """Refuse anything that isn't a real JPEG or PNG under 5 MB."""
    signature = IMAGE_SIGNATURES.get(image.content_type or "")
    if signature is None:
        raise HTTPException(400, "Only JPEG and PNG images are allowed")

    image.file.seek(0)
    if image.file.read(len(signature)) != signature:
        raise HTTPException(400, "Only JPEG and PNG images are allowed")

    image.file.seek(0, 2)  # Move to end of file to get size
    size = image.file.tell()
    image.file.seek(0)  # Reset to start for future reads
    if size > MAX_IMAGE_BYTES:
        raise HTTPException(400, "Each image must be less than 5MB")


def _parse_listing(model: type[BaseModel], listing_json: str) -> BaseModel:
    """
    Validate the listing form field. Invalid input is the user's mistake, so 422 with the field
    errors, not a 500. The submitted values themselves aren't echoed back or logged.
    """
    try:
        return model.model_validate_json(listing_json)
    except ValidationError as e:
        raise HTTPException(
            status_code=422,
            detail=e.errors(include_url=False, include_context=False, include_input=False),
        )


def _category_of(listing_json: str) -> str:
    """The category named in the listing form field. Broken JSON is the sender's mistake: 422."""
    try:
        data = json.loads(listing_json)
    except ValueError:
        raise HTTPException(422, "The listing data isn't valid JSON") from None
    category = data.get("category") if isinstance(data, dict) else None
    return category.lower() if isinstance(category, str) else ""


def _check_listing_id(listing_id: str) -> None:
    """A listing id that isn't a UUID can't exist: 404, instead of a database error (500)."""
    try:
        uuid.UUID(listing_id)
    except ValueError:
        raise HTTPException(404, "Listing not found") from None


@router.get("/me")
@limiter.limit("60/minute")
async def get_my_all_listings(
    request: Request,
    uid: str = Depends(extract_firebase_user_uid),
):
    """
    Get all authenticated user's listings across all categories.

    Returns listings grouped by category with images aggregated as JSON arrays.
    Each listing includes signed CDN URLs for secure image access.

    Returns:
        {
            "homes": List[Dict],
            "books": List[Dict],
            "clothes": List[Dict],
            "caravans": List[Dict],
            "total": int
        }
    """
    async def fetch_category(category: str):
        """Fetch listings for a single category."""
        async with get_pool_from_request(request).acquire() as conn:
            query = QueryBuilder.build_get_listings_by_owner_id_query(category)
            logger.info(f"Fetching {category} listings for user {uid}")
            return await conn.fetch(query, uid)

    try:
        # Fetch all categories in parallel (one connection per category from the pool)
        # Categories that aren't open (homes, caravans for now) come back empty
        async def no_rows():
            return []

        rows_per_category = await asyncio.gather(
            *(fetch_category(category) if category in LIVE_CATEGORIES else no_rows()
              for category in LISTING_CATEGORIES)
        )

        def process_rows(rows, category):
            """Convert database rows to camelCase dicts (the response model parses the images JSON)."""
            response_model = LISTING_MODELS[category].response
            return [response_model.model_validate(dict(row)).model_dump(by_alias=True) for row in rows]

        # Process and return grouped by category
        result = {
            category: process_rows(rows, category)
            for category, rows in zip(LISTING_CATEGORIES, rows_per_category)
        }
        result["total"] = sum(len(rows) for rows in rows_per_category)

        logger.info(f"Fetched {result['total']} listings for user {uid}")
        return result

    except Exception as e:
        logger.error(f"Error fetching user listings: {type(e).__name__}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch listings")


@router.post("", dependencies=[Depends(require_verified_email)])
@limiter.limit("15/hour")
async def create_listing(
    request: Request,
    listing: str = Form(...),
    images: List[UploadFile] = File(...),
    firebase_user: FirebaseUser = Depends(get_firebase_user),
):
    """
    Create a new home listing with images.

    Uploads images to cloud storage in parallel, then saves listing and image
    metadata to the database. Supports up to 20 images per listing.
    """
    user_uid = firebase_user.uid

    category = _category_of(listing)
    if category not in LISTING_CATEGORIES:
        raise HTTPException(400, "Invalid category provided")
    if category not in LIVE_CATEGORIES:
        raise HTTPException(400, CATEGORY_NOT_OPEN)

    # users.email can't be empty, so an account with no email needs an existing row.
    # Checked before any upload so a rejected request leaves no files behind.
    if not firebase_user.email:
        async with get_pool_from_request(request).acquire() as conn:
            user_exists = await conn.fetchval(
                "SELECT 1 FROM users WHERE owner_firebase_uid = $1", user_uid
            )
        if not user_exists:
            raise HTTPException(400, ACCOUNT_HAS_NO_EMAIL)

    uploaded_urls = []
    try:
        # Parse and validate input
        listing_data = _parse_listing(LISTING_MODELS[category].create, listing)
        listing_data_dict = listing_data.model_dump(exclude_none=True, exclude_unset=True)

        offer_error = offer_rule_error(
            category, listing_data_dict.get("offer_type"), listing_data_dict.get("exchange_mode")
        )
        if offer_error:
            raise HTTPException(422, offer_error)

        # A real city in that country, saved with its correct spelling and the country's code
        code, city, place_problem = place_error(listing_data_dict.get("country"), listing_data_dict.get("city"))
        if place_problem:
            raise HTTPException(422, place_problem)
        listing_data_dict["country"], listing_data_dict["city"] = code, city

        # The owner is whoever the login token says
        listing_data_dict["owner_firebase_uid"] = user_uid

        metadata_collection = _parse_listing(ImageMetadataCollection, listing)
        metadata_collection_dict = metadata_collection.model_dump(exclude_none=True)
        images_metadata = metadata_collection_dict["images_metadata"]

        # Validate image count
        if len(images) > 20:
            raise HTTPException(400, "Maximum 20 images allowed per listing")

        if len(images) != len(images_metadata):
            raise HTTPException(400, "Image count doesn't match metadata count")

        for image in images:
            _check_image(image)

        generated_listing_id = str(uuid.uuid4())
        listing_data_dict["listing_id"] = generated_listing_id

        logger.info(
            f"Creating listing {generated_listing_id} for user {user_uid} with {len(images)} images"
        )
    except HTTPException:
        # Re-raise HTTP exceptions (already have proper status codes)
        raise

    # STEP 1: Upload images FIRST (outside transaction) - IN PARALLEL
    # This prevents holding DB connections during slow uploads
    #
    # TODO(scaling): Move image bytes OFF this server entirely.
    # Today every uploaded byte flows THROUGH this Cloud Run instance: we receive
    # the full multipart payload and pass each image to GCS unchanged, while the
    # client's request hangs open. That costs upload bandwidth and memory on the
    # request path, and risks OOM under concurrent uploads.
    #
    # Images are NOT resized or optimized anywhere (not here, not in the frontend,
    # not by Cloudflare: worker.js only proxies the file). The original file is
    # stored as uploaded, including its EXIF metadata, which can hold the GPS
    # location where the photo was taken.
    #
    # Target architecture (do this when uploads start hurting, not before):
    #   1. Client asks for upload slots -> this endpoint returns short-lived GCS
    #      *signed upload URLs* (just signatures, no bytes touch us).
    #   2. Client uploads each image DIRECTLY to GCS, bypassing this server.
    #   3. Client posts back the object paths; we only write the listing + image
    #      rows (tiny, fast) - no image bytes here.
    #   4. A GCS "object finalized" event (Eventarc -> a Cloud Run worker, or
    #      Cloud Tasks) strips metadata (GPS) and does the resize/optimize/thumbnail
    #      OFF the request path.
    #      If that worker dies mid-job it's retried durably (Cloud Run-safe),
    #      unlike in-process background work which is killed on scale-in.
    # Net: this endpoint handles only small JSON; heavy work is async + retryable.

    upload_tasks = [
        upload_photo_to_storage(images[i], listing_id=generated_listing_id, category=category)
        for i in range(len(images))
    ]

    # Upload all images in parallel (2x-10x faster than sequential).
    # return_exceptions=True so a partial failure still hands back the URLs that
    # DID upload - otherwise those blobs would be orphaned with no way to clean them.
    upload_results = await asyncio.gather(*upload_tasks, return_exceptions=True)
    uploaded_urls = [r for r in upload_results if not isinstance(r, BaseException)]
    upload_failures = [r for r in upload_results if isinstance(r, BaseException)]

    if upload_failures:
        logger.error(
            f"Failed to upload {len(upload_failures)}/{len(upload_results)} images: "
            f"{upload_failures[0]}"
        )
        # Clean up any successfully uploaded images
        for url in uploaded_urls:
            try:
                await delete_image_from_storage(url)
            except Exception as cleanup_error:
                logger.error(f"Failed to cleanup {url}: {cleanup_error}")
        raise HTTPException(500, "Failed to upload images")

    # Build image records for database
    image_table_records = []
    for index, metadata in enumerate(images_metadata):
        image_record = metadata.copy()
        image_record["owner_firebase_uid"] = user_uid
        image_record["listing_id"] = generated_listing_id
        image_record["category"] = category
        public_url = uploaded_urls[index]
        image_record["public_url"] = public_url

        # e.g. https://cdn.swapwithus.com/homes/listing-id.jpg (local: the storage emulator)
        image_record["cdn_url"] = build_cdn_image_url(public_url)

        image_table_records.append(image_record)

    logger.info(f"Successfully uploaded {len(uploaded_urls)} images in parallel")

    # STEP 2: Save to database (fast transaction, no blocking I/O)
    create_user_query = """
        INSERT INTO users (owner_firebase_uid, email, name, profile_image, created_at, updated_at)
        VALUES ($1, $2, $3, $4, NOW(), NOW())
        ON CONFLICT (owner_firebase_uid) DO NOTHING
    """

    insert_query = """
        INSERT INTO images (
            owner_firebase_uid,
            listing_id,
            category,
            public_url,
            cdn_url,
            tag,
            caption,
            is_hero,
            sort_order
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
    """

    try:
        async with get_pool_from_request(request).acquire() as conn:
            async with conn.transaction():
                # Create user if doesn't exist. The email comes from the token, never the request.
                if firebase_user.email:
                    await conn.execute(
                        create_user_query,
                        user_uid,
                        firebase_user.email,
                        firebase_user.name,
                        firebase_user.picture,
                    )

                # Create listing - build query without executing
                insert_query, insert_values = QueryBuilder.build_insert_query(
                    listing_data_dict, category
                )
                await conn.execute(insert_query, *insert_values)

                # Insert image records
                image_data = [
                    (
                        record["owner_firebase_uid"],
                        record["listing_id"],
                        record["category"],
                        record["public_url"],
                        record["cdn_url"],
                        record.get("tag"),
                        record.get("caption"),
                        record["is_hero"],
                        record["sort_order"],
                    )
                    for record in image_table_records
                ]
                insert_query_image = """
                  INSERT INTO images (
                      owner_firebase_uid,
                      listing_id,
                      category,
                      public_url,
                      cdn_url,
                      tag,
                      caption,
                      is_hero,
                      sort_order
                  )
                  VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
              """
                await conn.executemany(insert_query_image, image_data)

            # Notify matching wishlists (Wishlist Magnet).
            # Runs AFTER the listing+images transaction has committed, so matching
            # never holds the write transaction open. Best-effort: a failure here
            # must not fail the listing that was already created.
            try:
                match_count = await match_new_listing_against_wishlists(
                    conn, category, listing_data_dict
                )
                if match_count:
                    logger.info(f"Listing {generated_listing_id} matched {match_count} wishlist(s)")
            except Exception as match_error:
                logger.error(f"Wishlist matching failed for listing {generated_listing_id}: {match_error}")

        logger.info(f"Successfully created listing {generated_listing_id}")

        return {
            "id": str(generated_listing_id),
            "message": "Home listing created successfully",
            "image_count": len(uploaded_urls),
        }

    except HTTPException:
        # Re-raise HTTP exceptions (already have proper status codes)
        raise

    except Exception as e:
        logger.error(f"Error creating listing: {type(e).__name__}: {str(e)}", exc_info=True)

        # Clean up uploaded images if database save failed
        if uploaded_urls:
            logger.info(f"Cleaning up {len(uploaded_urls)} uploaded images")
            await delete_all_images_from_storage(uploaded_urls)

        # Don't expose internal error details to user
        raise HTTPException(status_code=500, detail="Failed to create listing. Please try again.")


@router.get("/{category}/{listing_id}")
@limiter.limit("60/minute")
async def get_listing_detail(
    request: Request,
    category: str,
    listing_id: str,
    viewer_uid: str | None = Depends(get_optional_firebase_uid),
):
    """
    Get details of a single listing by ID and category.

    Returns the listing details including images with signed CDN URLs. A home's exact
    location is included only for its owner and the other side of an accepted swap.
    """
    category = category.lower()
    if category not in LISTING_CATEGORIES:
        raise HTTPException(400, "Invalid category provided")
    _check_listing_id(listing_id)
    if category not in LIVE_CATEGORIES:
        raise HTTPException(404, "Listing not found")

    try:
        table_name = category
        gcloud_folder_name = category
        async with get_pool_from_request(request).acquire() as conn:
            query = f"""
              SELECT
                    l.*,
                    '{category}' as category,
                    json_agg(
                        json_build_object(
                            'public_url', i.public_url,
                            'cdn_url', {cdn_url_sql()},
                            'tag', i.tag,
                            'caption', i.caption,
                            'is_hero', i.is_hero,
                            'sort_order', i.sort_order
                        ) ORDER BY i.sort_order
                    ) AS images
                FROM {table_name} l
                LEFT JOIN images i ON i.listing_id = l.listing_id
                WHERE l.listing_id = $1
                GROUP BY l.listing_id
                ORDER BY l.created_at DESC;
                """
            listing = await conn.fetchrow(query, listing_id)
            if not listing:
                raise HTTPException(404, "Listing not found")
            # convert the images JSON string to list
            listing_dict = dict(listing)
            # Paused listings, listings removed by an admin, and listings of banned users are
            # only visible to their owner (an old link must not reveal them either)
            owner_uid = listing_dict["owner_firebase_uid"]
            if viewer_uid != owner_uid and (
                listing_dict.get("status") in ("paused", "removed") or await is_banned(conn, owner_uid)
            ):
                raise HTTPException(404, "Listing not found")
            listing = LISTING_MODELS[category].response.model_validate(listing_dict)

            show_exact_location = category == "homes" and await can_view_exact_location(
                conn, viewer_uid, listing_id, listing_dict["owner_firebase_uid"]
            )
            return listing.model_dump(
                by_alias=True,
                exclude=OWNER_DETAIL_FIELDS if show_exact_location else PRIVATE_LISTING_FIELDS,
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching listing detail: {type(e).__name__}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch listing detail")


@router.post("/{category}/{listing_id}/returned")
@limiter.limit("30/minute")
async def mark_listing_returned(
    request: Request,
    category: str,
    listing_id: str,
    user_uid: str = Depends(extract_firebase_user_uid),
):
    """A lent item came back: its owner makes it available again (lent -> published)."""
    if category not in LISTING_CATEGORIES:
        raise HTTPException(400, "Invalid category provided")
    _check_listing_id(listing_id)
    if category not in LIVE_CATEGORIES:
        raise HTTPException(404, "Listing not found")

    async with get_pool_from_request(request).acquire() as conn:
        listing = await conn.fetchrow(
            f"SELECT owner_firebase_uid, status FROM {category} WHERE listing_id = $1", listing_id
        )
        if not listing:
            raise HTTPException(404, "Listing not found")
        if listing["owner_firebase_uid"] != user_uid:
            raise HTTPException(403, "You don't own this listing")
        if listing["status"] != "lent":
            raise HTTPException(409, "Only a lent listing can be marked as returned")

        await conn.execute(
            f"UPDATE {category} SET status = 'published', updated_at = NOW() WHERE listing_id = $1",
            listing_id,
        )
    return {"message": "Listing is available again", "status": "published"}


@router.delete("/{category}/{listing_id}")
@limiter.limit("15/hour")
async def delete_listing(
    request: Request,
    listing_id: str,
    category: str,
    user_uid: str = Depends(extract_firebase_user_uid),
):
    """
    Delete a listing and all associated images.

    Removes the listing from the database and deletes all associated images
    from both the database and cloud storage. Only the owner can delete their listing.
    """
    category = category.lower()

    if category not in LISTING_CATEGORIES:
        raise HTTPException(400, "Invalid category provided")
    _check_listing_id(listing_id)

    async with get_pool_from_request(request).acquire() as conn:
        # Authorization - verify user owns the listing
        listing = await conn.fetchrow(
            f"SELECT owner_firebase_uid, status FROM {category} WHERE listing_id = $1", listing_id
        )

        if not listing:
            raise HTTPException(404, "Listing not found")

        if listing["owner_firebase_uid"] != user_uid:
            raise HTTPException(403, "You don't own this listing")

        cancelled_swaps = []
        try:
            async with conn.transaction():
                # Locked, so a request can't be accepted while the item is being deleted
                await conn.execute(f"SELECT 1 FROM {category} WHERE listing_id = $1 FOR UPDATE", listing_id)
                if await listings_already_in_active_chain(conn, [listing_id]):
                    raise HTTPException(
                        409, "This item is promised in an accepted swap. Cancel the swap first, then delete it."
                    )
                cancelled_swaps = await cancel_pending_requests_for_listing(conn, listing_id)
                await conn.execute(f"DELETE FROM {category} WHERE listing_id = $1", listing_id)
                await conn.execute("DELETE FROM favorites WHERE listing_id = $1", listing_id)
                deleted_images = await conn.fetch(
                    "DELETE FROM images WHERE listing_id = $1 RETURNING *", listing_id
                )
                logger.info(
                    f"Successfully deleted listing: {listing_id} from {category}, favorites, and images"
                )

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error deleting listing: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail="Failed to delete listing")
        await update_chat_status(conn, cancelled_swaps)

        # Delete from storage after DB transaction
        try:
            await delete_all_images_from_storage([url["public_url"] for url in deleted_images])
            logger.info(
                f"Successfully deleted images from storage for listing: {listing_id} in category: {category}"
            )
        except Exception as e:
            logger.error(f"Error deleting images from storage: {e}", exc_info=True)
    return {
        "message": "Listing deleted successfully with its corresponding images from image table and storage"
    }


@router.patch("/{category}/{listing_id}", dependencies=[Depends(require_verified_email)])
@limiter.limit("10/minute")
async def update_home_listing(
    request: Request,
    category: str,
    listing_id: str,
    listing: str = Form(...),
    images: List[UploadFile] = File(default=[]),
    user_uid: str = Depends(extract_firebase_user_uid),
):
    """
    Update an existing home listing.

    Supports updating listing details, adding new images, removing old images,
    and modifying image metadata. Only the owner can update their listing.
    """
    if category not in LISTING_CATEGORIES:
        raise HTTPException(400, "Invalid category provided")
    _check_listing_id(listing_id)
    if category not in LIVE_CATEGORIES:
        raise HTTPException(400, CATEGORY_NOT_OPEN)

    # Check if listing belongs to this user
    async with get_pool_from_request(request).acquire() as conn:
        # Plus the stored values the offer rule and the city check need: an update may send only
        # some of them (a new city, but not the country)
        rule_columns = "".join(f", {column}" for column in OFFER_RULE_COLUMNS.get(category, ()))
        current = await conn.fetchrow(
            f"SELECT owner_firebase_uid, status, country, city{rule_columns} FROM {category} WHERE listing_id = $1",
            listing_id,
        )

        if not current:
            raise HTTPException(404, "Listing not found")

        if current["owner_firebase_uid"] != user_uid:
            raise HTTPException(403, "You don't own this listing")

        existing_image_urls = {
            row["public_url"]
            for row in await conn.fetch(
                "SELECT public_url FROM images WHERE listing_id = $1", listing_id
            )
        }

    uploaded_urls = []

    # Parse form data
    listing_data = _parse_listing(LISTING_MODELS[category].update, listing)
    listing_data_dict = listing_data.model_dump(exclude_none=True)

    # An update can't change which listing it is
    listing_data_dict.pop("listing_id", None)

    if category in OFFER_RULE_COLUMNS:
        combined = {**dict(current), **listing_data_dict}
        offer_error = offer_rule_error(category, combined.get("offer_type"), combined.get("exchange_mode"))
        if offer_error:
            raise HTTPException(422, offer_error)

    # Checked only when the place changes, so an old listing can still be edited otherwise
    if "country" in listing_data_dict or "city" in listing_data_dict:
        code, city, place_problem = place_error(
            listing_data_dict.get("country", current["country"]),
            listing_data_dict.get("city", current["city"]),
        )
        if place_problem:
            raise HTTPException(422, place_problem)
        listing_data_dict["country"], listing_data_dict["city"] = code, city

    # Owners can pause and publish, but not bring back an item that already left in a swap.
    # A lent item comes back through POST /{category}/{listing_id}/returned instead.
    if "status" in listing_data_dict and current["status"] in OWNER_LOCKED_STATUSES:
        if current["status"] == "removed":
            raise HTTPException(409, "This listing was removed by SwapWithUs and can't be published again")
        hint = " Use 'mark as returned' when it's back." if current["status"] == "lent" else ""
        raise HTTPException(409, f"This listing was {current['status']} in a swap.{hint}")

    metadata_collection = _parse_listing(ImageMetadataCollection, listing)
    metadata_collection_dict = metadata_collection.model_dump(exclude_none=True)
    images_metadata = metadata_collection_dict["images_metadata"]
    deleted_urls = metadata_collection_dict.get("deleted_public_urls", [])

    # Validate image count. Files line up with imagesMetadata one to one (existing photos get a
    # placeholder file), so a new photo needs a file at its own position.
    has_new_images = any(m.get("public_url", "") == "" for m in images_metadata)
    if has_new_images and len(images) != len(images_metadata):
        raise HTTPException(400, "Image count doesn't match metadata count")

    new_images_with_metadata = [
        (image_metadata_dic, images[idx])
        for idx, image_metadata_dic in enumerate(images_metadata)
        if image_metadata_dic.get("public_url", "") == ""
    ]
    updated_metadata = [
        image_metadata_dic
        for image_metadata_dic in images_metadata
        if image_metadata_dic.get("public_url", "") != ""
    ]

    # A URL attached here would be deleted from storage along with this listing later
    if any(metadata["public_url"] not in existing_image_urls for metadata in updated_metadata):
        raise HTTPException(400, "Image does not belong to this listing")

    new_images_count = sum(1 for m in images_metadata if m.get("public_url", "") == "")
    if len(images) > 20:
        raise HTTPException(400, "Maximum 20 new images allowed")

    for _, image in new_images_with_metadata:
        _check_image(image)

    logger.info(
        f"Updating listing {listing_id}: {new_images_count} new images, {len(deleted_urls)} to delete"
    )

    # STEP 1: Upload NEW images FIRST (outside transaction) - IN PARALLEL

    # Identify which images need uploading
    upload_tasks = []
    upload_tasks.extend(
        [
            upload_photo_to_storage(item[1], listing_id=listing_id, category=category)
            for item in new_images_with_metadata
        ]
    )
    # new_image_indices = []
    # for idx, metadata in enumerate(images_metadata):
    #     if metadata.get("public_url", "") == "":
    #         new_image_indices.append(idx)
    #         upload_tasks.append(
    #             upload_photo_to_storage(
    #                 images[len(upload_tasks)], listing_id=listing_id, category="homes"
    #             )
    #         )

    # Upload all NEW images in parallel. return_exceptions=True so a partial
    # failure still hands back the URLs that DID upload for cleanup.
    if upload_tasks:
        upload_results = await asyncio.gather(*upload_tasks, return_exceptions=True)
        uploaded_urls = [r for r in upload_results if not isinstance(r, BaseException)]
        upload_failures = [r for r in upload_results if isinstance(r, BaseException)]

        if upload_failures:
            logger.error(
                f"Failed to upload {len(upload_failures)}/{len(upload_results)} new images: "
                f"{upload_failures[0]}"
            )
            # Clean up any successfully uploaded images
            await delete_all_images_from_storage(uploaded_urls)
            raise HTTPException(500, "Failed to upload new images")

        logger.info(f"Successfully uploaded {len(uploaded_urls)} new images in parallel")

    # Build image records for database
    image_records = []
    # appending the new images metadata to iamge_recoords to be inserted into table
    for metadata, public_url in zip(new_images_with_metadata, uploaded_urls):
        image_record = metadata[0].copy()

        # Set category first (needed for CDN URL construction)
        image_record["category"] = category

        # Use the uploaded URL
        image_record["public_url"] = public_url

        image_record["cdn_url"] = build_cdn_image_url(public_url)

        # Prepare record for DB
        image_record["owner_firebase_uid"] = user_uid
        image_record["listing_id"] = listing_id
        image_records.append(image_record)
    # add the updated metadatas to image_records to be upserted into table
    for metadata in updated_metadata:
        image_record = metadata.copy()
        image_record["owner_firebase_uid"] = user_uid
        image_record["listing_id"] = listing_id
        image_record["category"] = category
        image_records.append(image_record)

    # STEP 2: Update database (fast transaction, no blocking I/O)
    insert_query = """
        INSERT INTO images (
            owner_firebase_uid, listing_id, category, public_url, cdn_url,
            tag, caption, is_hero, sort_order
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
        ON CONFLICT (public_url, listing_id) DO UPDATE SET
            tag = EXCLUDED.tag,
            caption = EXCLUDED.caption,
            is_hero = EXCLUDED.is_hero,
            sort_order = EXCLUDED.sort_order,
            updated_at = NOW()
    """
    removed_urls: list[str] = []
    cancelled_swaps = []
    try:
        async with get_pool_from_request(request).acquire() as conn:
            async with conn.transaction():
                # Update listing data - build query without executing
                update_query, update_values = QueryBuilder.build_update_query(
                    listing_data_dict, category, "listing_id", listing_id
                )
                await conn.execute(update_query, *update_values)

                # Paused (or anything but published): nobody can get it now, so open requests end
                if listing_data_dict.get("status", "published") != "published":
                    cancelled_swaps = await cancel_pending_requests_for_listing(conn, listing_id)

                # Delete removed images from DB. Only URLs that really belonged to this
                # listing come back, and only those may be deleted from storage below.
                if deleted_urls:
                    removed_rows = await conn.fetch(
                        """
                      DELETE FROM images
                      WHERE listing_id = $1
                        AND public_url = ANY($2)
                      RETURNING public_url
                      """,
                        listing_id,
                        deleted_urls,
                    )
                    removed_urls = [row["public_url"] for row in removed_rows]

                # Insert/update image records
                if image_records:
                    image_data = [
                        (
                            record["owner_firebase_uid"],
                            record["listing_id"],
                            record["category"],
                            record["public_url"],
                            record.get(
                                "cdn_url", record.get("public_url", "")
                            ),  # Use cdn_url if available, fallback to public_url
                            record.get("tag"),
                            record.get("caption"),
                            record.get("is_hero", False),
                            record.get("sort_order", 0),
                        )
                        for record in image_records
                    ]
                    await conn.executemany(insert_query, image_data)
    except Exception as e:
        logger.error(f"Error updating listing in DB: {e}", exc_info=True)
        # Clean up uploaded images on failure
        if uploaded_urls:
            try:
                logger.info(f"Cleaning up {len(uploaded_urls)} uploaded images")
                await delete_all_images_from_storage(uploaded_urls)
            except Exception as cleanup_error:
                logger.error(f"Failed to cleanup uploaded images: {cleanup_error}")
        raise HTTPException(status_code=500, detail="Failed to update listing. Please try again.")

    if cancelled_swaps:
        async with get_pool_from_request(request).acquire() as conn:
            await update_chat_status(conn, cancelled_swaps)

    # Delete removed images from storage after successful DB transaction
    if removed_urls:
        try:
            logger.info(
                f"Attempting to delete {len(removed_urls)} images from storage: {removed_urls}"
            )
            deletion_success = await delete_all_images_from_storage(removed_urls)
            if deletion_success:
                logger.info(f"Successfully deleted {len(removed_urls)} images from storage")
            else:
                logger.warning(
                    f"Failed to delete some or all of {len(removed_urls)} images from storage"
                )
        except Exception as e:
            logger.error(f"Error deleting images from storage: {e}", exc_info=True)
            # Don't fail the request since DB is already updated, just log the error

    logger.info(f"Successfully updated listing {listing_id}")

    return {
        "success": True,
        "listing_id": listing_id,
        "message": "Listing updated successfully",
        "images_updated": len(image_records),
        "images_deleted": len(removed_urls),
    }


# TODO: Use These helper functions for the above endpoints if needed


# # Helper functions
# def parse_listing_data(category: str, listing: str):
#     """Parse listing data based on category."""
#     parsers = {
#         "homes": HomeListingCreate,
#         "books": BookListingCreate,
#         "clothes": ClothingListingCreate,
#         "caravans": CaravanListingCreate
#     }
#     return parsers[category].model_validate_json(listing)


# def validate_images(images: List[UploadFile], metadata: list):
#     """Validate image files."""
#     if len(images) > 20:
#         raise HTTPException(400, "Maximum 20 images allowed")

#     for img in images:
#         if img.content_type not in ["image/jpeg", "image/png"]:
#             raise HTTPException(400, "Only JPEG/PNG allowed")

#         img.file.seek(0, 2)
#         if img.file.tell() > 5 * 1024 * 1024:
#             raise HTTPException(400, "Image must be < 5MB")
#         img.file.seek(0)


# async def cleanup_uploaded_images(urls: list):
#     """Clean up uploaded images on failure."""
#     if not urls:
#         return

#     try:
#         await delete_all_images_from_storage(urls)
#         logger.info(f"Cleaned up {len(urls)} images")
#     except Exception as e:
#         logger.error(f"Cleanup failed: {e}")


# You need to create either:
# - GET /api/listings/{listing_id} - generic endpoint for any category
# - GET /api/browse - returns all public listings (for homepage/search)
# - GET /api/browse/{listing_id} - returns one public listing


#  1. Browse listings (exists):
#   - GET /api/browse?page=1&page_size=20
#   - Returns paginated list of ALL homes for homepage/search
#   - Status: ✅ Exists (but has image URL bug)
# 2. Get single listing detail (MISSING):
#   - GET /api/listings/{listing_id}
#   - Returns ONE specific listing by ID (for listing detail page)
#   - Status: ❌ MISSING - needs to be created

# Authenticated APIs (require login):

# 3. Get my listings (exists):
#   - GET /api/listings/me
#   - Returns all user's listings across all categories
#   - Status: ✅ Exists
# 4. Create listing (exists per category):
#   - POST /api/homes, POST /api/books, etc.
#   - Status: ✅ Exists
# 5. Update listing (partially exists):
#   - PUT /api/listings/{listing_id} with category in body
#   - Status: ⚠ Backend exists but incomplete, frontend only works for homes
# 6. Delete listing (exists):
#   - DELETE /api/listings/{listing_id} with category in body
#   - Status: ✅ Exists
