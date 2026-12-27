"""The 1 euro bank account name check (see app/services/bank_check.py)."""

import logging
import os

import asyncpg  # type: ignore
from fastapi import APIRouter, Depends, Form, HTTPException, Request

from app.database.connection import get_db_conn
from app.middleware.auth import extract_firebase_user_uid, require_verified_email
from app.middleware.rate_limit import limiter
from app.services import bank_check

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/bank-check", tags=["bank-check"])

SITE_URL = os.getenv("SITE_URL", "https://www.swapwithus.com")


async def _latest(conn, uid: str):
    return await conn.fetchrow(
        "SELECT payment_id, status, payer_name FROM bank_checks WHERE user_uid = $1"
        " ORDER BY created_at DESC LIMIT 1",
        uid,
    )


async def _status(conn, uid: str, latest) -> str:
    """none, open, review, failed or passed. An old pass doesn't count once the name was changed."""
    if await conn.fetchval("SELECT is_banking_verified FROM users WHERE owner_firebase_uid = $1", uid):
        return "passed"
    return latest["status"] if latest and latest["status"] != "passed" else "none"


@router.get("")
@limiter.limit("60/minute")
async def get_my_bank_check(
    request: Request,
    uid: str = Depends(extract_firebase_user_uid),
    conn: asyncpg.Connection = Depends(get_db_conn),
):
    """My check. Also asks Mollie about an unfinished payment, for when the member comes back
    from their bank before Mollie has called the webhook."""
    latest = await _latest(conn, uid)
    if latest and latest["status"] == "open":
        try:
            await bank_check.update_from_mollie(conn, latest["payment_id"])
        except bank_check.MollieError as e:
            logger.warning("Bank check status not updated: %s", e)
        latest = await _latest(conn, uid)
    return {
        "available": await bank_check.is_available(conn, uid),
        "status": await _status(conn, uid, latest),
        "payerName": latest["payer_name"] if latest else None,  # what the member's own bank sent
    }


@router.post("", dependencies=[Depends(require_verified_email)])
@limiter.limit("5/hour")
async def start_bank_check(
    request: Request,
    uid: str = Depends(extract_firebase_user_uid),
    conn: asyncpg.Connection = Depends(get_db_conn),
):
    """Create the 1 euro payment. Answers with Mollie's page to send the member to."""
    if not await bank_check.is_available(conn, uid):
        raise HTTPException(status_code=404, detail="The bank check isn't open yet")
    status = await _status(conn, uid, await _latest(conn, uid))
    if status == "passed":
        raise HTTPException(status_code=409, detail="Your bank account name is already checked")
    if status == "review":
        raise HTTPException(status_code=409, detail="We're already looking at your payment")

    # Mollie refuses a webhook it can't reach; locally the member coming back updates the status
    host = request.url.hostname
    webhook = None if host in ("localhost", "127.0.0.1") else f"https://{host}/api/bank-check/webhook"
    try:
        payment = await bank_check.create_payment(f"{SITE_URL}/profile?tab=settings", webhook)
    except bank_check.MollieError as e:
        logger.error("Bank check payment not created: %s", e)
        raise HTTPException(status_code=502, detail="The payment couldn't be started. Please try again.")
    await conn.execute(
        "INSERT INTO bank_checks (payment_id, user_uid) VALUES ($1, $2)", payment["id"], uid
    )
    return {"checkoutUrl": payment["_links"]["checkout"]["href"]}


@router.post("/webhook")
@limiter.limit("300/minute")
async def mollie_webhook(
    request: Request,
    id: str = Form(..., max_length=64),
    conn: asyncpg.Connection = Depends(get_db_conn),
):
    """Mollie calls this when a payment changes, with only its id. Anyone can call it, so the
    result always comes from Mollie itself. An error answer makes Mollie try again later."""
    try:
        await bank_check.update_from_mollie(conn, id)
    except bank_check.MollieError as e:
        logger.warning("Bank check webhook: %s", e)
        raise HTTPException(status_code=503, detail="Try again later")
    return {"ok": True}
