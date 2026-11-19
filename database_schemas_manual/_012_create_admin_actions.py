import asyncio

from app.database.connection import get_db_connection


def create_admin_actions_table_sql():
    """Return SQL to create the admin audit log (kept in sync with migration d0e1f2a3b4c5)."""

    return """
    CREATE TABLE IF NOT EXISTS admin_actions (
        id           BIGSERIAL PRIMARY KEY,
        -- kept even if the admin's account is deleted later
        admin_uid    VARCHAR(128) NOT NULL,
        action       VARCHAR(40)  NOT NULL,
        target_type  VARCHAR(20)  NOT NULL CHECK (target_type IN ('user', 'listing', 'report', 'swap')),
        target_id    VARCHAR(128) NOT NULL,
        reason       TEXT,
        details      JSONB NOT NULL DEFAULT '{}',
        created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_admin_actions_created ON admin_actions(created_at DESC);
    CREATE INDEX IF NOT EXISTS idx_admin_actions_target ON admin_actions(target_type, target_id);
    """


def main():
    """Main function to create the 'admin_actions' table."""

    async def run():
        conn = await get_db_connection()
        try:
            await conn.execute(create_admin_actions_table_sql())
            print("✅ 'admin_actions' table created successfully.")
        except Exception as e:
            print(f"❌ Failed to create 'admin_actions' table: {e}")
        finally:
            await conn.close()

    asyncio.run(run())


if __name__ == "__main__":
    main()
