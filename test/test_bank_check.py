"""The 1 euro bank account name check: when the badge is given, and when it must not be.
Mollie is faked; the rest is real."""

from test.factories import add_user
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.middleware.auth import (FirebaseUser, extract_firebase_user_uid, get_firebase_user,
                                 get_optional_firebase_uid)
from app.services import bank_check
from app.services.bank_check import names_match


@pytest.fixture(autouse=True)
def mollie(monkeypatch):
    app.state.limiter.enabled = False
    monkeypatch.setenv("MOLLIE_API_KEY", "test_fake")
    monkeypatch.setenv("BANK_CHECK_OPEN", "true")
    with patch.object(bank_check, "_mollie", new_callable=AsyncMock) as mock:
        yield mock
    app.dependency_overrides.clear()


async def call(method, path, uid=None, **kwargs):
    overrides = {
        extract_firebase_user_uid: lambda: uid,
        get_optional_firebase_uid: lambda: uid,
        get_firebase_user: lambda: FirebaseUser(uid, "a@b.c", True),
    } if uid else {}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://api.test") as client:
        with patch.dict(app.dependency_overrides, overrides):
            return await client.request(method, f"/api{path}", **kwargs)


async def start(mollie, uid) -> str:
    payment_id = f"tr_{uuid4().hex[:10]}"
    mollie.return_value = {"id": payment_id, "_links": {"checkout": {"href": "https://mollie.test/pay"}}}
    response = await call("POST", "/bank-check", uid)
    assert response.status_code == 200, response.text
    assert response.json() == {"checkoutUrl": "https://mollie.test/pay"}
    return payment_id


async def pay(mollie, payment_id, name="Anna Virtanen", iban=None, status="paid"):
    mollie.return_value = {"status": status, "details": {"consumerName": name, "consumerAccount": iban}}
    response = await call("POST", "/bank-check/webhook", data={"id": payment_id})
    assert response.status_code == 200, response.text


def new_iban():
    return f"FI{uuid4().int % 10**16:016d}"


async def status_of(uid):
    return (await call("GET", "/bank-check", uid)).json()["status"]


async def has_badge(uid):
    return (await call("GET", f"/users/{uid}")).json()["bankChecked"]


@pytest.mark.parametrize("profile, payer, expected", [
    ("Anna Virtanen", "VIRTANEN ANNA", True),
    ("Anna Virtanen", "Virtanen, Anna Maria", True),
    ("José Núñez", "JOSE NUNEZ", True),
    ("Anna Virtanen", "Matti Virtanen", False),
    ("Anna Korhonen", "Anna Virtanen & Matti Korhonen", False),  # joint account: an admin looks
    ("Anna", "Anna Virtanen", False),
    ("Anna Virtanen", "", False),
    (None, None, False),
])
def test_names_match(profile, payer, expected):
    assert names_match(profile, payer) is expected


async def test_matching_name_gives_the_badge(create_db_pool, mollie):
    uid = await add_user(create_db_pool, name="Anna Virtanen")
    payment_id = await start(mollie, uid)
    payment = mollie.call_args.kwargs["json"]
    assert payment["amount"] == {"currency": "EUR", "value": "1.00"}
    assert payment["webhookUrl"] == "https://api.test/api/bank-check/webhook"
    assert await has_badge(uid) is False

    await pay(mollie, payment_id, iban=new_iban())

    assert await status_of(uid) == "passed"
    assert await has_badge(uid) is True
    assert (await call("POST", "/bank-check", uid)).status_code == 409


async def test_coming_back_from_the_bank_updates_without_the_webhook(create_db_pool, mollie):
    uid = await add_user(create_db_pool, name="Anna Virtanen")
    await start(mollie, uid)
    mollie.return_value = {"status": "paid", "details": {
        "consumerName": "Anna Virtanen", "consumerAccount": new_iban()}}
    assert await status_of(uid) == "passed"


@pytest.mark.parametrize("name, has_iban", [
    (None, True), ("", True), ("Someone Else", True), ("Anna Virtanen", False),
])
async def test_no_badge_when_name_or_account_is_missing_or_wrong(create_db_pool, mollie, name, has_iban):
    uid = await add_user(create_db_pool, name="Anna Virtanen")
    payment_id = await start(mollie, uid)
    await pay(mollie, payment_id, name=name, iban=new_iban() if has_iban else None)
    assert await status_of(uid) == "review"
    assert await has_badge(uid) is False


async def test_same_account_for_a_second_member_goes_to_review(create_db_pool, mollie):
    iban = new_iban()
    first = await add_user(create_db_pool, name="Anna Virtanen")
    second = await add_user(create_db_pool, name="Anna Virtanen")
    await pay(mollie, await start(mollie, first), iban=iban)
    spaced = f"{iban[:4]} {iban[4:]}".lower()
    await pay(mollie, await start(mollie, second), iban=spaced)
    assert await status_of(first) == "passed"
    assert await status_of(second) == "review"


@pytest.mark.parametrize("mollie_status, expected", [
    ("open", "open"), ("pending", "open"), ("canceled", "failed"), ("expired", "failed"), ("failed", "failed"),
])
async def test_unpaid_gives_no_badge(create_db_pool, mollie, mollie_status, expected):
    uid = await add_user(create_db_pool, name="Anna Virtanen")
    payment_id = await start(mollie, uid)
    await pay(mollie, payment_id, iban=new_iban(), status=mollie_status)
    assert await status_of(uid) == expected
    assert await has_badge(uid) is False


async def test_webhook_ignores_unknown_ids_and_asks_for_a_retry_when_mollie_is_down(create_db_pool, mollie):
    assert (await call("POST", "/bank-check/webhook", data={"id": "tr_unknown"})).status_code == 200
    mollie.assert_not_called()
    uid = await add_user(create_db_pool, name="Anna Virtanen")
    payment_id = await start(mollie, uid)
    mollie.side_effect = bank_check.MollieError("down")
    assert (await call("POST", "/bank-check/webhook", data={"id": payment_id})).status_code == 503
    assert await status_of(uid) == "open"  # the page still works


async def test_changing_the_name_removes_the_badge(create_db_pool, mollie):
    uid = await add_user(create_db_pool, name="Anna Virtanen")
    await pay(mollie, await start(mollie, uid), iban=new_iban())
    form = dict.fromkeys(["phone_country_code", "phone_number", "linkedin_url", "instagram_id",
                          "facebook_id", "profile_image", "languages"])
    assert (await call("PATCH", "/users/me", uid, json={**form, "name": "Anna Virtanen"})).status_code == 200
    assert await has_badge(uid) is True
    assert (await call("PATCH", "/users/me", uid, json={**form, "name": "Bill Gates"})).status_code == 200
    assert await has_badge(uid) is False
    assert await status_of(uid) == "none"


async def test_until_it_opens_only_admins_can_try_it(create_db_pool, mollie, monkeypatch):
    member = await add_user(create_db_pool, name="Anna Virtanen")
    admin = await add_user(create_db_pool, name="Meri Laine", is_admin=True)
    monkeypatch.setenv("BANK_CHECK_OPEN", "false")
    assert (await call("GET", "/bank-check", member)).json()["available"] is False
    assert (await call("POST", "/bank-check", member)).status_code == 404

    await pay(mollie, await start(mollie, admin), name="Meri Laine", iban=new_iban())
    assert await status_of(admin) == "passed"
    assert await has_badge(admin) is False  # not public yet

    monkeypatch.delenv("MOLLIE_API_KEY")
    monkeypatch.setenv("BANK_CHECK_OPEN", "true")
    assert (await call("GET", "/bank-check", admin)).json()["available"] is False


async def test_admin_review(create_db_pool, mollie):
    admin = await add_user(create_db_pool, is_admin=True)
    clear, refused, nameless = [await add_user(create_db_pool, name="Liisa Mäki-Aho") for _ in range(3)]
    ids = {}
    for uid, name in ((clear, "Maki Liisa"), (refused, "Someone Else"), (nameless, None)):
        ids[uid] = await start(mollie, uid)
        await pay(mollie, ids[uid], name=name, iban=new_iban())

    assert (await call("GET", "/admin/bank-checks", clear)).status_code == 403
    listed = {r["payment_id"] for r in (await call("GET", "/admin/bank-checks", admin)).json()}
    assert set(ids.values()) <= listed

    async def decide(uid, decision):
        return (await call("POST", f"/admin/bank-checks/{ids[uid]}/{decision}", admin)).status_code

    assert await decide(clear, "approve") == 200
    assert await decide(clear, "refuse") == 404  # already decided
    assert await decide(refused, "refuse") == 200
    assert await decide(nameless, "approve") == 400
    assert [await status_of(u) for u in (clear, refused, nameless)] == ["passed", "failed", "review"]
    actions = await create_db_pool.fetch("SELECT action FROM admin_actions WHERE target_id = $1", clear)
    assert [a["action"] for a in actions] == ["approve_bank_check"]
