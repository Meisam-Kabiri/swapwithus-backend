"""
The status shown at the top of a swap's chat ("PENDING", "ACCEPTED", ...).

The inbox reads chats straight from Firestore, and each chat keeps a copy of its swap's status there.
The swap in Postgres is the real one: after anything changes a swap (accept, decline, cancel,
completion, a ban, a deleted account, an admin action), call update_chat_status with the swaps
that changed, so their chats show the same status. Call it after the database transaction has
committed, never inside it.
"""
import asyncio
import logging

from firebase_admin import firestore

logger = logging.getLogger(__name__)


def _write_status(conversation_id: str, status: str) -> None:
    # Asked for here, not when this file loads: this file loads before Firebase is set up
    chats = firestore.client(database_id="firestore-messages-databases").collection("conversations")
    chats.document(conversation_id).update({"status": status}, timeout=10)


async def update_chat_status(conn, chain_ids) -> None:
    """Copy each swap's current status onto its chat. Swaps without a chat are skipped.

    A chat that can't be updated (deleted, Firestore down) is logged and skipped: the swap itself
    has already changed, and that's what matters.
    """
    ids = [str(chain_id) for chain_id in chain_ids or []]
    if not ids:
        return
    rows = await conn.fetch(
        "SELECT conversation_id, status FROM swap_chains WHERE chain_id = ANY($1::uuid[]) AND conversation_id IS NOT NULL",
        ids,
    )
    for row in rows:
        try:
            await asyncio.to_thread(_write_status, row["conversation_id"], row["status"])
        except Exception as e:
            logger.warning(
                f"Chat {row['conversation_id']} not updated to '{row['status']}': {type(e).__name__}: {e}"
            )
