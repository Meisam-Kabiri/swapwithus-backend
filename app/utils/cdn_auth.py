"""
CDN URL Utilities for SwapWithUs.
Cloudflare Worker + HMAC handles origin authentication and edge caching.

cdn_url is the one address the frontend uses to show a listing photo, live and locally:
  live:  https://cdn.swapwithus.com/homes/x.jpg
  local: http://localhost:4443/swapwithus-listing-images/homes/x.jpg  (the storage emulator,
         because there is no CDN locally and the photo only exists in the emulator)

Both are "<base>/<path after the bucket name>", so every place that builds a cdn_url
uses the helpers below instead of writing the address itself. A photo that isn't in our
bucket (for example the placeholder photos the local seed script uses) keeps its own address.
"""

import os

LIVE_CDN_BASE_URL = "https://cdn.swapwithus.com"


def _image_bucket() -> str:
    return os.getenv("GOOGLE_CLOUD_STORAGE_BUCKET", "swapwithus-listing-images")


def cdn_base_url() -> str:
    """Where photos are served from. STORAGE_EMULATOR_HOST is set only in local dev."""
    emulator = os.getenv("STORAGE_EMULATOR_HOST")
    if emulator:
        return f"{emulator.rstrip('/')}/{_image_bucket()}"
    return LIVE_CDN_BASE_URL


def build_cdn_image_url(public_url: str | None, category: str | None = None) -> str:
    """cdn_url for a photo, from its storage public URL (live or emulator format)."""
    if not public_url:
        return ""
    marker = f"/{_image_bucket()}/"
    if marker in public_url:
        return f"{cdn_base_url()}/{public_url.split(marker, 1)[1]}"
    if public_url.startswith(("http://", "https://")):
        return public_url  # not in our bucket
    return f"{cdn_base_url()}/{category}/{public_url}" if category else f"{cdn_base_url()}/{public_url}"


def cdn_url_sql(public_url_column: str = "i.public_url") -> str:
    """
    The same rule as build_cdn_image_url, as a SQL expression for queries that build
    image JSON in the database. The values come from server config, never from a request.
    """
    base = cdn_base_url().replace("'", "''")
    marker = f"/{_image_bucket()}/".replace("'", "''")
    return (
        f"CASE WHEN strpos({public_url_column}, '{marker}') > 0 "
        f"THEN '{base}/' || split_part({public_url_column}, '{marker}', 2) "
        f"ELSE {public_url_column} END"
    )
