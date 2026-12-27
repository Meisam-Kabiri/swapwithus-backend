"""
Which address the rate limiter counts for a logged-out visitor.

On Cloud Run every connection comes from Google's front door, so the connection's address is the
same for all visitors: proven on production 2026-12-27, one visitor's 30 searches a minute blocked
browse for every logged-out visitor. The real address is the LAST entry of X-Forwarded-For (Google
appends it); earlier entries come from the visitor and can be faked.
"""

import pytest
from starlette.requests import Request

from app.middleware.rate_limit import client_ip, get_user_or_ip

FRONT_DOOR = "169.254.1.1"  # what the connection looks like on Cloud Run


def request(forwarded_for=None, connection=FRONT_DOOR):
    headers = [(b"x-forwarded-for", forwarded_for.encode())] if forwarded_for is not None else []
    return Request({"type": "http", "headers": headers, "client": (connection, 12345)})


@pytest.fixture
def on_cloud_run(monkeypatch):
    monkeypatch.setenv("K_SERVICE", "swapwithus-backend")


@pytest.fixture
def not_on_cloud_run(monkeypatch):
    monkeypatch.delenv("K_SERVICE", raising=False)


def test_on_cloud_run_two_visitors_are_counted_apart(on_cloud_run):
    phone, laptop = request("2a09:bac2::1"), request("85.94.230.59")

    assert client_ip(phone) == "2a09:bac2::1"
    assert client_ip(laptop) == "85.94.230.59"
    assert get_user_or_ip(phone) != get_user_or_ip(laptop)


def test_on_cloud_run_a_faked_address_is_ignored(on_cloud_run):
    # The visitor sends their own X-Forwarded-For; Google appends the real address after it
    faker = request("1.1.1.1, 2.2.2.2, 85.94.230.59")

    assert client_ip(faker) == "85.94.230.59"


def test_on_cloud_run_without_the_header_falls_back_to_the_connection(on_cloud_run):
    assert client_ip(request(None)) == FRONT_DOOR
    assert client_ip(request("  ,  ")) == FRONT_DOOR


def test_off_cloud_run_the_header_is_not_trusted(not_on_cloud_run):
    # Local runs, tests, a plain server: exactly the old behaviour, the header can't change anything
    assert client_ip(request("1.1.1.1", connection="127.0.0.1")) == "127.0.0.1"


def test_logged_in_users_are_still_counted_by_account(on_cloud_run, monkeypatch):
    monkeypatch.setattr("app.middleware.rate_limit.firebase_auth.verify_id_token", lambda token: {"uid": "anna"})
    signed_in = Request({"type": "http", "client": (FRONT_DOOR, 1), "headers": [
        (b"authorization", b"Bearer x"), (b"x-forwarded-for", b"85.94.230.59")]})

    assert get_user_or_ip(signed_in) == "user:anna"
