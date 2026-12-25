"""
Unified swap engine built on swap_chains + swap_legs.

A swap is one chain (the deal) + N legs (each item handoff). A direct 2-person
swap is simply a chain with 2 legs, so this one engine handles direct AND
multi-way (3+) swaps - there is no separate 2-party path.

Lifecycle (swap_chains.status):
    pending   -> proposed; waiting for every GIVER to accept their leg
    accepted  -> all givers accepted; items are exchanged in real life
    completed -> every RECEIVER confirmed receipt; each item gets its after-swap status
    cancelled -> someone declined / cancelled before completion

A gift (an item offered for free) is a chain with ONE leg: giver -> receiver, nothing back.
Several people can ask for the same item at once; when the giver accepts one request, the
others are declined automatically.

Per leg:
    accepted  -> the from_user (giver) agreed to the swap
    received  -> the to_user (receiver) confirmed they got the item

Listings never change owner. When a swap completes, each listing gets a status (swapped,
given or lent) and a link to the swap, and is hidden from browse. Homes and caravans stay
published: their swap was a stay or a trip.

All functions take an asyncpg connection; the API layer owns the pool. Multi-step
operations open their own transaction so they are atomic.
"""

import logging

from app.constants import LISTING_CATEGORIES, OFFER_TYPE_CATEGORIES, TEMPORARY_SWAP_CATEGORIES
from app.services.chat_status import update_chat_status
from app.services.listing_privacy import first_name_only
from app.services.moderation import not_from_banned_owner_sql
from app.services.swap_chain_finder import SwapChain, SwapEdge, find_swap_chains
from app.utils.cdn_auth import build_cdn_image_url

logger = logging.getLogger(__name__)

# Only an ACCEPTED swap holds an item: it has been promised to someone. Pending requests can
# coexist (several people may ask for the same item); accepting one declines the others.
LOCKING_STATUSES = ("accepted",)

# Limits on asking for free items, so one person can't claim everything (for example to resell)
MAX_OPEN_FREE_REQUESTS = 5
MAX_FREE_REQUESTS_PER_WEEK = 10

DECLINED_BECAUSE_TAKEN = "The item went to someone else"
ITEM_NO_LONGER_AVAILABLE = "The item is no longer available"


class RequestLimitReached(Exception):
    """Too many free-item requests (the API answers 429)."""


async def listings_already_in_active_chain(conn, listing_ids: list[str]) -> set[str]:
    """Return the subset of listing_ids that are already promised in an accepted chain."""
    if not listing_ids:
        return set()
    rows = await conn.fetch(
        """
        SELECT DISTINCT l.listing_id
        FROM swap_legs l
        JOIN swap_chains c ON c.chain_id = l.chain_id
        WHERE l.listing_id = ANY($1::uuid[]) AND c.status = ANY($2)
        """,
        listing_ids,
        list(LOCKING_STATUSES),
    )
    return {str(r["listing_id"]) for r in rows}


async def cancel_pending_requests_for_listing(conn, listing_id: str) -> list:
    """The owner paused or deleted this item: requests still waiting for an answer can't go ahead.
    Accepted swaps aren't touched here. Returns the cancelled chain ids (for update_chat_status)."""
    rows = await conn.fetch(
        """
        UPDATE swap_chains
        SET status = 'cancelled', cancelled_at = NOW(), cancel_reason = $2, updated_at = NOW()
        WHERE status = 'pending' AND chain_id IN (SELECT chain_id FROM swap_legs WHERE listing_id = $1::uuid)
        RETURNING chain_id
        """,
        listing_id,
        ITEM_NO_LONGER_AVAILABLE,
    )
    return [row["chain_id"] for row in rows]


async def find_suggested_chains(conn, user_uid: str, max_length: int = 3) -> list[dict]:
    """
    System-discovered swaps: build the giver->wanter graph from wishlist_matches,
    find 2- and 3-way loops, and return the ones that involve this user and whose
    items aren't already locked in another active chain. These are SUGGESTIONS -
    nothing is created until the user proposes one.
    """
    rows = await conn.fetch(
        """
        SELECT giver_firebase_uid, wanter_firebase_uid, listing_id, category
        FROM wishlist_matches
        WHERE giver_firebase_uid IS NOT NULL
        """
    )
    # edge: the listing's owner (giver) hands listing to the wishlist owner (wanter)
    edges = [
        SwapEdge(
            from_user=r["giver_firebase_uid"],
            to_user=r["wanter_firebase_uid"],
            listing_id=str(r["listing_id"]),
            category=r["category"],
        )
        for r in rows
    ]

    chains = find_swap_chains(edges, max_length=max_length)

    suggestions: list[dict] = []
    for chain in chains:
        if user_uid not in chain.participants:
            continue
        listing_ids = [leg.listing_id for leg in chain.legs]
        if await listings_already_in_active_chain(conn, listing_ids):
            continue  # an item is already tied up; not a live suggestion
        try:
            await _assert_listings_available(conn, chain.legs)
        except (ValueError, LookupError):
            continue  # an item was paused, swapped, given away or deleted
        suggestions.append(_serialize_found_chain(chain))
    return suggestions


def _serialize_found_chain(chain: SwapChain) -> dict:
    """A not-yet-created chain (suggestion) as a serialisable dict."""
    return {
        "length": chain.length,
        "participants": sorted(chain.participants),
        "legs": [
            {
                "from_user": leg.from_user,
                "to_user": leg.to_user,
                "listing_id": leg.listing_id,
                "category": leg.category,
            }
            for leg in chain.legs
        ],
    }


async def get_listing_owner(conn, category: str, listing_id: str) -> str | None:
    """Owner uid of a listing, or None if it doesn't exist. Validates the category."""
    if category not in LISTING_CATEGORIES:
        raise ValueError(f"Unknown category: {category}")
    # category checked against the allowlist, safe to interpolate as a table name
    return await conn.fetchval(
        f"SELECT owner_firebase_uid FROM {category} WHERE listing_id = $1", listing_id
    )


async def _assert_listings_available(conn, legs: list[SwapEdge]) -> None:
    """Every listing in the swap must exist and be published (not paused, swapped, given or lent)."""
    for leg in legs:
        if leg.category not in LISTING_CATEGORIES:
            raise ValueError(f"Unknown category: {leg.category}")
        row = await conn.fetchrow(
            f"SELECT l.status, {not_from_banned_owner_sql('l')} AS owner_ok "
            f"FROM {leg.category} l WHERE l.listing_id = $1",
            leg.listing_id,
        )
        if row is None:
            raise LookupError("This item is no longer available")
        if row["status"] != "published" or not row["owner_ok"]:
            raise ValueError("This item is no longer available")


async def propose_chain(
    conn,
    legs: list[SwapEdge],
    conversation_id: str | None = None,
    auto_accept_from_user: str | None = None,
) -> dict:
    """
    Create a pending chain from a set of legs (a found cycle, or a direct request).
    Fails if any listing is already locked in another active chain (prevents
    double-booking the same item).

    auto_accept_from_user: if set, that user's leg starts already accepted - used
    for direct requests, where the initiator has implicitly agreed by proposing.
    """
    if not legs:
        raise ValueError("A swap needs at least one item")

    listing_ids = [leg.listing_id for leg in legs]

    async with conn.transaction():
        await _assert_listings_available(conn, legs)
        locked = await listings_already_in_active_chain(conn, listing_ids)
        if locked:
            raise ValueError("This item has already been promised to someone else")

        chain_row = await conn.fetchrow(
            """
            INSERT INTO swap_chains (status, conversation_id)
            VALUES ('pending', $1)
            RETURNING chain_id, status, conversation_id, created_at
            """,
            conversation_id,
        )
        chain_id = chain_row["chain_id"]

        # The title is kept on the swap, so it can still be shown after the listing is deleted
        # (categories were checked by _assert_listings_available above)
        titles = [
            await conn.fetchval(f"SELECT title FROM {leg.category} WHERE listing_id = $1", leg.listing_id)
            for leg in legs
        ]
        await conn.executemany(
            """
            INSERT INTO swap_legs (chain_id, from_user, to_user, listing_id, category, listing_title)
            VALUES ($1, $2, $3, $4, $5, $6)
            """,
            [
                (chain_id, leg.from_user, leg.to_user, leg.listing_id, leg.category, title)
                for leg, title in zip(legs, titles)
            ],
        )

        if auto_accept_from_user:
            await conn.execute(
                """
                UPDATE swap_legs SET accepted = TRUE, accepted_at = NOW()
                WHERE chain_id = $1 AND from_user = $2
                """,
                chain_id,
                auto_accept_from_user,
            )

        logger.info(f"Proposed chain {chain_id} with {len(legs)} legs")
        return await _chain_detail(conn, chain_id)


async def request_free_item(
    conn, receiver_uid: str, listing_id: str, category: str, conversation_id: str | None = None
) -> dict:
    """
    Ask for an item that is offered for free: a 1-leg chain (giver -> receiver), nothing back.
    The giver still has to accept. Limits stop one person from claiming everything.
    """
    if category not in OFFER_TYPE_CATEGORIES:
        raise ValueError("Only items can be given for free")  # homes can't be free
    listing = await conn.fetchrow(
        f"SELECT owner_firebase_uid, offer_type FROM {category} WHERE listing_id = $1", listing_id
    )
    if not listing:
        raise LookupError("The requested listing was not found")
    giver_uid = listing["owner_firebase_uid"]
    if giver_uid == receiver_uid:
        raise ValueError("You can't ask for your own item")
    if listing["offer_type"] not in ("free", "swap_or_free"):
        raise ValueError("This item is offered for a swap only: offer one of your items")

    # One open request per item and person
    already_asked = await conn.fetchval(
        """
        SELECT 1 FROM swap_chains c JOIN swap_legs l ON l.chain_id = c.chain_id
        WHERE l.listing_id = $1 AND l.to_user = $2 AND c.status IN ('pending', 'accepted')
        """,
        listing_id,
        receiver_uid,
    )
    if already_asked:
        raise ValueError("You have already asked for this item")

    # Free requests = 1-leg chains where this user receives
    open_requests, requests_this_week = await conn.fetchrow(
        """
        WITH free_requests AS (
            SELECT c.chain_id, c.status, c.created_at
            FROM swap_chains c JOIN swap_legs l ON l.chain_id = c.chain_id
            WHERE l.to_user = $1
              AND (SELECT COUNT(*) FROM swap_legs x WHERE x.chain_id = c.chain_id) = 1
        )
        SELECT COUNT(*) FILTER (WHERE status = 'pending'),
               COUNT(*) FILTER (WHERE created_at > NOW() - INTERVAL '7 days')
        FROM free_requests
        """,
        receiver_uid,
    )
    if open_requests >= MAX_OPEN_FREE_REQUESTS:
        raise RequestLimitReached(
            f"You can have at most {MAX_OPEN_FREE_REQUESTS} open requests for free items"
        )
    if requests_this_week >= MAX_FREE_REQUESTS_PER_WEEK:
        raise RequestLimitReached(
            f"You can ask for at most {MAX_FREE_REQUESTS_PER_WEEK} free items per week"
        )

    leg = SwapEdge(giver_uid, receiver_uid, listing_id, category)
    return await propose_chain(conn, [leg], conversation_id=conversation_id)


async def propose_suggested_chain(conn, user_uid: str, legs: list[SwapEdge]) -> dict:
    """
    Materialise a suggested chain into a real pending chain. Validates that the
    requesting user is actually a participant and that every leg's giver really
    owns the listing (so a client can't fabricate legs). The requesting user's
    leg is pre-accepted.
    """
    participants = {leg.from_user for leg in legs} | {leg.to_user for leg in legs}
    if user_uid not in participants:
        raise PermissionError("You are not part of this swap")

    for leg in legs:
        owner = await get_listing_owner(conn, leg.category, leg.listing_id)
        if owner is None:
            raise LookupError("This item is no longer available")
        if owner != leg.from_user:
            raise ValueError(f"Listing {leg.listing_id} is not owned by {leg.from_user}")

    return await propose_chain(conn, legs, auto_accept_from_user=user_uid)


async def accept_chain(conn, chain_id: str, user_uid: str) -> dict:
    """
    The user (a GIVER) accepts their leg. When every leg is accepted, the chain
    flips to 'accepted'.
    """
    declined = []
    async with conn.transaction():
        await _assert_status(conn, chain_id, "pending")

        result = await conn.execute(
            """
            UPDATE swap_legs SET accepted = TRUE, accepted_at = NOW()
            WHERE chain_id = $1 AND from_user = $2 AND accepted = FALSE
            """,
            chain_id,
            user_uid,
        )
        if result == "UPDATE 0":
            raise PermissionError("You are not a giver in this swap, or already accepted")

        if await _all_legs(conn, chain_id, "accepted"):
            legs = await conn.fetch("SELECT listing_id, category FROM swap_legs WHERE chain_id = $1", chain_id)
            # Lock the listing rows, so two requests for the same item can't both be accepted
            # at the same moment: the second waits here, then sees the item is promised.
            for leg in legs:
                if leg["category"] not in LISTING_CATEGORIES:
                    raise ValueError(f"Unknown category on leg: {leg['category']}")
                await conn.execute(
                    f"SELECT 1 FROM {leg['category']} WHERE listing_id = $1 FOR UPDATE", leg["listing_id"]
                )
            listing_ids = [str(leg["listing_id"]) for leg in legs]
            await _assert_listings_available(
                conn, [SwapEdge("", "", str(leg["listing_id"]), leg["category"]) for leg in legs]
            )
            if await listings_already_in_active_chain(conn, listing_ids):
                raise ValueError("This item has already been promised to someone else")

            await conn.execute(
                "UPDATE swap_chains SET status = 'accepted', updated_at = NOW() WHERE chain_id = $1",
                chain_id,
            )
            declined = await conn.fetch(
                """
                UPDATE swap_chains
                SET status = 'cancelled', cancelled_at = NOW(), cancel_reason = $2, updated_at = NOW()
                WHERE status = 'pending' AND chain_id <> $1 AND chain_id IN (
                    SELECT chain_id FROM swap_legs WHERE listing_id = ANY($3::uuid[])
                )
                RETURNING chain_id
                """,
                chain_id,
                DECLINED_BECAUSE_TAKEN,
                listing_ids,
            )
            logger.info(f"Chain {chain_id} fully accepted; declined {len(declined)} other request(s)")

    # This swap and the requests declined because of it: their chats show the new status
    await update_chat_status(conn, [chain_id, *(row["chain_id"] for row in declined)])
    return await _chain_detail(conn, chain_id)


async def confirm_receipt(conn, chain_id: str, user_uid: str) -> dict:
    """
    The user (a RECEIVER) confirms they got their item. When every receiver has
    confirmed, the chain completes and each item gets its after-swap status.
    """
    async with conn.transaction():
        await _assert_status(conn, chain_id, "accepted")

        result = await conn.execute(
            """
            UPDATE swap_legs SET received = TRUE, received_at = NOW()
            WHERE chain_id = $1 AND to_user = $2 AND received = FALSE
            """,
            chain_id,
            user_uid,
        )
        if result == "UPDATE 0":
            raise PermissionError("You are not a receiver in this swap, or already confirmed")

        if await _all_legs(conn, chain_id, "received"):
            await conn.execute(
                "UPDATE swap_chains SET status = 'completed', completed_at = NOW(), updated_at = NOW() WHERE chain_id = $1",
                chain_id,
            )
            await _mark_listings_after_completion(conn, chain_id)
            logger.info(f"Chain {chain_id} completed")

    await update_chat_status(conn, [chain_id])
    return await _chain_detail(conn, chain_id)


async def cancel_chain(conn, chain_id: str, user_uid: str) -> dict:
    """Any participant cancels/declines a chain that hasn't completed yet."""
    async with conn.transaction():
        chain = await conn.fetchrow("SELECT status FROM swap_chains WHERE chain_id = $1", chain_id)
        if not chain:
            raise LookupError("Swap not found")
        if chain["status"] in ("completed", "cancelled"):
            raise ValueError(f"Cannot cancel a {chain['status']} swap")
        if not await _is_participant(conn, chain_id, user_uid):
            raise PermissionError("You are not a participant in this swap")

        await conn.execute(
            """
            UPDATE swap_chains
            SET status = 'cancelled', cancelled_at = NOW(), cancelled_by = $2, updated_at = NOW()
            WHERE chain_id = $1
            """,
            chain_id,
            user_uid,
        )
        logger.info(f"Chain {chain_id} cancelled by {user_uid}")

    await update_chat_status(conn, [chain_id])
    return await _chain_detail(conn, chain_id)


async def get_user_chains(conn, user_uid: str, status: str | None = None) -> list[dict]:
    """All chains the user participates in (as giver or receiver), newest first."""
    query = """
        SELECT DISTINCT c.chain_id
        FROM swap_chains c
        JOIN swap_legs l ON l.chain_id = c.chain_id
        WHERE (l.from_user = $1 OR l.to_user = $1)
    """
    params = [user_uid]
    if status:
        query += " AND c.status = $2"
        params.append(status)

    rows = await conn.fetch(query, *params)
    chains = [await _chain_detail(conn, r["chain_id"]) for r in rows]
    chains.sort(key=lambda c: c["created_at"], reverse=True)
    return chains


async def get_chain(conn, chain_id: str, user_uid: str) -> dict:
    """One chain's detail, only if the user participates in it."""
    if not await _is_participant(conn, chain_id, user_uid):
        raise PermissionError("You are not a participant in this swap")
    return await _chain_detail(conn, chain_id)


# --- internals ---------------------------------------------------------------

def status_after_completion(category: str, leg_count: int, exchange_mode: str | None) -> str:
    """
    What a listing becomes when its swap completes. The owner never changes.
      homes, caravans      published  (the swap was a stay or a trip, so it's offered again)
      a lent book          lent       (comes back; the owner marks it as returned)
      a gift (1-leg chain) given
      anything else        swapped
    """
    if category in TEMPORARY_SWAP_CATEGORIES:
        return "published"
    if category == "books" and exchange_mode == "loan":
        return "lent"
    if leg_count == 1:
        return "given"
    return "swapped"


async def _mark_listings_after_completion(conn, chain_id: str) -> None:
    """Give every listing of a completed chain its after-swap status and a link to the swap."""
    legs = await conn.fetch("SELECT listing_id, category FROM swap_legs WHERE chain_id = $1", chain_id)
    for leg in legs:
        category = leg["category"]
        if category not in LISTING_CATEGORIES:
            raise ValueError(f"Unknown category on leg: {category}")
        # category is validated against the allowlist, safe to interpolate as a table name
        exchange_mode = (
            await conn.fetchval("SELECT exchange_mode FROM books WHERE listing_id = $1", leg["listing_id"])
            if category == "books" else None
        )
        status = status_after_completion(category, len(legs), exchange_mode)
        await conn.execute(
            f"UPDATE {category} SET status = $1, swap_chain_id = $2, updated_at = NOW() WHERE listing_id = $3",
            status,
            chain_id,
            leg["listing_id"],
        )
        # The title as it was when the item changed hands
        await conn.execute(
            f"""
            UPDATE swap_legs SET listing_title = COALESCE(
                (SELECT title FROM {category} WHERE listing_id = $2), listing_title)
            WHERE chain_id = $1 AND listing_id = $2
            """,
            chain_id,
            leg["listing_id"],
        )


async def _all_legs(conn, chain_id: str, flag: str) -> bool:
    """True if every leg of the chain has the given boolean flag set (accepted/received)."""
    remaining = await conn.fetchval(
        f"SELECT COUNT(*) FROM swap_legs WHERE chain_id = $1 AND {flag} = FALSE",
        chain_id,
    )
    return remaining == 0


async def _is_participant(conn, chain_id: str, user_uid: str) -> bool:
    found = await conn.fetchval(
        "SELECT 1 FROM swap_legs WHERE chain_id = $1 AND (from_user = $2 OR to_user = $2) LIMIT 1",
        chain_id,
        user_uid,
    )
    return found is not None


async def _assert_status(conn, chain_id: str, expected: str) -> None:
    status = await conn.fetchval("SELECT status FROM swap_chains WHERE chain_id = $1", chain_id)
    if status is None:
        raise LookupError("Swap not found")
    if status != expected:
        raise ValueError(f"Swap must be '{expected}' for this action (currently '{status}')")


async def _chain_detail(conn, chain_id: str) -> dict:
    """Assemble a chain + its legs into a serialisable dict."""
    chain = await conn.fetchrow(
        """
        SELECT chain_id, status, conversation_id, created_at, updated_at, completed_at, cancelled_at, cancelled_by,
               cancel_reason
        FROM swap_chains WHERE chain_id = $1
        """,
        chain_id,
    )
    legs = await conn.fetch(
        """
        SELECT leg_id, from_user, to_user, listing_id, category, listing_title,
               accepted, accepted_at, received, received_at
        FROM swap_legs WHERE chain_id = $1 ORDER BY created_at
        """,
        chain_id,
    )

    def iso(v):
        return v.isoformat() if v else None

    # What the swaps page shows: each person's first name and each item's title and cover photo
    people = await _first_names(conn, {u for leg in legs for u in (leg["from_user"], leg["to_user"])})
    items = {
        leg["leg_id"]: await _item_summary(conn, leg["category"], leg["listing_id"], leg["listing_title"])
        for leg in legs
    }

    return {
        "chain_id": str(chain["chain_id"]),
        "status": chain["status"],
        "conversation_id": chain["conversation_id"],
        "created_at": iso(chain["created_at"]),
        "updated_at": iso(chain["updated_at"]),
        "completed_at": iso(chain["completed_at"]),
        "cancelled_at": iso(chain["cancelled_at"]),
        "cancelled_by": chain["cancelled_by"],
        # why it was cancelled, for example "The item went to someone else"
        "cancel_reason": chain["cancel_reason"],
        # a gift: one item handed over, nothing back
        "is_gift": len(legs) == 1,
        "legs": [
            {
                "leg_id": str(leg["leg_id"]),
                "from_user": leg["from_user"],
                "to_user": leg["to_user"],
                "listing_id": str(leg["listing_id"]),
                "category": leg["category"],
                "accepted": leg["accepted"],
                "accepted_at": iso(leg["accepted_at"]),
                "received": leg["received"],
                "received_at": iso(leg["received_at"]),
                # first names only; None (and *_deleted true) when that account was deleted
                "from_name": people.get(leg["from_user"]),
                "to_name": people.get(leg["to_user"]),
                "from_deleted": leg["from_user"] not in people,
                "to_deleted": leg["to_user"] not in people,
                # None when the listing no longer exists (for example its owner deleted their account)
                "listing_title": items[leg["leg_id"]]["title"],
                "listing_image": items[leg["leg_id"]]["image"],
            }
            for leg in legs
        ],
    }


async def _first_names(conn, uids: set[str]) -> dict[str, str | None]:
    """First name of each open account. Deleted or missing accounts are left out."""
    rows = await conn.fetch(
        "SELECT owner_firebase_uid, name FROM users WHERE owner_firebase_uid = ANY($1::text[]) AND deleted_at IS NULL",
        list(uids),
    )
    return {r["owner_firebase_uid"]: first_name_only(r["name"]) for r in rows}


async def _item_summary(conn, category: str, listing_id, saved_title: str | None = None) -> dict:
    """A listing's title and cover photo URL. Once the listing is deleted: the title saved on the
    swap, and no photo (the photos were deleted with the listing)."""
    if category not in LISTING_CATEGORIES:
        return {"title": saved_title, "image": None}
    # category is checked against the allowlist above, so it's safe as a table name
    title = await conn.fetchval(f"SELECT title FROM {category} WHERE listing_id = $1", listing_id)
    cover = await conn.fetchval(
        "SELECT public_url FROM images WHERE listing_id = $1 ORDER BY is_hero DESC, sort_order, created_at LIMIT 1",
        listing_id,
    )
    return {"title": title or saved_title, "image": build_cdn_image_url(cover, category) if cover else None}
