"""
Profile photos in their own private bucket (decided 2026-12-27).

A face is personal data: only the person and the other side of an accepted swap may see it
(listing_privacy.can_view_full_identity). So, unlike listing photos (public, through the CDN):
- the bucket is private and never served by the CDN;
- the browser gets a link that works for 1 hour, made only for someone allowed to see it;
- file names are random, with no user id in them.

users.profile_image holds either the file name of an uploaded photo ("<random>.jpg") or the
web address of a Google/Facebook photo ("https://..."), copied at sign-up.
"""
import asyncio
import logging
import os
import uuid
from datetime import timedelta

from fastapi import UploadFile
from firebase_admin import storage

PROFILE_PHOTO_LINK_LIFETIME = timedelta(hours=1)
_EXTENSIONS = {"image/jpeg": "jpg", "image/png": "png"}


def _bucket():
    return storage.bucket(os.getenv("PROFILE_PHOTOS_BUCKET", "swapwithus-profile-photos"))


def is_uploaded(stored: str | None) -> bool:
    """True for a photo in our bucket (we may delete it); False for Google/Facebook or none."""
    return bool(stored) and not stored.startswith(("http://", "https://"))


def _sign(name: str) -> str:
    return _bucket().blob(name).generate_signed_url(
        version="v4", expiration=PROFILE_PHOTO_LINK_LIFETIME, method="GET"
    )


async def photo_link(stored: str | None) -> str | None:
    """What the browser loads: a fresh 1-hour link for ours, the address as is for Google's."""
    if not stored:
        return None
    if not is_uploaded(stored):
        return stored
    return await asyncio.to_thread(_sign, stored)


def is_link_to(sent: str | None, stored: str | None) -> bool:
    """True if `sent` is a link to the stored photo (the frontend sends back what it was shown)."""
    if not sent or not is_uploaded(stored):
        return False
    return sent.split("?", 1)[0].endswith(f"/{_bucket().name}/{stored}")


async def upload_profile_photo(photo: UploadFile) -> str:
    """Store a checked JPEG/PNG under a random name; returns that name."""
    name = f"{uuid.uuid4().hex}.{_EXTENSIONS.get(photo.content_type or '', 'jpg')}"
    await photo.seek(0)
    content = await photo.read()
    await asyncio.to_thread(
        _bucket().blob(name).upload_from_string, content, content_type=photo.content_type, timeout=30
    )
    return name


async def delete_profile_photo(stored: str | None) -> None:
    """Delete an uploaded photo. Never raises (a leftover file is not worth failing a request)."""
    if not is_uploaded(stored):
        return
    try:
        await asyncio.to_thread(_bucket().blob(stored).delete)
    except Exception:
        logging.getLogger(__name__).warning("Couldn't delete profile photo %s", stored, exc_info=True)
