"""
IMS 2.0 - Loyalty Engine
=========================
Pure earn / redeem / tier math, deliberately stateless. Routers / hooks
call into these helpers and persist the result.

Why pure functions:
  * easy to unit-test in isolation (no DB, no JWT)
  * the same math is reused by the order-create hook AND the explicit
    /loyalty/earn endpoint — keeping it stateless prevents drift.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple

from api.services.product_master import resolve_category
from api.utils.event_time import parse_event_utc_naive, utc_now_naive

# ============================================================================
# Tier helpers
# ============================================================================


TIER_ORDER: List[str] = ["BRONZE", "SILVER", "GOLD", "PLATINUM"]


def compute_tier(lifetime_earned: int, settings: Dict[str, Any]) -> str:
    """Highest tier the customer's lifetime_earned has cleared."""
    thresholds = settings.get("tier_thresholds", {}) or {}
    tier = "BRONZE"
    for candidate in ("SILVER", "GOLD", "PLATINUM"):
        threshold = int(thresholds.get(candidate, 10**9))
        if lifetime_earned >= threshold:
            tier = candidate
    return tier


def tier_multiplier(tier: str, settings: Dict[str, Any]) -> float:
    mults = settings.get("tier_multipliers", {}) or {}
    try:
        return float(mults.get(tier, 1.0))
    except (TypeError, ValueError):
        return 1.0


# ============================================================================
# Earn calculation
# ============================================================================


def category_multiplier(category: str, settings: Dict[str, Any]) -> float:
    """Default 1.0 if the category isn't configured.

    Lookup is case-insensitive AND canonical: both the order line's category
    and the configured keys are resolved through the product master's
    resolve_category, so a config stored under a legacy plural key
    (SUNGLASSES) still matches a canonical order line (SUNGLASS) and vice
    versa. Without this, a rule saved from the settings screen could
    silently never match any real order item.
    """
    mults = settings.get("category_multipliers", {}) or {}
    if not category or not isinstance(mults, dict):
        return 1.0
    cat_upper = str(category).upper()
    # Try exact case + uppercase + a few common aliases.
    for key in (category, cat_upper, cat_upper.replace(" ", "_")):
        if key in mults:
            try:
                return float(mults[key])
            except (TypeError, ValueError):
                continue
    canon = resolve_category(category)
    if canon is None:
        return 1.0
    for key, value in mults.items():
        if key == canon or resolve_category(key) == canon:
            try:
                return float(value)
            except (TypeError, ValueError):
                continue
    return 1.0


def _line_categories(items: Iterable[Dict[str, Any]]) -> List[Tuple[float, float]]:
    """Return (line_value, category_multiplier_factor) for each line."""
    out: List[Tuple[float, float]] = []
    return out


def implied_ceiling_discount(unit_price, mrp, offer) -> float:
    """Percent discount implied by a unit_price under the catalog CEILING
    (offer when offer<mrp else mrp). 0 when at/above the ceiling or when no
    catalog price is known. THE single implementation — the order create
    door, the draft add-item door, and the earn re-derivation all call this
    (one-rule-two-implementations defence)."""
    try:
        up = float(unit_price or 0.0)
        m = float(mrp) if mrp is not None else None
        o = float(offer) if offer is not None else None
    except (TypeError, ValueError):
        return 0.0
    hq = bool(o and m and o < m)
    ceiling = o if hq else (m if (m and m > 0) else None)
    if ceiling and up < ceiling - 1e-6:
        return (ceiling - up) / ceiling * 100.0
    return 0.0


# Owner hard rule (2026-08-30): loyalty earns ONLY when no offer is applied
# and the discount on that item / that bill is under 5%. At or above 5% (or
# any promo), the item's — or with a bill discount, the whole bill's — earn
# becomes 0. Enforced HERE and only here; both earn doors route through this
# function (one-rule-two-implementations defence).
LOYALTY_MAX_DISCOUNT_PCT = 5.0


def calc_earn_points(
    rupee_value: float,
    items: Optional[List[Dict[str, Any]]],
    tier: str,
    settings: Dict[str, Any],
    cart_discount_percent: float = 0.0,
) -> Dict[str, Any]:
    """Compose: per-line(value × category_multiplier) × tier_multiplier ×
    points_per_rupee. Falls back to flat rate when items aren't supplied.

    Returns a dict the caller can stamp on the EARN ledger row:
        { "points": int, "rupee_value": float, "skipped_reason": str|None,
          "tier_at_earn": str, "tier_multiplier": float, ... }
    """
    enabled = bool(settings.get("enabled", True))
    if not enabled:
        return {
            "points": 0,
            "rupee_value": float(rupee_value or 0.0),
            "skipped_reason": "loyalty_disabled",
            "tier_at_earn": tier,
            "tier_multiplier": tier_multiplier(tier, settings),
        }

    rupee_value = float(rupee_value or 0.0)
    min_order = float(settings.get("min_order_for_earn", 0.0) or 0.0)
    if rupee_value < min_order:
        return {
            "points": 0,
            "rupee_value": rupee_value,
            "skipped_reason": "below_min_order",
            "tier_at_earn": tier,
            "tier_multiplier": tier_multiplier(tier, settings),
        }

    if float(cart_discount_percent or 0.0) >= LOYALTY_MAX_DISCOUNT_PCT:
        return {
            "points": 0,
            "rupee_value": rupee_value,
            "skipped_reason": "bill_discount_5pct_or_more",
            "tier_at_earn": tier,
            "tier_multiplier": tier_multiplier(tier, settings),
        }

    rate = float(settings.get("points_per_rupee", 0.01) or 0.0)
    tier_mult = tier_multiplier(tier, settings)

    # Per-line earn when items are given. Each line uses its own category
    # multiplier and its own line value (item_total / line_total / amount).
    weighted_value = 0.0
    ineligible_lines = 0
    if items:
        for line in items:
            # Hard rule: a line discounted >= 5% (explicit OR implied by a
            # typed price under the offer/MRP ceiling — orders.py stamps the
            # combined value as effective_discount_percent) or with any
            # applied promo earns nothing. At-offer/MRP pricing stamps 0 and
            # stays eligible. Unparsable values fail CLOSED (no free points).
            try:
                _disc = line.get("effective_discount_percent")
                if _disc is None:
                    _disc = line.get("discount_percent") or 0.0
                _ineligible = (
                    float(_disc) >= LOYALTY_MAX_DISCOUNT_PCT
                    or float(line.get("promo_discount_amount") or 0.0) > 0.0
                )
            except (TypeError, ValueError):
                _ineligible = True
            if _ineligible:
                ineligible_lines += 1
                continue
            value = float(
                line.get("item_total")
                or line.get("line_total")
                or line.get("amount")
                or (float(line.get("unit_price", 0)) * float(line.get("quantity", 1)))
                or 0.0
            )
            cat = (
                line.get("category")
                or line.get("item_type")
                or line.get("product_category")
                or ""
            )
            mult = category_multiplier(cat, settings)
            weighted_value += value * mult
    else:
        # Flat fallback: rupee_value × 1.0
        weighted_value = rupee_value

    raw_points = weighted_value * rate * tier_mult
    points = int(raw_points)  # truncate — points are always integer
    skipped = None
    if points <= 0:
        skipped = (
            "discount_5pct_or_offer"
            if ineligible_lines and items and ineligible_lines == len(items)
            else "rounded_to_zero"
        )
    return {
        "points": max(0, points),
        "rupee_value": rupee_value,
        "weighted_value": round(weighted_value, 2),
        "tier_at_earn": tier,
        "tier_multiplier": tier_mult,
        "points_per_rupee": rate,
        "ineligible_lines": ineligible_lines,
        "skipped_reason": skipped,
    }


# ============================================================================
# Redeem calculation
# ============================================================================


def calc_redeem(
    points: int,
    balance_points: int,
    order_value: Optional[float],
    settings: Dict[str, Any],
) -> Dict[str, Any]:
    """Validate + cap a redeem request.

    Returns:
      ok=True, capped_points, rupee_value, was_capped, reason=None
        when the request is acceptable.
      ok=False, reason="..." when the request fails validation. The
        caller should surface this as a 400.
    """
    points = int(points or 0)
    balance_points = int(balance_points or 0)
    order_value = float(order_value or 0.0)

    if not bool(settings.get("enabled", True)):
        return {"ok": False, "reason": "loyalty_disabled"}
    if points <= 0:
        return {"ok": False, "reason": "points_must_be_positive"}
    min_redeem = int(settings.get("min_redeem_points", 100) or 0)
    if points < min_redeem:
        return {
            "ok": False,
            "reason": f"below_min_redeem ({min_redeem})",
            "min_redeem_points": min_redeem,
        }
    if points > balance_points:
        return {
            "ok": False,
            "reason": "insufficient_balance",
            "balance_points": balance_points,
        }

    rate = float(settings.get("redeem_rupee_per_point", 1.0) or 1.0)
    rupee_for_requested = points * rate

    max_pct = float(settings.get("max_redeem_pct_of_order", 50.0) or 100.0)
    capped_points = points
    capped_rupee = rupee_for_requested
    was_capped = False
    if order_value > 0 and max_pct < 100:
        cap_rupee = order_value * (max_pct / 100.0)
        if rupee_for_requested > cap_rupee:
            was_capped = True
            capped_rupee = round(cap_rupee, 2)
            # Convert rupee cap back to points (floor — never give more
            # rupees than the cap).
            if rate > 0:
                capped_points = int(cap_rupee // rate)
                capped_rupee = round(capped_points * rate, 2)
            else:
                capped_points = 0
                capped_rupee = 0.0

    if capped_points <= 0:
        return {
            "ok": False,
            "reason": "capped_to_zero",
            "max_redeem_pct_of_order": max_pct,
        }

    return {
        "ok": True,
        "requested_points": points,
        "capped_points": capped_points,
        "rupee_value": round(capped_rupee, 2),
        "was_capped": was_capped,
        "max_redeem_pct_of_order": max_pct,
        "redeem_rupee_per_point": rate,
    }


# ============================================================================
# Misc
# ============================================================================


def expiry_for_earn(
    settings: Dict[str, Any], now: Optional[datetime] = None
) -> datetime:
    days = int(settings.get("expiry_days", 365) or 365)
    # UTC frame, the same clock the sweep and expiring-soon readers use (RUN-02).
    base = now or utc_now_naive()
    return base + timedelta(days=max(0, days))


# ============================================================================
# FIFO expiry (initiative P2-C: don't over-expire already-spent lots)
# ============================================================================


def _txn_sort_key(t: Dict[str, Any]):
    """Chronological key for a ledger row (oldest first). A text created_at
    (family-wallet POOL rows were stamped as IST text) and a BSON datetime
    (naive UTC) read as the same UTC instant. A row with no timestamp sorts
    first deterministically; a timestamp that cannot be read RAISES, so that
    customer's lots wait instead of being priced from a guessed order."""
    raw = t.get("created_at")
    when = datetime.min if raw in (None, "") else parse_event_utc_naive(raw)
    if when is None:
        raise ValueError(f"ledger row {t.get('txn_id')!r} has an unreadable created_at")
    return (when, str(t.get("txn_id") or ""))


def expirable_points_by_lot(
    ledger: List[Dict[str, Any]],
    now: Optional[datetime] = None,
) -> Dict[str, int]:
    """Given a customer's FULL loyalty ledger, return {earn_txn_id: points to
    expire} using per-lot FIFO accounting.

    The bug this fixes (P2-C): the old sweep expired ``min(lot.points, account
    balance)`` for each expired EARN lot. The account balance can belong to
    NEWER, non-expired lots, so a customer who earned an old (now-expiring) lot,
    then spent it and earned a fresh lot, would have the FRESH lot's points
    destroyed when the old lot expired.

    Correct model: redemptions (and prior expirations) consume the OLDEST lots
    first (FIFO). Walk the ledger oldest->newest, tracking each EARN lot's
    remaining balance; apply every REDEEM / EXPIRE / negative ADJUST against the
    oldest remaining lots. Then, for each EARN lot whose ``expires_at <= now``
    and that is not already swept, the expirable amount is its REMAINING balance
    after FIFO consumption -- never more, never touching newer lots.

    Pure + deterministic; no I/O. Only EARN lots that still have unspent points
    AND are past expiry appear in the result (always > 0).
    """
    now = now or utc_now_naive()
    out: Dict[str, int] = {}
    for lot in _fifo_lots(ledger):
        if lot["already_swept"] or lot["remaining"] <= 0:
            continue
        exp = lot["expires_at"]
        if exp is not None and exp <= now and lot["txn_id"]:
            out[lot["txn_id"]] = int(lot["remaining"])
    return out


def points_held_by_unexpired_lots(
    ledger: List[Dict[str, Any]],
    now: Optional[datetime] = None,
    not_in_balance: Any = (),
) -> int:
    """Points the ledger says belong to lots that have NOT expired (no expiry,
    or expires_at > now). The expiry sweep never lets a debit take the balance
    below this, so a redemption that lands while the sweep works (its ledger
    row not read yet) can never make the sweep expire a valid lot's points.

    ``not_in_balance``: txn_ids of credit rows whose balance write is known not
    to have landed yet (a reversal marker still pending). Their points are not
    on the balance, so they are left out of the share the balance must keep."""
    now = now or utc_now_naive()
    skip = set(not_in_balance or ())
    return sum(
        int(lot["remaining"])
        for lot in _fifo_lots(ledger)
        if lot["remaining"] > 0
        and lot["txn_id"] not in skip
        and (lot["expires_at"] is None or lot["expires_at"] > now)
    )


def _fifo_lots(ledger: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Walk the ledger oldest->newest and return every lot with its remaining
    (unspent, unexpired) points after FIFO consumption."""
    rows = sorted(ledger or [], key=_txn_sort_key)

    # Each EARN lot: its remaining (unspent, unexpired) balance, in FIFO order.
    lots: List[Dict[str, Any]] = []  # [{txn_id, remaining, expires_at, expired}]

    def _consume(amount: int) -> None:
        """Spend `amount` points off the oldest remaining lots (FIFO)."""
        remaining = int(amount)
        for lot in lots:
            if remaining <= 0:
                break
            take = min(lot["remaining"], remaining)
            lot["remaining"] -= take
            remaining -= take

    for t in rows:
        ttype = str(t.get("type") or "").upper()
        pts = int(t.get("points") or 0)
        if ttype == "ADJUST" and t.get("delta") is not None:
            # POST /loyalty/adjust stores the size in "points" and the sign in
            # "delta"; reading "points" alone made a manual deduction a credit.
            pts = int(t.get("delta") or 0)
        if ttype == "EARN":
            lots.append(
                {
                    "txn_id": t.get("txn_id"),
                    "remaining": pts,
                    "expires_at": t.get("expires_at"),
                    "already_swept": bool(t.get("expired")),
                }
            )
        elif ttype == "EXPIRE":
            # An expiry sheds ITS OWN lot first (source_earn_txn_id); only what
            # that lot no longer holds falls to the oldest lots. Pure FIFO here
            # let one lot's expiry eat an older lot that had not expired yet, so
            # the older lot later shed too little (seen when an older lot's
            # expiry had to be retried after a newer lot's went through).
            left = abs(pts)
            for lot in lots:
                if lot["txn_id"] == t.get("source_earn_txn_id"):
                    take = min(lot["remaining"], left)
                    lot["remaining"] -= take
                    left -= take
            _consume(left)
        elif ttype == "REDEEM":
            # Reduces the live balance; points are stored positive on the row.
            _consume(abs(pts))
        elif ttype == "ADJUST":
            # A signed adjustment: negative reduces (FIFO), positive is a manual
            # grant that behaves like a tiny EARN lot with no expiry.
            if pts < 0:
                _consume(abs(pts))
            elif pts > 0:
                lots.append(
                    {
                        "txn_id": t.get("txn_id"),
                        "remaining": pts,
                        "expires_at": None,
                        "already_swept": False,
                    }
                )
    return lots
