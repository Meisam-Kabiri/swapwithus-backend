"""Edit Profile sends the whole profile on every save; the backend saves exactly that.

Before: empty boxes ("") were rejected with 422, so most saves failed, and a field left out
(the name) was written as NULL, which erased it. Now every field must be sent, an empty box
clears that field, and the name can't be empty.
"""

from test.factories import add_user

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.middleware.auth import FirebaseUser, get_firebase_user
from app.models.utils import snake_to_camel

PROFILE = """
    SELECT name, phone_country_code, phone_number, linkedin_url, instagram_id, facebook_id,
           profile_image, languages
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
    "languages": ["en", "fi"],
}


@pytest.fixture(autouse=True)
def rate_limiter_off():
    app.state.limiter.enabled = False
    yield
    app.dependency_overrides.clear()


async def save(uid, body, picture=None):
    app.dependency_overrides[get_firebase_user] = lambda: FirebaseUser(uid, None, True, None, picture)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        return await c.patch("/api/users/me", json=body)


async def user_with_full_profile(pool):
    uid = await add_user(pool, name="Jason Henry Jr.")
    await pool.execute(
        """UPDATE users SET phone_country_code = '+352', phone_number = '401234567',
           linkedin_url = 'https://linkedin.com/in/jason', instagram_id = 'old_insta',
           facebook_id = 'jason_f', profile_image = 'https://img.example/j.jpg',
           languages = '{en,sv}'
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
        "languages": ["fa"],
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


# ---------- languages ----------

async def languages_of(pool, uid):
    return await pool.fetchval("SELECT languages FROM users WHERE owner_firebase_uid = $1", uid)


async def test_language_codes_are_cleaned_up(create_db_pool):
    uid = await user_with_full_profile(create_db_pool)

    response = await save(uid, {**FORM, "languages": [" EN", "fi", "en", "Fa"]})

    assert response.status_code == 200, response.text
    assert await languages_of(create_db_pool, uid) == ["en", "fi", "fa"]


@pytest.mark.parametrize("empty", [[], None])
async def test_no_languages_clears_them(create_db_pool, empty):
    uid = await user_with_full_profile(create_db_pool)

    response = await save(uid, {**FORM, "languages": empty})

    assert response.status_code == 200, response.text
    assert await languages_of(create_db_pool, uid) == []


@pytest.mark.parametrize("languages,error", [
    (["en", "klingon"], "Unknown language code: klingon"),
    (["english"], "Unknown language code: english"),
    ([""], "Unknown language code"),
    (["en", 5], "valid string"),
    ("en", "valid list"),
    (["en", "fi", "sv", "de", "fr", "es", "it", "pt", "nl", "da", "no"], "At most 10 languages"),
])
async def test_wrong_languages_are_refused_and_nothing_changes(create_db_pool, languages, error):
    uid = await user_with_full_profile(create_db_pool)

    response = await save(uid, {**FORM, "languages": languages})

    assert response.status_code == 422
    assert error in response.text
    assert await languages_of(create_db_pool, uid) == ["en", "sv"]


async def test_languages_are_on_my_profile_and_the_public_profile(create_db_pool):
    from unittest.mock import patch

    from app.middleware.auth import FirebaseUser, get_firebase_user, get_optional_firebase_uid

    uid = await user_with_full_profile(create_db_pool)
    stranger = await add_user(create_db_pool)
    no_chats = patch("app.services.listing_privacy._accepted_conversations", return_value=[])
    with no_chats:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            app.dependency_overrides[get_firebase_user] = lambda: FirebaseUser(uid, None, True)
            mine = (await c.get("/api/users/me")).json()
            app.dependency_overrides[get_optional_firebase_uid] = lambda: stranger
            public = (await c.get(f"/api/users/{uid}")).json()

    assert mine["languages"] == ["en", "sv"]
    assert public["languages"] == ["en", "sv"]
    assert public["name"] == "Jason"  # a stranger still only sees the first name


async def test_a_new_user_has_no_languages(create_db_pool):
    uid = await add_user(create_db_pool)

    assert await languages_of(create_db_pool, uid) == []
