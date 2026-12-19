"""Guard: every table that holds a user's data is in the export, and deleting a user can't be blocked.

The export (app/services/account_data.py) lists its tables by hand. If someone adds a table that
points at users (for example notifications.user_uid) and forgets the export, these tests fail
and say which table to add.
"""

import re

from app.constants import LISTING_CATEGORIES
from app.services.account_data import EXPORT_QUERIES

# Every foreign key that points at users, with its delete rule
LINKS_TO_USERS_SQL = """
    SELECT c.conrelid::regclass::text AS table_name, a.attname AS column_name, c.confdeltype::text AS on_delete
    FROM pg_constraint c
    JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
    WHERE c.contype = 'f' AND c.confrelid = 'users'::regclass
    ORDER BY 1, 2
"""
# confdeltype: c = CASCADE, n = SET NULL, d = SET DEFAULT, a = NO ACTION, r = RESTRICT
BLOCKING_RULES = {"a", "r"}


def _exported_tables() -> set[str]:
    tables = set(LISTING_CATEGORIES) | {"users"}
    for query in EXPORT_QUERIES.values():
        tables |= set(re.findall(r"\b(?:FROM|JOIN)\s+(\w+)", query, re.IGNORECASE))
    return tables


async def _problems(conn) -> tuple[list[str], list[str]]:
    links = await conn.fetch(LINKS_TO_USERS_SQL)
    exported = _exported_tables()
    missing = sorted({r["table_name"] for r in links} - exported)
    blocking = [f"{r['table_name']}.{r['column_name']}" for r in links if r["on_delete"] in BLOCKING_RULES]
    return missing, blocking


async def test_every_table_linked_to_users_is_exported_and_never_blocks_deletion(create_db_pool):
    async with create_db_pool.acquire() as conn:
        assert await conn.fetch(LINKS_TO_USERS_SQL), "found no links to users: the check itself is broken"
        missing, blocking = await _problems(conn)

    assert missing == [], f"Add these tables to EXPORT_QUERIES in app/services/account_data.py: {missing}"
    assert blocking == [], f"These links to users need ON DELETE CASCADE or SET NULL: {blocking}"


async def test_the_guard_catches_a_new_forgotten_table(create_db_pool):
    async with create_db_pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE guard_test_notes (
                id SERIAL PRIMARY KEY,
                user_uid VARCHAR(128) REFERENCES users(owner_firebase_uid)
            )
        """)
        try:
            missing, blocking = await _problems(conn)
        finally:
            await conn.execute("DROP TABLE guard_test_notes")

    assert missing == ["guard_test_notes"]
    assert blocking == ["guard_test_notes.user_uid"]  # no ON DELETE rule = blocks deleting the user
