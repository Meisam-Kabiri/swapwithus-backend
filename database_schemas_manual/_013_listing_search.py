import asyncio
import importlib.util
from pathlib import Path

from app.database.connection import get_db_connection

# The newest migration that shapes search: b4c5d6e7f8a9 (search also by country name).
# e1f2a3b4c5d6 first added search; b4c5d6e7f8a9 rebuilt it with the country name.
_MIGRATION = Path(__file__).resolve().parent.parent / "alembic" / "versions" / "b4c5d6e7f8a9_search_by_country_name.py"


def listing_search_sql():
    """Return SQL that adds country_name to every listing table, and the search columns and
    indexes to books, clothes, caravans and others.

    Read from migration b4c5d6e7f8a9 itself, so the two can't drift apart. Run it after the
    listing tables exist."""
    spec = importlib.util.spec_from_file_location("listing_search_migration", _MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    search_extension = (
        "CREATE EXTENSION IF NOT EXISTS pg_trgm;\n"
        "CREATE OR REPLACE FUNCTION search_array_text(values_ text[]) RETURNS text\n"
        "LANGUAGE sql IMMUTABLE PARALLEL SAFE\n"
        "AS $$ SELECT coalesce(array_to_string(values_, ' '), '') $$;\n"
    )
    return search_extension + module.country_name_sql() + module.search_sql()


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
