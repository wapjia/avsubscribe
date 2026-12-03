"""Evaluate free download traffic from an M-Team search result."""

import datetime


FREE_DISCOUNTS = {"FREE", "_2X_FREE", "2XFREE"}
MTEAM_TIMEZONE = datetime.timezone(datetime.timedelta(hours=8))


def is_free_discount(value):
    return isinstance(value, str) and value.strip().upper() in FREE_DISCOUNTS


def promotion_timestamp(value):
    if not isinstance(value, str) or len(value.strip()) < 19:
        raise ValueError("Missing or invalid M-Team promotion timestamp")
    moment = datetime.datetime.fromisoformat(value.strip())
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=MTEAM_TIMEZONE)
    return moment.timestamp()


def covers_scope(scope, identifier):
    if scope is None or scope == []:
        return True
    if not isinstance(scope, list) or not all(
        type(value) in (str, int) and str(value).strip().isascii() and str(value).strip().isdecimal()
        for value in scope
    ):
        return False
    return str(identifier).strip() in {str(value).strip() for value in scope}


def campaign_expiry(campaign, start_key, end_key, now, *, start_required=True):
    try:
        end = promotion_timestamp(campaign.get(end_key))
        start_value = campaign.get(start_key)
        if start_required or start_value not in (None, ""):
            start = promotion_timestamp(start_value)
            if start > now or start >= end:
                return None
    except (ValueError, OverflowError):
        return None
    return end


def freeleech_expiries(offer, now):
    """Return expiry timestamps for qualifying sources, including ended ones."""
    status = offer.get("status")
    if not isinstance(status, dict):
        return []
    expiries = []
    if is_free_discount(status.get("discount")):
        end_value = status.get("discountEndTime")
        if end_value in (None, ""):
            expiries.append(float("inf"))
        else:
            try:
                expiries.append(promotion_timestamp(end_value))
            except (ValueError, OverflowError):
                pass
    rule = status.get("promotionRule")
    if (isinstance(rule, dict) and is_free_discount(rule.get("discount"))
            and covers_scope(rule.get("categories"), offer.get("category"))
            and covers_scope(rule.get("teams"), offer.get("team"))):
        end = campaign_expiry(rule, "startTime", "endTime", now)
        if end is not None:
            expiries.append(end)
    single = status.get("mallSingleFree")
    if isinstance(single, dict) and single.get("status") == "ONGOING":
        end = campaign_expiry(single, "startDate", "endDate", now, start_required=False)
        if end is not None:
            expiries.append(end)
    return expiries
