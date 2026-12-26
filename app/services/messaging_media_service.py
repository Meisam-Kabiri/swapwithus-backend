"""
Messaging Media Upload Service
Handles secure upload of images, videos, and audio for messaging
"""

import io
import logging
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Literal

from fastapi import UploadFile, HTTPException
from firebase_admin import storage

logger = logging.getLogger(__name__)

# File type configurations
ALLOWED_IMAGE_TYPES = ["image/jpeg", "image/jpg", "image/png", "image/gif", "image/webp"]
ALLOWED_VIDEO_TYPES = ["video/mp4", "video/quicktime", "video/x-m4v", "video/webm"]
ALLOWED_AUDIO_TYPES = ["audio/mpeg", "audio/mp3", "audio/wav", "audio/ogg", "audio/webm"]

# Size limits (in bytes)
MAX_IMAGE_SIZE = 10 * 1024 * 1024  # 10MB
MAX_VIDEO_SIZE = 50 * 1024 * 1024  # 50MB
MAX_AUDIO_SIZE = 10 * 1024 * 1024  # 10MB

_MESSAGING_EXECUTOR = ThreadPoolExecutor(max_workers=5)

_MP4_BOXES = (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip")  # bytes 4-8 of MP4/QuickTime files
_WEBM = b"\x1a\x45\xdf\xa3"


def _matches_type(content_type: str, head: bytes) -> bool:
    """
    The content type comes from the sender and can say anything, so the file's first bytes must
    match it (a text or HTML file labelled image/png is refused).
    """
    checks = {
        "image/jpeg": lambda h: h.startswith(b"\xff\xd8\xff"),
        "image/jpg": lambda h: h.startswith(b"\xff\xd8\xff"),
        "image/png": lambda h: h.startswith(b"\x89PNG\r\n\x1a\n"),
        "image/gif": lambda h: h.startswith((b"GIF87a", b"GIF89a")),
        "image/webp": lambda h: h[:4] == b"RIFF" and h[8:12] == b"WEBP",
        "video/mp4": lambda h: h[4:8] in _MP4_BOXES,
        "video/quicktime": lambda h: h[4:8] in _MP4_BOXES,
        "video/x-m4v": lambda h: h[4:8] in _MP4_BOXES,
        "video/webm": lambda h: h.startswith(_WEBM),
        "audio/webm": lambda h: h.startswith(_WEBM),
        "audio/mpeg": lambda h: h.startswith(b"ID3") or (len(h) > 1 and h[0] == 0xFF and h[1] & 0xE0 == 0xE0),
        "audio/mp3": lambda h: h.startswith(b"ID3") or (len(h) > 1 and h[0] == 0xFF and h[1] & 0xE0 == 0xE0),
        "audio/wav": lambda h: h[:4] == b"RIFF" and h[8:12] == b"WAVE",
        "audio/ogg": lambda h: h.startswith(b"OggS"),
    }
    check = checks.get(content_type)
    return bool(check and check(head))

# Chat media links are short-lived: the backend makes a fresh one each time a chat is opened,
# so a leaked link stops working after this time.
MEDIA_LINK_LIFETIME = timedelta(hours=1)


def _media_bucket_name() -> str:
    return os.getenv("FIREBASE_STORAGE_BUCKET", "swapwithus-project.firebasestorage.app")


def media_path_from_stored(path: str, conversation_id: str) -> str | None:
    """
    Return the path if it is a file of this conversation, otherwise None.
    Messages store the file path ("conversations/<id>/<file>"). It must be inside this
    conversation's folder, so nobody can request another chat's files.
    """
    if not path or ".." in path or not path.startswith(f"conversations/{conversation_id}/"):
        return None
    return path


def _blocking_sign_media(paths: list[str]) -> dict[str, str]:
    bucket = storage.bucket(_media_bucket_name())
    return {
        path: bucket.blob(path).generate_signed_url(
            version="v4", expiration=MEDIA_LINK_LIFETIME, method="GET"
        )
        for path in paths
    }


def delete_conversation_media(conversation_id: str) -> int:
    """Delete every file of a conversation from storage. Blocking. Returns how many were deleted."""
    bucket = storage.bucket(_media_bucket_name())
    blobs = list(bucket.list_blobs(prefix=f"conversations/{conversation_id}/"))
    for blob in blobs:
        blob.delete()
    return len(blobs)


async def sign_message_media(paths: list[str]) -> dict[str, str]:
    """Make a fresh short-lived link for each chat file path (signed locally, no network call)."""
    import asyncio

    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(_MESSAGING_EXECUTOR, _blocking_sign_media, paths)


def validate_media_file(file: UploadFile) -> Literal["image", "video", "audio"]:
    """Validate media file type and size"""
    if not file.content_type:
        raise HTTPException(status_code=400, detail="File type not specified")

    media_type = None
    max_size = 0

    if file.content_type in ALLOWED_IMAGE_TYPES:
        media_type = "image"
        max_size = MAX_IMAGE_SIZE
    elif file.content_type in ALLOWED_VIDEO_TYPES:
        media_type = "video"
        max_size = MAX_VIDEO_SIZE
    elif file.content_type in ALLOWED_AUDIO_TYPES:
        media_type = "audio"
        max_size = MAX_AUDIO_SIZE
    else:
        raise HTTPException(
            status_code=400,
            detail="File type not allowed. Allowed types: images, videos, audio"
        )

    if file.size and file.size > max_size:
        raise HTTPException(
            status_code=400,
            detail=f"{media_type.capitalize()} too large (max {max_size // 1024 // 1024}MB)"
        )

    return media_type


def _blocking_upload_media(
    file_content: bytes,
    conversation_id: str,
    media_type: Literal["image", "video", "audio"],
    original_filename: str,
    content_type: str
) -> str:
    """
    Blocking upload operation (runs in thread pool)
    """
    try:
        bucket = storage.bucket(_media_bucket_name())

        timestamp = datetime.now().strftime("%Y%m%d")
        unique_id = str(uuid.uuid4())[:12]
        file_extension = original_filename.split(".")[-1].lower() if original_filename else "dat"

        allowed_extensions = {
            "image": ["jpg", "jpeg", "png", "gif", "webp"],
            "video": ["mp4", "mov", "m4v", "webm"],
            "audio": ["mp3", "wav", "ogg", "webm", "m4a"]
        }

        if file_extension not in allowed_extensions.get(media_type, []):
            file_extension = {
                "image": "jpg",
                "video": "mp4",
                "audio": "mp3"
            }.get(media_type, "dat")

        blob_name = f"conversations/{conversation_id}/{timestamp}_{unique_id}.{file_extension}"

        # Direct upload to Firebase Storage (no PIL in-memory processing)
        blob = bucket.blob(blob_name)
        blob.upload_from_string(file_content, content_type=content_type, timeout=60)

        # Return the path, not a link: a link would expire, the path never does.
        # Readers get a fresh link from sign_message_media when they open the chat.
        logger.info(f"Successfully uploaded {media_type}")
        return blob_name

    except Exception as e:
        logger.error(f"Upload error: {e}", exc_info=True)
        raise Exception(f"Failed to upload {media_type}")


async def upload_message_media(
    file: UploadFile,
    conversation_id: str
) -> tuple[str, Literal["image", "video", "audio"]]:
    """
    Upload media file for messaging (async wrapper).
    Returns (storage path, media type).
    """
    media_type = validate_media_file(file)

    await file.seek(0)
    file_content = await file.read()
    if not _matches_type(file.content_type or "", file_content[:16]):
        raise HTTPException(status_code=400, detail="The file doesn't match its type")

    import asyncio
    loop = asyncio.get_event_loop()

    try:
        media_path = await loop.run_in_executor(
            _MESSAGING_EXECUTOR,
            _blocking_upload_media,
            file_content,
            conversation_id,
            media_type,
            file.filename or "unknown",
            file.content_type or "application/octet-stream"
        )

        return media_path, media_type

    except Exception as e:
        logger.error(f"Media upload failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))
