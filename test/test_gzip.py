"""Responses over 1 KB are gzipped for browsers that accept it; small ones and others are not."""

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app


@pytest.fixture(autouse=True)
def rate_limiter_off():
    app.state.limiter.enabled = False
    yield


async def get(path, headers):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        return await c.get(path, headers=headers)


async def test_a_big_response_is_gzipped():
    response = await get("/openapi.json", {"Accept-Encoding": "gzip"})

    assert response.status_code == 200
    assert response.headers["content-encoding"] == "gzip"
    assert "Accept-Encoding" in response.headers["vary"]
    # httpx unzips it for us: the body is still the same JSON
    assert response.json()["paths"]
    assert int(response.headers["content-length"]) < len(response.content)


async def test_no_gzip_for_a_client_that_did_not_ask():
    response = await get("/openapi.json", {"Accept-Encoding": "identity"})

    assert response.status_code == 200
    assert "content-encoding" not in response.headers
    assert response.json()["paths"]


async def test_a_small_response_is_not_gzipped():
    response = await get("/api/places/cities?country=DE&q=munchen&limit=2", {"Accept-Encoding": "gzip"})

    assert response.status_code == 200
    assert "content-encoding" not in response.headers
    assert response.json() == {"cities": ["Munich", "Münchenbernsdorf"]}


async def test_cors_still_works_on_a_gzipped_response():
    response = await get(
        "/openapi.json", {"Accept-Encoding": "gzip", "Origin": "https://swapwithus.com"}
    )

    assert response.headers["content-encoding"] == "gzip"
    assert response.headers["access-control-allow-origin"] == "https://swapwithus.com"

