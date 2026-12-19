"""Typed attributes for the Insights demo seed (``seed_insights_demo``).

The seed's own attributes (channel, plan tier, country, language, model,
prompt version) are all short strings, so the hub's value controls for a
number, a yes/no, a date, an object and a list, the Split rules for a key
with more than ten values, a key some units lack, and a number cut at its
quartiles had nothing to show. support-agent's units carry these too:

- ``shop.order_value``: the order the customer wrote about, in dollars
  (number);
- ``shop.returning_customer``: bought before (yes/no);
- ``shop.account_created``: the day the account was opened (an ISO date);
- ``shop.store_id``: the store that sold it, one of 18 (more than ten
  values);
- ``shop.coupon_code``: set on about a fifth of units, missing on the rest;
- on the session's spans only, ``customer`` (an object: segment and region)
  and ``tags`` (a list), which Topics does not split by.

The store's own keys sit under ``shop.``, as an app's attributes do, so the
transcript's chips still lead with the seed's channel, country and plan.
Each value is a hash of the unit's place in the data, so the seed's random
stream, and every number the tests pin, stay as they were. The fact keeps
the first five, so Topics' Split and the hub's filters read the same values;
the root span of each turn carries all seven.
"""

from __future__ import annotations

import hashlib
from datetime import date, timedelta

TYPED_MARK = "seed_insights_demo:typed-attrs"
# The projects whose units carry them, by spec key.
PROJECTS = frozenset({"support"})
STORES = tuple(f"st-{101 + i}" for i in range(18))
# A few stores sell most: each next one about 0.82 as often.
STORE_WEIGHT = 0.82
COUPONS = ("WINTER20", "WELCOME10", "FREESHIP", "VIP15")
COUPON_SHARE = 0.22
RETURNING_SHARE = 0.64
# Orders from $12 to about $420, most of them small.
ORDER_MIN = 12.0
ORDER_SPREAD = 408.0
FIRST_ACCOUNT = date(2023, 1, 9)
ACCOUNT_DAYS = 1050
SEGMENTS = ("consumer", "small business", "enterprise")
SEGMENT_CUM = (0.7, 0.93, 1.0)
REGIONS = ("NA", "EU", "APAC")
TAGS = ("mobile", "promo", "priority", "gift", "bulk")
# The keys the fact keeps and the ones only the spans carry.
ORDER = "shop.order_value"
RETURNING = "shop.returning_customer"
OPENED = "shop.account_created"
STORE = "shop.store_id"
COUPON = "shop.coupon_code"
FACT_KEYS = (ORDER, RETURNING, OPENED, STORE, COUPON)
SPAN_KEYS = ("customer", "tags")


def draw(project_key: str, index: int, salt: str) -> float:
    """A fixed number in [0, 1) for one unit and one attribute."""
    key = f"{TYPED_MARK}:{project_key}:{salt}:{index}"
    digest = hashlib.sha256(key.encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


def _store(u: float) -> str:
    weights = [STORE_WEIGHT**i for i in range(len(STORES))]
    total = sum(weights)
    running = 0.0
    for store, weight in zip(STORES, weights, strict=True):
        running += weight / total
        if u < running:
            return store
    return STORES[-1]


def fact_attrs(project_key: str, index: int) -> dict:
    """The typed attributes a unit's fact keeps: a number, a yes/no, a date,
    a key with 18 values and one most units lack. Empty for a project that
    gets none."""
    if project_key not in PROJECTS:
        return {}
    u = draw(project_key, index, "order")
    opened = FIRST_ACCOUNT + timedelta(
        days=int(draw(project_key, index, "account") * ACCOUNT_DAYS)
    )
    out: dict = {
        ORDER: round(ORDER_MIN + ORDER_SPREAD * u * u, 2),
        RETURNING: draw(project_key, index, "returning") < RETURNING_SHARE,
        OPENED: opened.isoformat(),
        STORE: _store(draw(project_key, index, "store")),
    }
    if draw(project_key, index, "coupon") < COUPON_SHARE:
        pick = int(draw(project_key, index, "coupon-code") * len(COUPONS))
        out[COUPON] = COUPONS[min(pick, len(COUPONS) - 1)]
    return out


def span_attrs(project_key: str, index: int) -> dict:
    """The attributes only a unit's spans carry: an object and a list."""
    if project_key not in PROJECTS:
        return {}
    u = draw(project_key, index, "segment")
    segment = next(
        name for name, cut in zip(SEGMENTS, SEGMENT_CUM, strict=True) if u < cut
    )
    region = REGIONS[min(int(draw(project_key, index, "region") * 3), 2)]
    tags = [
        tag
        for tag in TAGS
        if draw(project_key, index, f"tag:{tag}") < (0.45 if tag == "mobile" else 0.18)
    ]
    return {"customer": {"segment": segment, "region": region}, "tags": tags}
