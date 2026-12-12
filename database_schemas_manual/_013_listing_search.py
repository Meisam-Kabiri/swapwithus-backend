import asyncio
import importlib.util
from pathlib import Path

from app.database.connection import get_db_connection

_MIGRATION = Path(__file__).resolve().parent.parent / "alembic" / "versions" / "e1f2a3b4c5d6_listing_search.py"


def listing_search_sql():
    """Return SQL that adds search columns and indexes to books, clothes, caravans and others.

    Read from migration e1f2a3b4c5d6 itself, so the two can't drift apart. Run it after the
    four tables exist."""
    spec = importlib.util.spec_from_file_location("listing_search_migration", _MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.search_sql()


def main():
    """Main function to add search to the listing tables."""

    async def run():
        conn = await get_db_connection()
        try:
            await conn.execute(listing_search_sql())
            print("✅ Listing search added successfully.")
        except Exception as e:
            print(f"❌ Failed to add listing search: {e}")
        finally:
            await conn.close()

    asyncio.run(run())


if __name__ == "__main__":
    main()
