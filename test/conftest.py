import os
import subprocess
import sys
from unittest.mock import patch

from google.cloud import storage

# Override env vars to use Docker test database BEFORE any imports
os.environ["SWAPWITHUS_DB_USER"] = "msm"
os.environ["SWAPWITHUS_DB_PASSWORD"] = "Mk123456"
os.environ["SWAPWITHUS_DATABASE_NAME"] = "swapwithusDB"
os.environ["SWAPWITHUS_DB_HOST"] = "localhost"
os.environ["SWAPWITHUS_DB_PORT"] = "5432"

# Set Firestore emulator host BEFORE any Firebase imports
os.environ["FIRESTORE_EMULATOR_HOST"] = "127.0.0.1:8081"

import pytest
import pytest_asyncio

from app.database.connection import ASYNCPG_URL, create_asyncpg_pool

# SAFETY CHECK: Prevent tests from connecting to production GCP database
PRODUCTION_IP = "35.228.209.98"
if PRODUCTION_IP in ASYNCPG_URL:
    print("❌ FATAL: Tests are trying to connect to PRODUCTION database!")
    print(f"❌ Connection string: {ASYNCPG_URL}")
    sys.exit(1)

if "localhost" not in ASYNCPG_URL and "127.0.0.1" not in ASYNCPG_URL:
    print(f"❌ FATAL: Tests must connect to localhost, not: {ASYNCPG_URL}")
    sys.exit(1)

print(f"✅ Tests connecting to: {ASYNCPG_URL}")


# GitHub Actions sets CI and provides Postgres and Redis itself (.github/workflows/tests.yml).
USE_LOCAL_STACK = not os.getenv("CI")


@pytest.fixture(autouse=True)
def all_categories_open(request):
    """Homes and caravans aren't open on the site yet (LIVE_CATEGORIES in app/constants.py), but
    their code stays and is tested: tests run with every category open, except tests marked
    `site_categories`, which check what the site really allows. The list is changed in place, so
    every file that imported it sees the change."""
    from app.constants import LISTING_CATEGORIES, LIVE_CATEGORIES
    saved = list(LIVE_CATEGORIES)
    if "site_categories" not in request.keywords:
        LIVE_CATEGORIES[:] = LISTING_CATEGORIES
    yield
    LIVE_CATEGORIES[:] = saved


@pytest.fixture(autouse=True)
def email_check_off(request):
    """Most tests log in by overriding extract_firebase_user_uid, with no real token, so the
    verified-email check (require_verified_email) is switched off for them. Tests marked
    `email_check` keep the real check (test/test_verified_email_required.py)."""
    from app.main import app
    from app.middleware.auth import require_verified_email
    if "email_check" not in request.keywords:
        app.dependency_overrides[require_verified_email] = lambda: None
    yield
    app.dependency_overrides.pop(require_verified_email, None)


@pytest.fixture(scope="session", autouse=True)
def docker_compose():
    if USE_LOCAL_STACK:
        subprocess.run(["docker", "compose", "-f", "compose.local.yaml", "up", "-d"], check=True)

        import time
        time.sleep(2)  # Wait for the database to be ready

        # Drop and recreate the database to start fresh.
        # Address the DB by its compose SERVICE name ("db") instead of a hardcoded
        # container name - the generated name depends on the project folder name.
        print("🗑️  Resetting test database...")
        subprocess.run([
            "docker", "compose", "-f", "compose.local.yaml", "exec", "-T", "db",
            "psql", "-U", "msm", "-d", "postgres", "-c",
            'DROP DATABASE IF EXISTS "swapwithusDB";'
        ], check=True, capture_output=True)

        subprocess.run([
            "docker", "compose", "-f", "compose.local.yaml", "exec", "-T", "db",
            "psql", "-U", "msm", "-d", "postgres", "-c",
            'CREATE DATABASE "swapwithusDB";'
        ], check=True, capture_output=True)

        print("✅ Database reset complete")

    # Run Alembic migrations to create/update schema
    print("📦 Running Alembic migrations for test database...")
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    result = subprocess.run(
        ["./scripts/alembic-local.sh", "upgrade", "head"],
        capture_output=True,
        text=True,
        cwd=repo_root
    )

    # Always show output
    if result.stdout:
        print(result.stdout)
    if result.stderr:
        print(result.stderr)

    if result.returncode != 0:
        print(f"❌ Migration failed with code {result.returncode}")
        sys.exit(1)

    print("✅ Test database schema up to date")

    yield  # tests run after this point

    # Teardown: stop docker-compose
    if USE_LOCAL_STACK:
        subprocess.run(["docker", "compose", "-f", "compose.local.yaml", "down"], check=True)


@pytest.fixture(scope="session", autouse=True)
def firebase_emulator():
    """Start Firebase Firestore emulator for tests (like docker_compose for PostgreSQL)"""
    import time

    if not USE_LOCAL_STACK:
        yield
        return

    print("🔥 Starting Firebase Firestore emulator...")

    # Start emulator in background
    process = subprocess.Popen(
        ["firebase", "emulators:start", "--only", "firestore", "--project", "test-project"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    # Wait for emulator to be ready
    time.sleep(3)

    if process.poll() is not None:
        # Process died, print error
        stdout, stderr = process.communicate()
        print(f"❌ Firebase emulator failed to start:\n{stderr.decode()}")
        sys.exit(1)

    print(f"✅ Firebase emulator running at {os.environ['FIRESTORE_EMULATOR_HOST']}")

    yield  # tests run after this point

    # Teardown: stop emulator
    print("🔥 Stopping Firebase emulator...")
    process.terminate()
    process.wait(timeout=5)


@pytest_asyncio.fixture(scope="function")
async def create_db_pool():
    from app.main import app

    # Create pool
    pool = await create_asyncpg_pool()

    app.state.db_pool = pool  # For API endpoints

    yield pool

    await pool.close()


@pytest.fixture(scope="session", autouse=False)
def fake_upload_images_to_gcp():
    """Fixture to mock GCP image upload during tests"""
    import uuid
    from unittest.mock import AsyncMock

    with patch("app.services.gcp_image_service.upload_photo_to_storage", new_callable=AsyncMock) as mock_upload:
        # Return unique URL each time
        mock_upload.side_effect = (
            lambda *args, **kwargs: f"https://fake-gcp-url.com/fake_image_{uuid.uuid4().hex[:8]}.jpg"
        )
        yield mock_upload


@pytest.fixture(scope="function")
def mock_extract_firebase_uid():
    with patch("app.api.users.extract_firebase_user_uid") as mock_verify:
        mock_verify.return_value = "test_firebase_uid_123"
        yield mock_verify


def number_of_test_images_in_gcp() -> int:
    # Initialize client
    client = storage.Client()
    bucket_name = "swapwithus-listing-images"
    bucket = client.bucket(bucket_name)

    # List all blobs in test_images folder, excluding directory markers
    all_blobs = list(bucket.list_blobs(prefix="test_images/"))
    # Filter out directory markers (blobs ending with '/' that are empty)
    blobs = [blob for blob in all_blobs if not (blob.name.endswith("/") and blob.size == 0)]

    print(f"Total files in test_images/: {len(blobs)}")
    print("\nFiles:")
    for blob in blobs:
        print(f"  - {blob.name} ({blob.size} bytes)")

    return len(blobs), [blob.name for blob in blobs]
