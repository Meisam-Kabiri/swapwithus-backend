"""
Admin dashboard and moderation, with the REAL admin check (only the login token is faked).

Security rules tested here:
- every admin endpoint refuses non-admins (403) and anonymous requests (401)
- bans are enforced on every logged-in request, and temporary bans expire
- only owners (SWAPWITHUS_OWNER_UIDS) can change admin rights; owners and admins can't be
  banned; the last admin can't be removed
- every admin action is in the audit log
"""
import json
from test.factories import add_listing, add_user
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient

from app.api.admin import router as admin_router
from app.main import app
from app.middleware.auth import extract_firebase_user_uid, get_optional_firebase_uid
from app.services import moderation


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    app.state.limiter.enabled = False
    monkeypatch.delenv("SWAPWITHUS_OWNER_UIDS", raising=False)
    with patch.object(moderation.firebase_auth, "revoke_refresh_tokens") as revoke, \
         patch.object(moderation.firebase_auth, "update_user") as update, \
         patch("app.services.listing_privacy._accepted_conversations", return_value=[]), \
         patch("app.api.users.close_chats_of_deleted_user", return_value={"chats_closed": 0, "chat_media_deleted": 0}):
        yield {"revoke": revoke, "update": update}
    app.dependency_overrides.clear()


async def call(method, path, uid=None, **kwargs):
    """uid fakes the login token; the admin check itself is real."""
    overrides = {extract_firebase_user_uid: lambda: uid, get_optional_firebase_uid: lambda: uid} if uid else {}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with patch.dict(app.dependency_overrides, overrides):
            return await client.request(method.upper(), path, **kwargs)


async def call_with_token(method, path, uid, **kwargs):
    """Goes through the real login check (token verification faked), including the ban check."""
    with patch("app.middleware.auth.firebase_auth.verify_id_token", return_value={"uid": uid}):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            return await getattr(client, method)(path, headers={"Authorization": "Bearer fake"}, **kwargs)


async def admin(pool):
    return await add_user(pool, is_admin=True)


async def log_entries(pool, target_id):
    return [r["action"] for r in await pool.fetch(
        "SELECT action FROM admin_actions WHERE target_id = $1 ORDER BY id", str(target_id)
    )]


ADMIN_ROUTES = [
    (method, route.path.replace("{user_id}", "x").replace("{report_id}", "1")
     .replace("{swap_id}", str(uuid4())).replace("{listing_id}", str(uuid4())))
    for route in admin_router.routes if isinstance(route, APIRoute) for method in route.methods
]


# ---------- who can use the admin API ----------

def test_every_admin_route_is_protected_by_the_admin_check():
    from app.middleware.admin import verify_admin
    assert any(d.dependency is verify_admin for d in admin_router.dependencies)
    assert len(ADMIN_ROUTES) >= 20


@pytest.mark.parametrize("method,path", ADMIN_ROUTES)
async def test_non_admins_are_refused_everywhere(create_db_pool, method, path):
    normal_user = await add_user(create_db_pool)
    response = await call(method.lower(), f"/api{path}", normal_user, json={})
    assert response.status_code == 403, (method, path, response.text)


@pytest.mark.parametrize("method,path", ADMIN_ROUTES[:5])
async def test_anonymous_requests_are_refused(create_db_pool, method, path):
    response = await call(method.lower(), f"/api{path}")
    assert response.status_code == 401


async def test_a_logged_in_user_without_a_users_row_is_not_an_admin(create_db_pool):
    response = await call("get", "/api/admin/stats", f"ghost_{uuid4()}")
    assert response.status_code == 403


async def test_a_deleted_account_is_never_an_admin(create_db_pool):
    # e.g. an account deleted before is_admin was cleared, whose login still works
    deleted_admin = await admin(create_db_pool)
    await create_db_pool.execute(
        "UPDATE users SET deleted_at = NOW() WHERE owner_firebase_uid = $1", deleted_admin
    )

    response = await call("get", "/api/admin/stats", deleted_admin)

    assert response.status_code == 403


async def test_an_admin_deleting_their_own_account_loses_admin_rights(create_db_pool):
    # Allowed on purpose (decided 2026-12-27): admin is set up again by hand afterwards
    me = await admin(create_db_pool)

    deleted = await call("delete", "/api/users/me", me)
    after = await call("get", "/api/admin/stats", me)

    assert deleted.status_code == 200, deleted.text
    assert await create_db_pool.fetchval(
        "SELECT is_admin FROM users WHERE owner_firebase_uid = $1", me
    ) is False
    assert after.status_code == 403


# ---------- bans are enforced ----------

async def test_a_banned_user_cannot_use_logged_in_endpoints(create_db_pool):
    boss, user = await admin(create_db_pool), await add_user(create_db_pool)
    assert (await call_with_token("get", "/api/favorites", user)).status_code == 200

    banned = await call("post", f"/api/admin/users/{user}/ban", boss, json={"reason": "Scamming other users"})
    assert banned.status_code == 200, banned.text

    blocked = await call_with_token("get", "/api/favorites", user)
    assert blocked.status_code == 403
    assert "suspended" in blocked.text


async def test_a_banned_user_can_still_delete_their_account(create_db_pool):
    boss, user = await admin(create_db_pool), await add_user(create_db_pool)
    await call("post", f"/api/admin/users/{user}/ban", boss, json={"reason": "Scamming other users"})
    response = await call_with_token("delete", "/api/users/me", user)
    assert response.status_code == 200, response.text


async def test_a_temporary_ban_ends_by_itself(create_db_pool):
    user = await add_user(create_db_pool)
    await create_db_pool.execute(
        "UPDATE users SET is_banned = TRUE, ban_reason = 'x', banned_at = NOW() - INTERVAL '3 days',"
        " ban_duration_days = 2 WHERE owner_firebase_uid = $1",
        user,
    )
    response = await call_with_token("get", "/api/favorites", user)
    assert response.status_code == 200, response.text
    assert await create_db_pool.fetchval("SELECT is_banned FROM users WHERE owner_firebase_uid = $1", user) is False


async def test_banning_hides_listings_cancels_swaps_and_signs_out(create_db_pool, setup):
    boss = await admin(create_db_pool)
    bad, other = await add_user(create_db_pool), await add_user(create_db_pool)
    jacket = await add_listing(create_db_pool, bad, "clothes", num_images=0)
    mine = await add_listing(create_db_pool, other, "clothes", num_images=0)
    chain = (await call("post", "/api/swaps", other, json={
        "myListingId": mine, "myListingCategory": "clothes",
        "theirListingId": jacket, "theirListingCategory": "clothes",
    })).json()["chain_id"]

    result = (await call("post", f"/api/admin/users/{bad}/ban", boss, json={"reason": "Fake listings everywhere"})).json()

    assert result["cancelled_swaps"] == 1
    assert await create_db_pool.fetchval("SELECT status FROM swap_chains WHERE chain_id = $1", chain) == "cancelled"
    detail = await call("get", f"/api/listings/clothes/{jacket}", other)
    assert detail.status_code == 404  # their listings are hidden
    setup["revoke"].assert_called_once_with(bad)  # signed out everywhere
    setup["update"].assert_called_once_with(bad, disabled=True)  # permanent: login disabled
    assert await log_entries(create_db_pool, bad) == ["ban_user"]


async def test_a_temporary_ban_does_not_disable_the_login(create_db_pool, setup):
    boss, user = await admin(create_db_pool), await add_user(create_db_pool)
    response = await call("post", f"/api/admin/users/{user}/ban", boss, json={
        "reason": "Rude messages", "permanent": False, "banDurationDays": 7,
    })
    assert response.status_code == 200, response.text
    setup["revoke"].assert_called_once_with(user)
    setup["update"].assert_not_called()


async def test_a_temporary_ban_needs_a_duration(create_db_pool):
    boss, user = await admin(create_db_pool), await add_user(create_db_pool)
    response = await call("post", f"/api/admin/users/{user}/ban", boss, json={"reason": "Rude messages", "permanent": False})
    assert response.status_code == 422


async def test_unbanning_restores_access_and_the_login(create_db_pool, setup):
    boss, user = await admin(create_db_pool), await add_user(create_db_pool)
    await call("post", f"/api/admin/users/{user}/ban", boss, json={"reason": "Scamming other users"})
    response = await call("post", f"/api/admin/users/{user}/unban", boss)

    assert response.status_code == 200, response.text
    assert (await call_with_token("get", "/api/favorites", user)).status_code == 200
    setup["update"].assert_called_with(user, disabled=False)
    assert await log_entries(create_db_pool, user) == ["ban_user", "unban_user"]


@pytest.mark.parametrize("target", ["admin", "owner", "self"])
async def test_admins_owners_and_yourself_cannot_be_banned(create_db_pool, monkeypatch, target):
    boss = await admin(create_db_pool)
    if target == "admin":
        victim = await admin(create_db_pool)
    elif target == "owner":
        victim = await add_user(create_db_pool)
        monkeypatch.setenv("SWAPWITHUS_OWNER_UIDS", victim)
    else:
        victim = boss
    response = await call("post", f"/api/admin/users/{victim}/ban", boss, json={"reason": "Trying to ban this one"})
    assert response.status_code == 403
    assert await create_db_pool.fetchval("SELECT is_banned FROM users WHERE owner_firebase_uid = $1", victim) is False


# ---------- admin rights ----------

async def test_only_owners_can_grant_admin_rights(create_db_pool, monkeypatch):
    owner, boss, user = await admin(create_db_pool), await admin(create_db_pool), await add_user(create_db_pool)
    monkeypatch.setenv("SWAPWITHUS_OWNER_UIDS", f" {owner} ,someone-else")

    by_admin = await call("post", f"/api/admin/users/{user}/make-admin", boss)
    by_owner = await call("post", f"/api/admin/users/{user}/make-admin", owner)

    assert by_admin.status_code == 403
    assert by_owner.status_code == 200, by_owner.text
    assert await create_db_pool.fetchval("SELECT is_admin FROM users WHERE owner_firebase_uid = $1", user) is True
    assert await log_entries(create_db_pool, user) == ["make_admin"]


async def test_without_owners_configured_nobody_can_change_admin_rights(create_db_pool):
    boss, user = await admin(create_db_pool), await add_user(create_db_pool)
    assert (await call("post", f"/api/admin/users/{user}/make-admin", boss)).status_code == 403


@pytest.mark.parametrize("case", ["owner", "self", "banned"])
async def test_admin_rights_rules(create_db_pool, monkeypatch, case):
    owner = await admin(create_db_pool)
    other_owner = await admin(create_db_pool)
    monkeypatch.setenv("SWAPWITHUS_OWNER_UIDS", f"{owner},{other_owner}")
    if case == "owner":
        response = await call("post", f"/api/admin/users/{other_owner}/remove-admin", owner)
        assert response.status_code == 403
    elif case == "self":
        response = await call("post", f"/api/admin/users/{owner}/remove-admin", owner)
        assert response.status_code == 403
    else:
        user = await add_user(create_db_pool, is_banned=True)
        await create_db_pool.execute("UPDATE users SET banned_at = NOW() WHERE owner_firebase_uid = $1", user)
        response = await call("post", f"/api/admin/users/{user}/make-admin", owner)
        assert response.status_code == 400


async def test_an_owner_can_remove_another_admin(create_db_pool, monkeypatch):
    owner, boss = await admin(create_db_pool), await admin(create_db_pool)
    monkeypatch.setenv("SWAPWITHUS_OWNER_UIDS", owner)
    response = await call("post", f"/api/admin/users/{boss}/remove-admin", owner)
    assert response.status_code == 200, response.text
    # and the removed admin loses access straight away
    assert (await call("get", "/api/admin/stats", boss)).status_code == 403


# ---------- listing moderation and reports ----------

REPORT = {"reportType": "scam", "description": "This listing is a scam, please check"}


async def report_listing(pool):
    owner, reporter = await add_user(pool), await add_user(pool)
    jacket = await add_listing(pool, owner, "clothes", num_images=0)
    created = await call("post", "/api/reports", reporter, json={**REPORT, "reportedListingId": jacket})
    assert created.status_code == 201, created.text
    return owner, jacket, created.json()["id"]


async def test_resolving_a_report_can_remove_the_listing(create_db_pool):
    boss = await admin(create_db_pool)
    owner, jacket, report_id = await report_listing(create_db_pool)

    resolved = await call("post", f"/api/admin/reports/{report_id}/resolve", boss,
                          json={"action": "delete_content", "notes": "Confirmed scam"})

    assert resolved.status_code == 200, resolved.text
    assert await create_db_pool.fetchval("SELECT status FROM clothes WHERE listing_id = $1", jacket) == "removed"
    assert (await call("get", f"/api/listings/clothes/{jacket}", await add_user(create_db_pool))).status_code == 404
    assert (await call("get", f"/api/listings/clothes/{jacket}", owner)).status_code == 200  # the owner still sees it
    republish = await call("patch", f"/api/listings/clothes/{jacket}", owner,
                           data={"listing": json.dumps({"status": "published", "imagesMetadata": []})})
    assert republish.status_code == 409
    assert await log_entries(create_db_pool, jacket) == ["remove_listing"]
    assert await log_entries(create_db_pool, report_id) == ["resolve_report"]


async def test_removing_a_reported_listing_cancels_its_open_swaps(create_db_pool, setup):
    boss = await admin(create_db_pool)
    owner, jacket, report_id = await report_listing(create_db_pool)
    asker = await add_user(create_db_pool)
    mine = await add_listing(create_db_pool, asker, "clothes", num_images=0)
    chain = (await call("post", "/api/swaps", asker, json={
        "myListingId": mine, "myListingCategory": "clothes",
        "theirListingId": jacket, "theirListingCategory": "clothes",
    })).json()["chain_id"]

    resolved = await call("post", f"/api/admin/reports/{report_id}/resolve", boss, json={"action": "delete_content"})

    assert resolved.status_code == 200, resolved.text
    assert await create_db_pool.fetchval("SELECT status FROM swap_chains WHERE chain_id = $1", chain) == "cancelled"
    # the asker's own listing is untouched
    assert await create_db_pool.fetchval("SELECT status FROM clothes WHERE listing_id = $1", mine) == "published"


async def test_resolving_with_other_or_warn_only_records_it(create_db_pool):
    boss = await admin(create_db_pool)
    for action in ("other", "warn"):
        owner, jacket, report_id = await report_listing(create_db_pool)
        resolved = await call("post", f"/api/admin/reports/{report_id}/resolve", boss,
                              json={"action": action, "notes": "Talked to them by email"})

        assert resolved.status_code == 200, resolved.text
        row = await create_db_pool.fetchrow(
            "SELECT status, resolution_action, resolution_notes FROM reports WHERE id = $1", report_id)
        assert tuple(row) == ("resolved", action, "Talked to them by email")
        # nothing else happens: the listing stays up and the owner isn't banned
        assert await create_db_pool.fetchval("SELECT status FROM clothes WHERE listing_id = $1", jacket) == "published"
        assert await create_db_pool.fetchval("SELECT is_banned FROM users WHERE owner_firebase_uid = $1", owner) is not True
        assert await log_entries(create_db_pool, report_id) == ["resolve_report"]


async def test_a_removed_listing_can_be_restored(create_db_pool):
    boss = await admin(create_db_pool)
    _, jacket, _ = await report_listing(create_db_pool)
    reason = {"reason": "Checked again, it's fine"}
    assert (await call("post", f"/api/admin/listings/{jacket}/remove", boss, json=reason)).status_code == 200
    restored = await call("post", f"/api/admin/listings/{jacket}/restore", boss, json=reason)
    again = await call("post", f"/api/admin/listings/{jacket}/restore", boss, json=reason)

    assert restored.status_code == 200, restored.text
    assert await create_db_pool.fetchval("SELECT status FROM clothes WHERE listing_id = $1", jacket) == "published"
    assert again.status_code == 400


async def test_banning_an_admin_from_a_report_leaves_the_report_open(create_db_pool):
    boss, other_admin = await admin(create_db_pool), await admin(create_db_pool)
    reporter = await add_user(create_db_pool)
    report_id = (await call("post", "/api/reports", reporter, json={**REPORT, "reportedUid": other_admin})).json()["id"]

    response = await call("post", f"/api/admin/reports/{report_id}/resolve", boss, json={"action": "ban_user"})

    assert response.status_code == 403
    assert await create_db_pool.fetchval("SELECT status FROM reports WHERE id = $1", report_id) == "pending"


async def test_resolving_with_ban_says_the_user_was_banned(create_db_pool):
    boss = await admin(create_db_pool)
    owner, _, report_id = await report_listing(create_db_pool)
    await create_db_pool.execute("UPDATE reports SET reported_uid = $1 WHERE id = $2", owner, report_id)

    response = await call("post", f"/api/admin/reports/{report_id}/resolve", boss, json={"action": "ban_user"})

    assert response.status_code == 200, response.text
    assert response.json()["user_banned"] is True
    assert await create_db_pool.fetchval("SELECT is_banned FROM users WHERE owner_firebase_uid = $1", owner) is True


async def test_a_failed_ban_still_resolves_and_says_so_in_a_200(create_db_pool):
    # The report is resolved before the ban runs; if the ban then fails the admin must be told,
    # in a field the page can read (not an error code it would treat as "nothing happened")
    boss = await admin(create_db_pool)
    owner, _, report_id = await report_listing(create_db_pool)
    await create_db_pool.execute("UPDATE reports SET reported_uid = $1 WHERE id = $2", owner, report_id)

    with patch("app.api.admin.moderation.ban_user", side_effect=moderation.ModerationError("User not found", 404)):
        response = await call("post", f"/api/admin/reports/{report_id}/resolve", boss, json={"action": "ban_user"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["user_banned"], body["ban_error"]) == (False, "User not found")
    assert "wasn't banned" in body["message"]
    assert await create_db_pool.fetchval("SELECT status FROM reports WHERE id = $1", report_id) == "resolved"
    assert await create_db_pool.fetchval("SELECT is_banned FROM users WHERE owner_firebase_uid = $1", owner) is not True


async def test_dismissing_a_report_keeps_the_notes(create_db_pool):
    boss = await admin(create_db_pool)
    _, _, report_id = await report_listing(create_db_pool)
    response = await call("post", f"/api/admin/reports/{report_id}/dismiss", boss, json={"notes": "Not a scam"})

    assert response.status_code == 200, response.text
    row = await create_db_pool.fetchrow("SELECT status, resolution_notes FROM reports WHERE id = $1", report_id)
    assert (row["status"], row["resolution_notes"]) == ("dismissed", "Not a scam")


async def test_reports_list_uses_snake_case_and_validates_filters(create_db_pool):
    boss = await admin(create_db_pool)
    await report_listing(create_db_pool)
    listed = await call("get", "/api/admin/reports", boss)
    bad_filter = await call("get", "/api/admin/reports?status=everything", boss)

    assert listed.status_code == 200, listed.text
    assert "reporter_uid" in listed.json()[0]
    assert bad_filter.status_code == 422


# ---------- swaps ----------

async def test_admin_swap_list_and_cancel_work_on_swap_chains(create_db_pool):
    boss = await admin(create_db_pool)
    giver, receiver = await add_user(create_db_pool), await add_user(create_db_pool)
    sofa = await add_listing(create_db_pool, giver, "clothes", num_images=0, offer_type="free", title="Blue sofa")
    chain = (await call("post", "/api/swaps", receiver, json={"theirListingId": sofa, "theirListingCategory": "clothes"})).json()

    listed = (await call("get", "/api/admin/swaps?status=pending", boss)).json()
    short = await call("post", f"/api/admin/swaps/{chain['chain_id']}/cancel", boss, json={"reason": "no"})
    cancelled = await call("post", f"/api/admin/swaps/{chain['chain_id']}/cancel", boss,
                           json={"reason": "Reported as a fake giveaway"})

    mine = next(s for s in listed if s["id"] == chain["chain_id"])
    assert (mine["requester_uid"], mine["recipient_uid"], mine["is_gift"]) == (receiver, giver, True)
    assert mine["requested_item_title"] == "Blue sofa"
    assert short.status_code == 422
    assert cancelled.status_code == 200, cancelled.text
    row = await create_db_pool.fetchrow("SELECT status, cancel_reason FROM swap_chains WHERE chain_id = $1", chain["chain_id"])
    assert row["status"] == "cancelled" and "fake giveaway" in row["cancel_reason"]
    assert await log_entries(create_db_pool, chain["chain_id"]) == ["cancel_swap"]


# ---------- users, stats, audit log ----------

async def test_user_search_treats_wildcards_literally_and_sorting_is_allowlisted(create_db_pool):
    boss = await admin(create_db_pool)
    await add_user(create_db_pool, email=f"percent_{uuid4().hex[:6]}@example.com")

    wildcard = (await call("get", "/api/admin/users?search=%25", boss)).json()  # search for "%"
    injection = await call("get", "/api/admin/users?sort_by=u.email;DROP TABLE users", boss)

    assert wildcard["total"] == 0  # "%" is not "match everything"
    assert injection.status_code == 422


async def test_users_list_is_snake_case_with_ban_and_owner_flags(create_db_pool, monkeypatch):
    boss = await admin(create_db_pool)
    monkeypatch.setenv("SWAPWITHUS_OWNER_UIDS", boss)
    users = (await call("get", "/api/admin/users?status=admin&page_size=100", boss)).json()
    me = next(u for u in users["items"] if u["owner_firebase_uid"] == boss)
    assert me["is_owner"] is True and me["is_admin"] is True and me["is_banned"] is False


async def test_users_list_and_details_count_every_listing_the_user_owns(create_db_pool):
    # The admin users page showed "0 listings" for everyone: the list never sent the count
    boss = await admin(create_db_pool)
    owner, empty = await add_user(create_db_pool), await add_user(create_db_pool)
    await add_listing(create_db_pool, owner, "books", num_images=0)
    await add_listing(create_db_pool, owner, "books", num_images=0)
    await add_listing(create_db_pool, owner, "clothes", num_images=0)
    paused = await add_listing(create_db_pool, owner, "others", num_images=0)
    await create_db_pool.execute("UPDATE others SET status = 'paused' WHERE listing_id = $1", paused)

    users = (await call("get", "/api/admin/users?page_size=100", boss)).json()["items"]
    counts = {u["owner_firebase_uid"]: u["total_listings"] for u in users}
    details = (await call("get", f"/api/admin/users/{owner}", boss)).json()

    assert counts[owner] == 4  # paused ones count too: they are still the user's listings
    assert counts[empty] == 0
    assert details["user"]["total_listings"] == details["total_listings"] == 4


async def test_stats_count_swap_chains(create_db_pool):
    boss = await admin(create_db_pool)
    before = (await call("get", "/api/admin/stats", boss)).json()
    giver, receiver = await add_user(create_db_pool), await add_user(create_db_pool)
    sofa = await add_listing(create_db_pool, giver, "clothes", num_images=0, offer_type="free")
    await call("post", "/api/swaps", receiver, json={"theirListingId": sofa, "theirListingCategory": "clothes"})
    after = (await call("get", "/api/admin/stats", boss)).json()

    assert after["total_swaps"] == before["total_swaps"] + 1
    assert after["swaps_pending"] == before["swaps_pending"] + 1


async def test_the_audit_log_lists_actions_newest_first(create_db_pool):
    boss, user = await admin(create_db_pool), await add_user(create_db_pool)
    await call("post", f"/api/admin/users/{user}/ban", boss, json={"reason": "Scamming other users"})
    await call("post", f"/api/admin/users/{user}/unban", boss)

    log = (await call("get", f"/api/admin/actions?target_type=user&target_id={user}", boss)).json()
    assert [e["action"] for e in log["items"]] == ["unban_user", "ban_user"]
    assert log["items"][1]["reason"] == "Scamming other users"
    assert log["items"][1]["admin_uid"] == boss


async def test_admin_analytics_respond(create_db_pool):
    boss = await admin(create_db_pool)
    for path in ("/api/admin/analytics/growth?days=30", "/api/admin/analytics/categories", "/api/admin/listings?status=removed"):
        response = await call("get", path, boss)
        assert response.status_code == 200, (path, response.text)
