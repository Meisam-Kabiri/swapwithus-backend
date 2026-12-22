"""
Reviews and thank-you notes on swap chains (they used to check the old swaps table, so nobody
could review a real swap). A swap gets star reviews; a gift gets a thank-you note from its
receiver: text only, no stars. Reports about swaps and listings point at the real tables too.
"""
from test.factories import add_listing, add_user
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.middleware.auth import extract_firebase_user_uid, get_optional_firebase_uid


@pytest.fixture(autouse=True)
def setup():
    app.state.limiter.enabled = False
    with patch("app.services.listing_privacy._accepted_conversations", return_value=[]):
        yield
    app.dependency_overrides.clear()


async def call(method, path, uid=None, **kwargs):
    overrides = {extract_firebase_user_uid: lambda: uid, get_optional_firebase_uid: lambda: uid} if uid else {}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with patch.dict(app.dependency_overrides, overrides):
            return await getattr(client, method)(path, **kwargs)


async def finish(chain_id, givers, receivers):
    for giver in givers:
        response = await call("post", f"/api/swaps/{chain_id}/accept", giver)
        assert response.status_code in (200, 400), response.text  # 400: already accepted when proposing
    for receiver in receivers:
        response = await call("post", f"/api/swaps/{chain_id}/confirm-receipt", receiver)
        assert response.status_code == 200, response.text


async def completed_swap(pool):
    a, b = await add_user(pool), await add_user(pool)
    mine = await add_listing(pool, a, "clothes", num_images=0)
    theirs = await add_listing(pool, b, "clothes", num_images=0)
    created = await call("post", "/api/swaps", a, json={
        "myListingId": mine, "myListingCategory": "clothes",
        "theirListingId": theirs, "theirListingCategory": "clothes",
    })
    assert created.status_code == 201, created.text
    chain_id = created.json()["chain_id"]
    await finish(chain_id, [b], [a, b])
    return a, b, chain_id


async def completed_gift(pool):
    giver, receiver = await add_user(pool), await add_user(pool)
    sofa = await add_listing(pool, giver, "clothes", num_images=0, offer_type="free")
    created = await call("post", "/api/swaps", receiver, json={"theirListingId": sofa, "theirListingCategory": "clothes"})
    assert created.status_code == 201, created.text
    chain_id = created.json()["chain_id"]
    await finish(chain_id, [giver], [receiver])
    return giver, receiver, chain_id


def review(chain_id, reviewee, **fields):
    return {"swapId": chain_id, "revieweeUid": reviewee, **fields}


# ---------- reviews after a swap ----------

async def test_both_people_in_a_completed_swap_can_rate_each_other(create_db_pool):
    a, b, chain_id = await completed_swap(create_db_pool)

    can = (await call("get", f"/api/reviews/can-review/{chain_id}", a)).json()
    first = await call("post", "/api/reviews", a, json=review(chain_id, b, rating=5, comment="Great swap"))
    second = await call("post", "/api/reviews", b, json=review(chain_id, a, rating=4))
    can_again = (await call("get", f"/api/reviews/can-review/{chain_id}", a)).json()
    profile = (await call("get", f"/api/users/{b}", a)).json()

    assert can == {"can_review": True, "kind": "review", "reviewees": [b]}
    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    assert can_again["can_review"] is False
    assert profile["totalReviews"] == 1
    assert profile["averageRating"] == 5.0
    assert profile["totalSwapsCompleted"] == 1


async def test_a_swap_cannot_be_reviewed_before_it_is_completed(create_db_pool):
    a, b = await add_user(create_db_pool), await add_user(create_db_pool)
    mine = await add_listing(create_db_pool, a, "clothes", num_images=0)
    theirs = await add_listing(create_db_pool, b, "clothes", num_images=0)
    chain_id = (await call("post", "/api/swaps", a, json={
        "myListingId": mine, "myListingCategory": "clothes",
        "theirListingId": theirs, "theirListingCategory": "clothes",
    })).json()["chain_id"]

    can = (await call("get", f"/api/reviews/can-review/{chain_id}", a)).json()
    response = await call("post", "/api/reviews", a, json=review(chain_id, b, rating=5))

    assert can["can_review"] is False
    assert response.status_code == 400


@pytest.mark.parametrize("problem", ["twice", "outsider", "wrong_person", "thanks_on_swap", "no_stars"])
async def test_reviews_that_are_refused(create_db_pool, problem):
    a, b, chain_id = await completed_swap(create_db_pool)
    if problem == "twice":
        assert (await call("post", "/api/reviews", a, json=review(chain_id, b, rating=5))).status_code == 201
        response = await call("post", "/api/reviews", a, json=review(chain_id, b, rating=3))
    elif problem == "outsider":
        response = await call("post", "/api/reviews", await add_user(create_db_pool), json=review(chain_id, b, rating=1))
    elif problem == "wrong_person":
        response = await call("post", "/api/reviews", a, json=review(chain_id, await add_user(create_db_pool), rating=1))
    elif problem == "thanks_on_swap":
        response = await call("post", "/api/reviews", a, json=review(chain_id, b, kind="thanks", comment="Thank you!"))
    else:
        response = await call("post", "/api/reviews", a, json=review(chain_id, b))
    assert response.status_code in (400, 403, 422), response.text


# ---------- thank-you notes after a gift ----------

async def test_the_receiver_of_a_gift_can_thank_the_giver(create_db_pool):
    giver, receiver, chain_id = await completed_gift(create_db_pool)

    can = (await call("get", f"/api/reviews/can-review/{chain_id}", receiver)).json()
    thanks = await call("post", "/api/reviews", receiver, json=review(
        chain_id, giver, kind="thanks", comment="Thank you so much, the sofa is perfect!",
    ))
    received = (await call("get", f"/api/reviews/user/{giver}", receiver)).json()
    profile = (await call("get", f"/api/users/{giver}", receiver)).json()

    assert can == {"can_review": True, "kind": "thanks", "reviewees": [giver]}
    assert thanks.status_code == 201, thanks.text
    assert [(r["kind"], r["rating"]) for r in received["reviews"]] == [("thanks", None)]
    assert profile["totalThanks"] == 1
    assert profile["itemsGiven"] == 1
    assert profile["totalReviews"] == 0  # a thank-you note isn't a star review
    assert profile["totalSwapsCompleted"] == 0  # a gift isn't a swap


@pytest.mark.parametrize("problem", ["stars_on_gift", "giver_thanks_receiver", "empty_note", "stars_in_thanks"])
async def test_thank_you_notes_that_are_refused(create_db_pool, problem):
    giver, receiver, chain_id = await completed_gift(create_db_pool)
    if problem == "stars_on_gift":
        response = await call("post", "/api/reviews", receiver, json=review(chain_id, giver, rating=5))
    elif problem == "giver_thanks_receiver":
        response = await call("post", "/api/reviews", giver, json=review(chain_id, receiver, kind="thanks", comment="Enjoy!"))
    elif problem == "empty_note":
        response = await call("post", "/api/reviews", receiver, json=review(chain_id, giver, kind="thanks", comment="  "))
    else:
        response = await call("post", "/api/reviews", receiver, json=review(
            chain_id, giver, kind="thanks", comment="Thanks!", rating=5,
        ))
    assert response.status_code in (400, 422), response.text


async def test_a_thank_you_note_can_be_edited_but_not_given_stars(create_db_pool):
    giver, receiver, chain_id = await completed_gift(create_db_pool)
    note = (await call("post", "/api/reviews", receiver, json=review(
        chain_id, giver, kind="thanks", comment="Thanks!",
    ))).json()

    edited = await call("patch", f"/api/reviews/{note['review_id']}", receiver, json={"comment": "Thanks a lot!"})
    starred = await call("patch", f"/api/reviews/{note['review_id']}", receiver, json={"rating": 5})

    assert edited.status_code == 200, edited.text
    assert starred.status_code == 400


# ---------- reports ----------

REPORT = {"reportType": "scam", "description": "This looks like a scam to me"}


async def test_a_listing_and_a_swap_can_be_reported(create_db_pool):
    a, b, chain_id = await completed_swap(create_db_pool)
    jacket = await add_listing(create_db_pool, b, "clothes", num_images=0)

    listing_report = await call("post", "/api/reports", a, json={**REPORT, "reportedListingId": jacket})
    swap_report = await call("post", "/api/reports", a, json={**REPORT, "reportedSwapId": chain_id})

    assert listing_report.status_code == 201, listing_report.text
    assert swap_report.status_code == 201, swap_report.text


@pytest.mark.parametrize("target", ["reportedListingId", "reportedSwapId"])
async def test_reporting_something_that_does_not_exist_is_404(create_db_pool, target):
    reporter = await add_user(create_db_pool)
    for missing in ("00000000-0000-0000-0000-000000000000", "not-an-id"):
        response = await call("post", "/api/reports", reporter, json={**REPORT, target: missing})
        assert response.status_code == 404, response.text


# ---------- reviews after an account is deleted ----------

async def test_reviews_of_a_deleted_user_are_kept_their_own_profile_is_hidden(create_db_pool):
    from app.services.account_data import close_account

    writer, other, chain_id = await completed_swap(create_db_pool)
    assert (await call("post", "/api/reviews", writer, json=review(chain_id, other, rating=5, comment="Great swap"))).status_code == 201
    assert (await call("post", "/api/reviews", other, json=review(chain_id, writer, rating=2, comment="Never showed up"))).status_code == 201

    async with create_db_pool.acquire() as conn:
        await close_account(conn, writer)

    kept = (await call("get", f"/api/reviews/user/{other}", other)).json()["reviews"]
    about_writer = await create_db_pool.fetchval("SELECT COUNT(*) FROM reviews WHERE reviewee_uid = $1", writer)
    writers_page = await call("get", f"/api/reviews/user/{writer}", other)
    written_by_other = (await call("get", "/api/reviews/my-reviews", other)).json()["reviews"]
    profile = (await call("get", f"/api/users/{other}", other)).json()

    assert len(kept) == 1
    assert kept[0]["comment"] == "Great swap" and kept[0]["rating"] == 5
    assert kept[0]["reviewerDeleted"] is True
    assert kept[0]["reviewerUid"] is None and kept[0]["reviewerName"] is None
    assert profile["totalReviews"] == 1 and profile["averageRating"] == 5.0
    # the review about the deleted user is kept (fraud history) but nobody can see it
    assert about_writer == 1
    assert writers_page.status_code == 404
    assert written_by_other[0]["revieweeDeleted"] is True and written_by_other[0]["revieweeName"] is None



async def test_a_review_with_its_writer_still_there_is_not_marked_deleted(create_db_pool):
    a, b, chain_id = await completed_swap(create_db_pool)
    await call("post", "/api/reviews", a, json=review(chain_id, b, rating=4))

    listed = (await call("get", f"/api/reviews/user/{b}", b)).json()["reviews"]

    assert listed[0]["reviewerDeleted"] is False and listed[0]["reviewerUid"] == a


async def test_visitors_who_are_not_signed_in_can_read_reviews(create_db_pool):
    a, b, chain_id = await completed_swap(create_db_pool)
    await call("post", "/api/reviews", a, json=review(chain_id, b, rating=5, comment="Great swap"))

    response = await call("get", f"/api/reviews/user/{b}")  # no login
    writing = await call("post", "/api/reviews", json=review(chain_id, b, rating=1))  # still needs a login

    assert response.status_code == 200, response.text
    assert [r["comment"] for r in response.json()["reviews"]] == ["Great swap"]
    assert response.json()["stats"]["total_reviews"] == 1
    assert writing.status_code in (401, 403)
