"""
A refused login token is logged by its error type only (decided 2026-12-27).
Normal refusals (expired, revoked, invalid) are info; anything else, e.g. Firebase's signing
keys can't be downloaded so nobody can log in, is a warning. The token itself never appears.
"""
import logging
from unittest.mock import patch

import pytest
from firebase_admin import auth as firebase_auth
from httpx import ASGITransport, AsyncClient

from app.main import app

TOKEN = "secret-token-value-123"


@pytest.fixture(autouse=True)
def rate_limiter_off():
    app.state.limiter.enabled = False
    yield
    app.state.limiter.enabled = True


async def call_with(error, caplog):
    caplog.set_level(logging.INFO, logger="app.middleware.auth")
    with patch.object(firebase_auth, "verify_id_token", side_effect=error):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            response = await c.get("/api/users/me", headers={"Authorization": f"Bearer {TOKEN}"})
    return response, [r for r in caplog.records if r.name == "app.middleware.auth"]


async def test_an_expired_token_is_logged_as_info(caplog):
    response, records = await call_with(firebase_auth.ExpiredIdTokenError("expired", cause=None), caplog)

    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid or expired token"
    assert [(r.levelname, r.getMessage()) for r in records] == [
        ("INFO", "Login token refused: ExpiredIdTokenError")
    ]


async def test_firebase_keys_not_downloadable_is_a_warning(caplog):
    response, records = await call_with(firebase_auth.CertificateFetchError("no keys", cause=None), caplog)

    assert response.status_code == 401
    assert [(r.levelname, r.getMessage()) for r in records] == [
        ("WARNING", "Login token check failed: CertificateFetchError")
    ]


async def test_the_token_never_appears_in_the_log(caplog):
    _, records = await call_with(ValueError(f"bad {TOKEN}"), caplog)

    assert records
    assert all(TOKEN not in r.getMessage() for r in records)
