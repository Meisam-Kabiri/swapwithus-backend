"""When an item can be offered as 'Pass it on' (offer_type free).

'Pass it on' means the item is given away for good. So it is refused when the item comes back:
  caravans        a caravan swap is a trip, the owner keeps the caravan (homes have no offer_type)
  books on loan   a lent book is returned
'Free or swap' stays possible for both: used for free, but it comes back.

Checked in the create and update endpoints (an update may send only one of the fields, so it is
combined with the stored values) and by the database (caravans_no_pass_it_on,
books_pass_it_on_not_loan).
"""

# The stored columns an update needs to check the rule, per category
OFFER_RULE_COLUMNS = {"caravans": ("offer_type",), "books": ("offer_type", "exchange_mode")}


def offer_rule_error(category: str, offer_type: str | None, exchange_mode: str | None = None) -> str | None:
    """The reason this offer isn't allowed, or None if it is."""
    if offer_type != "free":
        return None
    if category == "caravans":
        return "A caravan can't be given away: offer it as 'Swap' or 'Free or swap'"
    if category == "books" and exchange_mode == "loan":
        return "'Pass it on' gives the book away, so it can't be a loan"
    return None
