#!/usr/bin/env python3
"""
One-time local seed script for manual frontend testing.

Creates NUM_USERS real Firebase Auth Emulator accounts (so you can actually log
in through the frontend) plus matching `users` rows, then LISTINGS_PER_CATEGORY listings
per user in every open category (LIVE_CATEGORIES: books, clothes, others) with
category-appropriate fake data and hotlinked picsum.photos placeholder photos.
For items, each user's last listing per category is free ("Pass It On").

Requires:
- Local Docker Postgres running (docker compose up -d) with migrations applied
- Firebase Auth Emulator running and reachable at FIREBASE_AUTH_EMULATOR_HOST
  e.g. `firebase emulators:start --only auth,firestore --project test-project`

Usage: python scripts/seed_fake_data.py
(Normally invoked via scripts/seed-local.sh, which sets up the env vars first.)
"""

import asyncio
import os
import random
import sys

import aiohttp

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from app.database.connection import create_asyncpg_pool  # noqa: E402
from test.factories import add_listing, add_user, fake  # noqa: E402
from app.constants import LIVE_CATEGORIES, OFFER_TYPE_CATEGORIES  # noqa: E402
from app.services.places import _query  # noqa: E402

FIREBASE_AUTH_EMULATOR_HOST = os.environ.get("FIREBASE_AUTH_EMULATOR_HOST", "localhost:9099")
SIGNUP_URL = (
    f"http://{FIREBASE_AUTH_EMULATOR_HOST}/identitytoolkit.googleapis.com/v1/accounts:signUp"
    "?key=fake-api-key"
)

SEED_EMAIL_DOMAIN = "fakeswap.test"
SEED_PASSWORD = "Password123!"
NUM_USERS = 100
# Every user gets this many listings in every open category. For items (not homes: homes can't be
# free), the last one is offered for free ("Pass It On").
LISTINGS_PER_CATEGORY = 3

# Only open categories, so local testing looks like the site (homes and caravans aren't open yet)
CATEGORIES = LIVE_CATEGORIES

# Curated real-world data so listings actually look like what they claim to be.
BOOKS = [
    ("1984", "George Orwell"),
    ("To Kill a Mockingbird", "Harper Lee"),
    ("The Great Gatsby", "F. Scott Fitzgerald"),
    ("Pride and Prejudice", "Jane Austen"),
    ("The Hobbit", "J.R.R. Tolkien"),
    ("Brave New World", "Aldous Huxley"),
    ("Fahrenheit 451", "Ray Bradbury"),
    ("The Catcher in the Rye", "J.D. Salinger"),
    ("Crime and Punishment", "Fyodor Dostoevsky"),
    ("One Hundred Years of Solitude", "Gabriel Garcia Marquez"),
    ("The Lord of the Rings", "J.R.R. Tolkien"),
    ("Moby-Dick", "Herman Melville"),
    ("War and Peace", "Leo Tolstoy"),
    ("The Alchemist", "Paulo Coelho"),
    ("Animal Farm", "George Orwell"),
    ("Jane Eyre", "Charlotte Bronte"),
    ("Wuthering Heights", "Emily Bronte"),
    ("The Picture of Dorian Gray", "Oscar Wilde"),
    ("Dune", "Frank Herbert"),
    ("The Kite Runner", "Khaled Hosseini"),
]

CARAVANS = [
    ("Swift", "Sprite"),
    ("Bailey", "Unicorn"),
    ("Hymer", "B-Class"),
    ("Adria", "Twin"),
    ("Elddis", "Avante"),
    ("Coachman", "Pastiche"),
    ("Lunar", "Clubman"),
    ("Knaus", "Sport"),
    ("Burstner", "Ixeo"),
    ("Compass", "Camino"),
    ("Auto-Trail", "Tribute"),
    ("Fiat", "Ducato Motorhome"),
]

# "Other" items: (title, item_type, brand or None)
OTHER_ITEMS = [
    ("Bosch cordless drill", "tools_diy", "Bosch"),
    ("Acoustic guitar", "music_instruments", "Yamaha"),
    ("Kids' bike, 16 inch", "sports_outdoors", "Decathlon"),
    ("IKEA floor lamp", "furniture", "IKEA"),
    ("Board game collection", "toys_games", None),
    ("Espresso machine", "kitchen_home", "DeLonghi"),
    ("Baby stroller", "baby_kids", "Bugaboo"),
    ("Garden tools set", "garden", "Fiskars"),
    ("Watercolour paint set", "art_crafts", "Winsor & Newton"),
    ("Bluetooth speaker", "electronics", "JBL"),
    ("Camping tent for 4", "sports_outdoors", "Coleman"),
    ("Office chair", "furniture", None),
]

CLOTHING_BRANDS = [
    "Zara", "H&M", "Levi's", "Uniqlo", "Nike", "Adidas",
    "Mango", "Gap", "Ralph Lauren", "Tommy Hilfiger", "Calvin Klein", "Patagonia",
]


def placeholder_image_url(seed: int) -> str:
    # picsum.photos: random photos, the same one for the same seed.
    # (loremflickr.com, used before, had category photos but its image service went down.)
    return f"https://picsum.photos/seed/{seed}/640/480"


async def create_emulator_user(session: aiohttp.ClientSession, email: str, password: str) -> str:
    async with session.post(
        SIGNUP_URL,
        # Emulator admin access, so the email starts confirmed: swap requests need that
        headers={"Authorization": "Bearer owner"},
        json={"email": email, "password": password, "emailVerified": True},
    ) as resp:
        if resp.status != 200:
            text = await resp.text()
            raise RuntimeError(f"Failed to create emulator user {email}: {resp.status} {text}")
        data = await resp.json()
        return data["localId"]


async def seed_images(pool, owner_uid: str, listing_id: str, category: str, count: int) -> None:
    for i in range(count):
        url = placeholder_image_url(hash(f"{listing_id}_{i}") % 100_000)
        await pool.execute(
            """
            INSERT INTO images (
                owner_firebase_uid, listing_id, category,
                public_url, cdn_url, tag, caption, sort_order, is_hero
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
            ON CONFLICT (listing_id, public_url) DO NOTHING
            """,
            owner_uid, listing_id, category, url, url,
            fake.word(), fake.sentence(nb_words=5), i, i == 0,
        )


def seed_place() -> dict:
    """A real place as the API saves it: a country code and one of its 30 biggest cities."""
    (code,) = random.choice(_query("SELECT DISTINCT country FROM cities", ()))
    biggest = _query(
        "SELECT name FROM cities WHERE country = ? AND is_main = 1 ORDER BY population DESC LIMIT 30", (code,)
    )
    return {"country": code, "city": random.choice(biggest)[0]}


def listing_overrides(category: str) -> dict:
    if category == "books":
        title, author = random.choice(BOOKS)
        return {
            "title": title,
            "author": author,
            **seed_place(),
        }
    if category == "caravans":
        make, model = random.choice(CARAVANS)
        return {
            "title": f"{make} {model}",
            "make": make,
            "model": model,
            # Realistic length. A random tiny value (e.g. 0.00001) is rounded to 0.0 by the
            # database, which then rejects it (it must be more than 0)
            "length_meters": round(random.uniform(4.0, 9.0), 1),
            **seed_place(),
        }
    if category == "clothes":
        brand = random.choice(CLOTHING_BRANDS)
        return {
            "title": f"{brand} {fake.word()}",
            "brand": brand,
            **seed_place(),
        }
    if category == "others":
        title, item_type, brand = random.choice(OTHER_ITEMS)
        return {
            "title": title,
            "item_type": item_type,
            "brand": brand,
            "item_size": random.choice(["fits_in_hand", "fits_in_bag", "fits_in_car", "needs_a_van"]),
            **seed_place(),
        }
    # homes
    return {
        **seed_place(),
    }


def offer_type_for(category: str, user_index: int, listing_index: int) -> str | None:
    """
    Items: the last listing of each category is free (Pass It On); every third user offers
    their second one as "swap or free", the rest are swaps. Homes have no offer_type.
    Caravans are never given away, so their "free" one is "swap or free" (books given away are
    made permanent by add_listing).
    """
    if category not in OFFER_TYPE_CATEGORIES:
        return None
    if listing_index == LISTINGS_PER_CATEGORY - 1:
        return "swap_or_free" if category == "caravans" else "free"
    if listing_index == 1 and user_index % 3 == 0:
        return "swap_or_free"
    return "swap"


async def main() -> None:
    print("Connecting to local Postgres...")
    pool = await create_asyncpg_pool()

    already_seeded = await pool.fetchval(
        f"SELECT COUNT(*) FROM users WHERE email LIKE 'seed_user_%@{SEED_EMAIL_DOMAIN}'"
    )
    if already_seeded:
        print(
            f"Found {already_seeded} existing seed users — this script is meant to run once."
        )
        print("Aborting to avoid duplicates. Clear seed data manually first if you want to reseed.")
        await pool.close()
        return

    print(f"Creating {NUM_USERS} users in Firebase Auth Emulator ({FIREBASE_AUTH_EMULATOR_HOST}) + Postgres...")
    user_uids = []
    async with aiohttp.ClientSession() as session:
        for i in range(NUM_USERS):
            email = f"seed_user_{i:03d}@{SEED_EMAIL_DOMAIN}"
            uid = await create_emulator_user(session, email, SEED_PASSWORD)
            await add_user(pool, uid=uid, email=email, name=fake.name())
            user_uids.append(uid)
            if (i + 1) % 20 == 0:
                print(f"  {i + 1}/{NUM_USERS} users created")

    total = NUM_USERS * len(CATEGORIES) * LISTINGS_PER_CATEGORY
    print(f"Seeding {total} listings: {LISTINGS_PER_CATEGORY} per user in each of {', '.join(CATEGORIES)}...")
    counts: dict[str, int] = {}
    for user_index, owner_uid in enumerate(user_uids):
        for category in CATEGORIES:
            for listing_index in range(LISTINGS_PER_CATEGORY):
                fields = {**listing_overrides(category), "status": "published"}
                offer_type = offer_type_for(category, user_index, listing_index)
                if offer_type:
                    fields["offer_type"] = offer_type
                    counts[offer_type] = counts.get(offer_type, 0) + 1
                listing_id = await add_listing(pool, owner_uid, category, num_images=0, **fields)
                await seed_images(pool, owner_uid, listing_id, category, count=random.randint(2, 4))
        if (user_index + 1) % 20 == 0:
            print(f"  listings for {user_index + 1}/{NUM_USERS} users seeded")
    print(f"  items by offer type: {counts} (homes are always swaps)")

    await pool.close()

    print("\nDone.")
    print(f"Sign in to the frontend with any of seed_user_000..{NUM_USERS - 1:03d}@{SEED_EMAIL_DOMAIN}")
    print(f"Password for all seed users: {SEED_PASSWORD}")


if __name__ == "__main__":
    asyncio.run(main())
