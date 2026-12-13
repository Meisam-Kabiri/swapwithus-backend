"""Edit Profile sends the whole profile on every save; the backend saves exactly that.

Before: empty boxes ("") were rejected with 422, so most saves failed, and a field left out
(the name) was written as NULL, which erased it. Now every field must be sent, an empty box
clears that field, and the name can't be empty.
"""

from test.factories import add_user

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.middleware.auth import extract_firebase_user_uid
from app.models.utils import snake_to_camel

PROFILE = """
    SELECT name, phone_country_code, phone_number, linkedin_url, instagram_id, facebook_id,
           profile_image
    FROM users WHERE owner_firebase_uid = $1
"""

# What the Edit Profile form sends: every field, empty boxes as null
FORM = {
    "name": "Jason Henry",
    "phone_country_code": "+358",
    "phone_number": None,
    "linkedin_url": None,
    "instagram_id": "jason_insta",
    "facebook_id": None,
    "profile_image": None,
}


@pytest.fixture(autouse=True)
def rate_limiter_off():
    app.state.limiter.enabled = False
    yield
    app.dependency_overrides.clear()


async def save(uid, body):
    app.dependency_overrides[extract_firebase_user_uid] = lambda: uid
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        return await c.patch("/api/users/me", json=body)


async def user_with_full_profile(pool):
    uid = await add_user(pool, name="Jason Henry Jr.")
    await pool.execute(
        """UPDATE users SET phone_country_code = '+352', phone_number = '401234567',
           linkedin_url = 'https://linkedin.com/in/jason', instagram_id = 'old_insta',
           facebook_id = 'jason_f', profile_image = 'https://img.example/j.jpg'
           WHERE owner_firebase_uid = $1""",
        uid,
    )
    return uid


async def test_the_form_is_saved_as_sent(create_db_pool):
    uid = await user_with_full_profile(create_db_pool)

    response = await save(uid, FORM)

    assert response.status_code == 200, response.text
    assert dict(await create_db_pool.fetchrow(PROFILE, uid)) == FORM


async def test_empty_boxes_clear_those_fields_instead_of_failing(create_db_pool):
    # The old form sends empty boxes as "" (was a 422)
    uid = await user_with_full_profile(create_db_pool)

    response = await save(
        uid, {**FORM, "phone_number": "", "linkedin_url": "", "facebook_id": "   "}
    )

    assert response.status_code == 200, response.text
    row = await create_db_pool.fetchrow(PROFILE, uid)
    assert row["phone_number"] is None
    assert row["linkedin_url"] is None
    assert row["facebook_id"] is None
    assert row["name"] == "Jason Henry"


async def test_camel_case_names_work_too(create_db_pool):
    uid = await user_with_full_profile(create_db_pool)
    camel = {
        "name": "Jason Henry",
        "phoneCountryCode": "+358",
        "phoneNumber": "40111222",
        "linkedinUrl": "",
        "instagramId": "jason_insta",
        "facebookId": None,
        "profileImage": None,
    }

    response = await save(uid, camel)

    assert response.status_code == 200, response.text
    row = await create_db_pool.fetchrow(PROFILE, uid)
    assert row["phone_number"] == "40111222"
    assert row["linkedin_url"] is None


@pytest.mark.parametrize("missing", list(FORM))
async def test_a_missing_field_is_refused_and_nothing_is_wiped(create_db_pool, missing):
    # The old form leaves out the name: it used to be erased, now the save is refused
    uid = await user_with_full_profile(create_db_pool)
    before = await create_db_pool.fetchrow(PROFILE, uid)

    response = await save(uid, {k: v for k, v in FORM.items() if k != missing})

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", snake_to_camel(missing)]
    assert await create_db_pool.fetchrow(PROFILE, uid) == before


@pytest.mark.parametrize("name", ["", "   ", None])
async def test_the_name_cannot_be_empty(create_db_pool, name):
    uid = await user_with_full_profile(create_db_pool)

    response = await save(uid, {**FORM, "name": name})

    assert response.status_code == 422
    assert "Name can't be empty" in response.text
    assert await create_db_pool.fetchval(
        "SELECT name FROM users WHERE owner_firebase_uid = $1", uid
    ) == "Jason Henry Jr."


async def test_a_real_value_that_breaks_a_rule_is_still_refused(create_db_pool):
    uid = await user_with_full_profile(create_db_pool)
    before = await create_db_pool.fetchrow(PROFILE, uid)

    response = await save(uid, {**FORM, "phone_number": "12ab"})

    assert response.status_code == 422
    assert await create_db_pool.fetchrow(PROFILE, uid) == before


async def test_unknown_fields_are_ignored_not_written(create_db_pool):
    uid = await user_with_full_profile(create_db_pool)

    response = await save(uid, {**FORM, "is_admin": True, "email": "x@evil.test"})

    assert response.status_code == 200, response.text
    row = await create_db_pool.fetchrow(
        "SELECT email, is_admin FROM users WHERE owner_firebase_uid = $1", uid
    )
    assert row["is_admin"] is False
    assert row["email"] != "x@evil.test"


async def test_missing_user_gets_404_not_500(create_db_pool):
    response = await save("nobody_" + "x" * 20, FORM)

    assert response.status_code == 404
