"""cdn_url must work live (Cloudflare CDN) and locally (storage emulator), from one rule."""
import pytest

from app.utils.cdn_auth import build_cdn_image_url, cdn_url_sql

LIVE_PUBLIC_URL = "https://storage.googleapis.com/swapwithus-listing-images/homes/abc.jpg"
LOCAL_PUBLIC_URL = "http://localhost:4443/swapwithus-listing-images/homes/abc.jpg"


@pytest.fixture
def live(monkeypatch):
    monkeypatch.delenv("STORAGE_EMULATOR_HOST", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_STORAGE_BUCKET", raising=False)


@pytest.fixture
def local(monkeypatch):
    monkeypatch.setenv("STORAGE_EMULATOR_HOST", "http://localhost:4443")
    monkeypatch.delenv("GOOGLE_CLOUD_STORAGE_BUCKET", raising=False)


def test_live_photos_load_through_the_cdn(live):
    assert build_cdn_image_url(LIVE_PUBLIC_URL) == "https://cdn.swapwithus.com/homes/abc.jpg"


def test_local_photos_load_from_the_storage_emulator(local):
    assert build_cdn_image_url(LOCAL_PUBLIC_URL) == LOCAL_PUBLIC_URL


def test_photo_outside_our_bucket_keeps_its_address(local):
    placeholder = "https://picsum.photos/seed/1/640/480"
    assert build_cdn_image_url(placeholder) == placeholder


def test_empty_public_url_gives_empty_cdn_url(live):
    assert build_cdn_image_url(None) == ""
    assert build_cdn_image_url("") == ""


@pytest.mark.parametrize(
    "env, public_url, expected",
    [
        ("live", LIVE_PUBLIC_URL, "https://cdn.swapwithus.com/homes/abc.jpg"),
        ("local", LOCAL_PUBLIC_URL, LOCAL_PUBLIC_URL),
        ("local", "https://picsum.photos/seed/1/640/480", "https://picsum.photos/seed/1/640/480"),
    ],
)
async def test_sql_rule_matches_python_rule(create_db_pool, monkeypatch, env, public_url, expected):
    if env == "local":
        monkeypatch.setenv("STORAGE_EMULATOR_HOST", "http://localhost:4443")
    else:
        monkeypatch.delenv("STORAGE_EMULATOR_HOST", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_STORAGE_BUCKET", raising=False)

    result = await create_db_pool.fetchval(f"SELECT {cdn_url_sql('$1::text')}", public_url)
    assert result == expected == build_cdn_image_url(public_url)
