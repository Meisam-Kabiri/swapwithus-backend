"""listing search

Revision ID: e1f2a3b4c5d6
Revises: d0e1f2a3b4c5
Create Date: 2026-12-12 00:00:00.000000

One search box over books, clothes, caravans and others (not homes, which are not in the
first version). Postgres keeps two extra columns per listing up to date by itself:
- search_vector: the root words of the title, the details (brand, fit, author...) and the
  description, for word search ("oversized" also finds "oversized hoodies")
- search_text: the title and details in lower case, for typo-tolerant search with pg_trgm
  ("oversised" still finds "oversized")
Both have an index, so a search is a lookup instead of reading every listing.
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'e1f2a3b4c5d6'
down_revision: Union[str, Sequence[str], None] = 'd0e1f2a3b4c5'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# The details searched for each table, besides the title and description. Codes such as
# 'music_instruments' are searchable as words. Arrays go through search_array_text.
DETAILS = {
    "clothes": ["clothing_category", "brand", "color", "material", "fit", "size", "gender", "season", "city"],
    "books": ["author", "format", "search_array_text(genre_tags)", "city"],
    "caravans": ["vehicle_type", "make", "model", "search_array_text(amenities)", "city"],
    "others": ["item_type", "brand", "model", "city"],
}


def _joined(columns: list[str]) -> str:
    """The columns as one text, with underscores as spaces. Only immutable functions, as
    generated columns require."""
    parts = [f"replace(coalesce({c}, ''), '_', ' ')" for c in columns]
    return " || ' ' || ".join(parts)


def search_sql() -> str:
    """The SQL that adds search to the four tables (also used by database_schemas_manual)."""
    statements = [
        "CREATE EXTENSION IF NOT EXISTS pg_trgm;",
        # array_to_string is not marked immutable, so generated columns can't use it directly
        """
        CREATE OR REPLACE FUNCTION search_array_text(values_ text[]) RETURNS text
        LANGUAGE sql IMMUTABLE PARALLEL SAFE
        AS $$ SELECT coalesce(array_to_string(values_, ' '), '') $$;
        """,
    ]
    for table, details in DETAILS.items():
        details_sql = _joined(details)
        statements.append(f"""
        ALTER TABLE {table}
            ADD COLUMN IF NOT EXISTS search_text TEXT GENERATED ALWAYS AS (
                lower(coalesce(title, '') || ' ' || {details_sql})
            ) STORED,
            ADD COLUMN IF NOT EXISTS search_vector TSVECTOR GENERATED ALWAYS AS (
                setweight(to_tsvector('english', coalesce(title, '')), 'A') ||
                setweight(to_tsvector('english', {details_sql}), 'B') ||
                setweight(to_tsvector('english', coalesce(description, '')), 'C')
            ) STORED;
        CREATE INDEX IF NOT EXISTS idx_{table}_search_vector ON {table} USING GIN (search_vector);
        CREATE INDEX IF NOT EXISTS idx_{table}_search_text ON {table} USING GIN (search_text gin_trgm_ops);
        """)
    return "\n".join(statements)


def upgrade() -> None:
    op.execute(search_sql())


def downgrade() -> None:
    for table in DETAILS:
        op.execute(f"""
            DROP INDEX IF EXISTS idx_{table}_search_text;
            DROP INDEX IF EXISTS idx_{table}_search_vector;
            ALTER TABLE {table} DROP COLUMN IF EXISTS search_vector, DROP COLUMN IF EXISTS search_text;
        """)
    op.execute("DROP FUNCTION IF EXISTS search_array_text(text[]);")
    op.execute("DROP EXTENSION IF EXISTS pg_trgm;")
