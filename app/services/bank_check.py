"""
Bank account name check: a member pays 1 euro from their own bank through Mollie (Pay by Bank),
and gets a badge if the payer's name matches their profile name.

It shows that someone who can use that bank account paid, not a full identity check. The badge is
never given without a payer name and account from Mollie; anything unclear goes to an admin.

Settings (server environment):
  MOLLIE_API_KEY   secret. Without it the check is off for everyone
  BANK_CHECK_OPEN  "true" opens it to all members. Until then only admins can use it, to try it live
"""

import hashlib
import logging
import os
import re
import unicodedata

import aiohttp

logger = logging.getLogger(__name__)

MOLLIE_URL = "https://api.mollie.com/v2/payments"
AMOUNT = "1.00"


class MollieError(Exception):
    pass


def is_open_to_all() -> bool:
    return bool(os.getenv("MOLLIE_API_KEY")) and os.getenv("BANK_CHECK_OPEN", "").lower() == "true"


async def is_available(conn, uid: str) -> bool:
    if not os.getenv("MOLLIE_API_KEY"):
        return False
    return is_open_to_all() or bool(
        await conn.fetchval("SELECT is_admin FROM users WHERE owner_firebase_uid = $1", uid)
    )


async def _mollie(method: str, url: str, **kwargs) -> dict:
    headers = {"Authorization": f"Bearer {os.getenv('MOLLIE_API_KEY')}"}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            async with session.request(method, url, headers=headers, **kwargs) as response:
                data = await response.json()
                if response.status >= 400:
                    raise MollieError(f"Mollie answered {response.status}: {data.get('detail')}")
                return data
    except (aiohttp.ClientError, TimeoutError, ValueError) as e:
        raise MollieError(f"Mollie can't be reached: {type(e).__name__}") from e


async def create_payment(redirect_url: str, webhook_url: str | None) -> dict:
    payment = {
        "amount": {"currency": "EUR", "value": AMOUNT},
        "description": "SwapWithUs bank account name check",
        "method": "paybybank",
        "redirectUrl": redirect_url,
    }
    if webhook_url:
        payment["webhookUrl"] = webhook_url
    return await _mollie("POST", MOLLIE_URL, json=payment)


def _name_words(name: str) -> set[str]:
    plain = "".join(c for c in unicodedata.normalize("NFKD", name) if not unicodedata.combining(c))
    return set(re.findall(r"[^\W\d_]+", plain.casefold()))


def names_match(profile_name: str | None, payer_name: str | None) -> bool:
    """Every word of the profile name (at least two) is in the payer's name, in any order.
    One extra word is fine (a middle name); more can be a joint account, so an admin looks."""
    profile, payer = _name_words(profile_name or ""), _name_words(payer_name or "")
    return len(profile) >= 2 and profile <= payer and len(payer - profile) <= 1


async def update_from_mollie(conn, payment_id: str) -> None:
    """Ask Mollie how the payment went and save the result. Safe to call again."""
    if await conn.fetchval("SELECT status FROM bank_checks WHERE payment_id = $1", payment_id) != "open":
        return  # not ours, or already decided
    payment = await _mollie("GET", f"{MOLLIE_URL}/{payment_id}")

    if payment["status"] in ("canceled", "expired", "failed"):
        await conn.execute(
            "UPDATE bank_checks SET status = 'failed', updated_at = NOW()"
            " WHERE payment_id = $1 AND status = 'open'",
            payment_id,
        )
        return
    if payment["status"] != "paid":
        return

    details = payment.get("details") or {}
    payer_name = details.get("consumerName")
    account = re.sub(r"\s", "", details.get("consumerAccount") or "").upper()
    account_hash = hashlib.sha256(account.encode()).hexdigest() if account else None

    async with conn.transaction():
        # One at a time per bank account, so two members paying from it at once can't both pass
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", account_hash or payment_id)
        user = await conn.fetchrow(
            "SELECT u.owner_firebase_uid AS uid, u.name FROM users u"
            " JOIN bank_checks b ON b.user_uid = u.owner_firebase_uid"
            " WHERE b.payment_id = $1 AND b.status = 'open' FOR UPDATE",
            payment_id,
        )
        if not user:
            return  # decided meanwhile by the other caller (webhook or the member coming back)
        used_by_other = await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM bank_checks WHERE account_hash = $1 AND user_uid != $2)",
            account_hash, user["uid"],
        )
        passed = bool(account_hash) and not used_by_other and names_match(user["name"], payer_name)
        await conn.execute(
            "UPDATE bank_checks SET status = $2, payer_name = $3, account_hash = $4, updated_at = NOW()"
            " WHERE payment_id = $1",
            payment_id, "passed" if passed else "review", payer_name, account_hash,
        )
        if passed:
            await conn.execute(
                "UPDATE users SET is_banking_verified = TRUE WHERE owner_firebase_uid = $1", user["uid"]
            )
    # Which fields Mollie sent, never their content
    logger.info(
        "Bank check %s: %s (name sent: %s, account sent: %s)",
        payment_id, "passed" if passed else "review", bool(payer_name), bool(account_hash),
    )
