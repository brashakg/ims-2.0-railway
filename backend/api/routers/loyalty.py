"""
IMS 2.0 - Loyalty Router
=========================
Customer points engine — earn / redeem / tier multipliers / expiry sweep.

Endpoints (mounted at /api/v1/loyalty):
  GET    /loyalty/account/{customer_id}        account + recent 20 txns
  GET    /loyalty/account/{customer_id}/ledger paginated full ledger
  POST   /loyalty/earn     (POS roles)         award points for an order --
                                               value derived from the order
  POST   /loyalty/redeem   (POS roles)         deduct points -> rupee discount
  POST   /loyalty/adjust   (admin only)        manual credit/debit
  GET    /loyalty/settings                     read engine config
  PUT    /loyalty/settings (SUPERADMIN only)   patch engine config
  POST   /loyalty/expire   (cron)              sweep expired EARN rows

Side-effect on order create:
  earn_for_order_internal() is invoked by orders.py inside a try/except
  so a loyalty failure NEVER blocks POS.
"""

from __future__ import annotations

from api.utils.event_time import utc_now_iso, utc_now_naive

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Literal, Optional
import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from .auth import get_current_user, require_roles
from ..dependencies import (
    get_audit_repository,
    get_customer_repository,
    get_loyalty_account_repository,
    get_loyalty_settings_repository,
    get_loyalty_transaction_repository,
    get_order_repository,
    get_product_repository,
)
from ..services import loyalty_otp
from ..services.loyalty_engine import (
    calc_earn_points,
    implied_ceiling_discount,
    calc_redeem,
    compute_tier,
    expirable_points_by_lot,
    points_held_by_unexpired_lots,
    expiry_for_earn,
)

logger = logging.getLogger(__name__)
router = APIRouter()

# Roles permitted to move points at the POS (earn on an order / redeem as a
# tender). Points are MONEY, so this mirrors the POS payment family exactly:
# vouchers._REDEEM_ROLES (gift-card redeem at payment time) and the POST
# /api/v1/orders policy row. SUPERADMIN auto-passes inside require_roles.
# Clinical / workshop / catalog / accounting roles are NOT in the set -- a
# manual no-order credit is POST /loyalty/adjust (ADMIN/SUPERADMIN only).
_POS_ROLES = (
    "ADMIN",
    "AREA_MANAGER",
    "STORE_MANAGER",
    "SALES_CASHIER",
    "SALES_STAFF",
    "CASHIER",
)


# ============================================================================
# Request / response models
# ============================================================================


class EarnItem(BaseModel):
    item_total: Optional[float] = None
    line_total: Optional[float] = None
    amount: Optional[float] = None
    unit_price: Optional[float] = None
    quantity: Optional[float] = None
    category: Optional[str] = None
    item_type: Optional[str] = None
    product_category: Optional[str] = None


class EarnRequest(BaseModel):
    customer_id: str
    # order_id is REQUIRED by the route (400 without it) -- kept Optional in the
    # schema only so the error is a clean 400 pointing at /loyalty/adjust
    # rather than a generic 422.
    order_id: Optional[str] = None
    # Client value is ADVISORY only: the authoritative earn basis is derived
    # server-side from the order. A supplied value may only LOWER the basis
    # (partial award); anything above the order's value is clamped down.
    rupee_value: Optional[float] = Field(None, ge=0)
    items: Optional[List[EarnItem]] = None
    reason: Optional[str] = None


class RedeemRequest(BaseModel):
    customer_id: str
    order_id: Optional[str] = None
    points: int = Field(..., gt=0)
    order_value: Optional[float] = Field(None, ge=0)


class RedeemOtpSendRequest(BaseModel):
    customer_id: str


class RedeemOtpVerifyRequest(BaseModel):
    customer_id: str
    code: str = Field(..., min_length=1, max_length=12)


class AdjustRequest(BaseModel):
    customer_id: str
    points: int  # signed: + credit, - debit
    reason: str = Field(..., min_length=2, max_length=500)


class SettingsPatch(BaseModel):
    enabled: Optional[bool] = None
    points_per_rupee: Optional[float] = Field(None, ge=0)
    category_multipliers: Optional[Dict[str, float]] = None
    min_order_for_earn: Optional[float] = Field(None, ge=0)
    expiry_days: Optional[int] = Field(None, ge=0)
    redeem_rupee_per_point: Optional[float] = Field(None, ge=0)
    min_redeem_points: Optional[int] = Field(None, ge=0)
    max_redeem_pct_of_order: Optional[float] = Field(None, ge=0, le=100)
    tier_thresholds: Optional[Dict[str, int]] = None
    tier_multipliers: Optional[Dict[str, float]] = None


# ============================================================================
# Internal helpers
# ============================================================================


def _is_admin(user: Dict[str, Any]) -> bool:
    roles = user.get("roles", []) or []
    return any(r in roles for r in ("SUPERADMIN", "ADMIN"))


def _is_superadmin(user: Dict[str, Any]) -> bool:
    roles = user.get("roles", []) or []
    return "SUPERADMIN" in roles


def _settings_safe() -> Dict[str, Any]:
    """Safe wrapper -- never raises, always returns a dict (defaults fall in)."""
    try:
        repo = get_loyalty_settings_repository()
        if repo is not None:
            return repo.get()
    except Exception:
        pass
    # No DB -- import the defaults dict directly so callers always get a
    # usable settings shape.
    from database.repositories.loyalty_repository import DEFAULT_SETTINGS

    out: Dict[str, Any] = {}
    for k, v in DEFAULT_SETTINGS.items():
        out[k] = dict(v) if isinstance(v, dict) else v
    return out


def _audit(
    action: str, user: Dict[str, Any], detail: Dict[str, Any], entity_id: str
) -> None:
    repo = get_audit_repository()
    if repo is None:
        return
    try:
        repo.create(
            {
                "action": action,
                "entity_type": "loyalty",
                "entity_id": entity_id,
                "store_id": user.get("active_store_id"),
                "user_id": user.get("user_id"),
                "username": user.get("username"),
                "detail": detail,
            }
        )
    except Exception:
        # audit must never block business logic
        logger.warning("loyalty audit write failed", exc_info=True)


# ============================================================================
# Endpoints
# ============================================================================


@router.get("/account/{customer_id}")
async def get_account(
    customer_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Account snapshot + last 20 ledger rows."""
    accounts = get_loyalty_account_repository()
    txns = get_loyalty_transaction_repository()
    # Whether redeeming for THIS staff member's store currently requires the
    # customer-mobile OTP (policy msg.loyalty_otp AND dispatch armed). The POS
    # control reads this so the gate-off path makes no extra request.
    otp_required = loyalty_otp.redeem_otp_required(
        current_user.get("active_store_id")
    )
    if accounts is None or txns is None:
        # No DB -- empty envelope.
        return {
            "account": {
                "customer_id": customer_id,
                "balance_points": 0,
                "tier": "BRONZE",
                "lifetime_earned": 0,
                "lifetime_redeemed": 0,
            },
            "recent_transactions": [],
            "settings": _settings_safe(),
            "redeem_otp_required": otp_required,
        }

    account = accounts.find_or_create(customer_id)
    # The expiry sweep's internal per-lot markers are not part of this answer.
    account = {k: v for k, v in account.items() if k != "money_ledger"}
    recent = txns.find_for_customer(customer_id, limit=20)
    settings = _settings_safe()

    # Derive expiring-soon points (any EARN with expires_at within 30 days
    # that hasn't been spent / expired).
    now = utc_now_naive()  # expires_at is stamped from the UTC clock
    expiring_soon = 0
    for t in recent:
        if t.get("type") != "EARN" or t.get("expired"):
            continue
        exp = t.get("expires_at")
        if not isinstance(exp, datetime):
            continue
        delta = (exp - now).total_seconds()
        if 0 < delta <= 30 * 86400:
            expiring_soon += int(t.get("points") or 0)

    return {
        "account": account,
        "recent_transactions": recent,
        "expiring_soon_points": expiring_soon,
        "settings": settings,
        "redeem_otp_required": otp_required,
    }


@router.get("/account/{customer_id}/ledger")
async def get_ledger(
    customer_id: str,
    limit: int = Query(50, ge=1, le=500),
    skip: int = Query(0, ge=0),
    type: Optional[str] = Query(None),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Paginated ledger for one customer, newest-first."""
    txns = get_loyalty_transaction_repository()
    if txns is None:
        return {"items": [], "total": 0, "limit": limit, "skip": skip}
    items = txns.find_for_customer(
        customer_id,
        limit=limit,
        skip=skip,
        type_filter=type,
    )
    total = txns.count_for_customer(customer_id, type_filter=type)
    return {"items": items, "total": total, "limit": limit, "skip": skip}



def _earn_basis(order_doc: Dict[str, Any]) -> float:
    """THE loyalty earn basis, for /earn and the post-edit re-gate alike: the
    order's taxable value (pre-GST, after all discounts) = grand_total less
    the bill's round off (owner ruling 2026-10-08: not taxable value) less
    tax_amount, all persisted at order create. Never below 0."""
    return max(
        round(
            float(order_doc.get("grand_total") or 0.0)
            - float(order_doc.get("round_off") or 0.0)
            - float(order_doc.get("tax_amount") or 0.0),
            2,
        ),
        0.0,
    )

@router.post("/earn")
async def earn(
    body: EarnRequest,
    current_user: Dict[str, Any] = Depends(require_roles(*_POS_ROLES)),
):
    """Award loyalty points for an order. Idempotent on (customer, order).

    IDOR/value-trust hardening: points are money, so the earn basis is
    derived from the ORDER (grand_total - tax_amount, i.e. the taxable value
    after all discounts -- exactly what orders.create_order passes to
    earn_for_order_internal), never trusted from the client. order_id is
    REQUIRED; a no-order manual credit is POST /loyalty/adjust (admin-gated).
    A client rupee_value may only LOWER the basis; an inflated value is
    clamped to the order's, so no caller can mint more points than the order
    supports.
    """
    accounts = get_loyalty_account_repository()
    txns = get_loyalty_transaction_repository()
    if accounts is None or txns is None:
        raise HTTPException(status_code=503, detail="Loyalty store unavailable")

    settings = _settings_safe()
    if not settings.get("enabled", True):
        return {"awarded": 0, "skipped_reason": "loyalty_disabled"}

    if not body.order_id:
        raise HTTPException(
            status_code=400,
            detail=(
                "order_id is required: earn points are derived from the "
                "order's value. Use POST /loyalty/adjust (admin) for a "
                "manual credit."
            ),
        )

    orders = get_order_repository()
    if orders is None:
        raise HTTPException(status_code=503, detail="Order store unavailable")
    order_doc = orders.find_by_id(body.order_id)
    if not order_doc:
        raise HTTPException(status_code=404, detail="Order not found")
    if (order_doc.get("customer_id") or "") != body.customer_id:
        raise HTTPException(
            status_code=400,
            detail="Order does not belong to this customer",
        )

    # Authoritative earn basis: the order's taxable value (see _earn_basis).
    order_basis = _earn_basis(order_doc)
    rupee_value = order_basis
    value_clamped = False
    if body.rupee_value is not None:
        client_value = float(body.rupee_value)
        value_clamped = client_value > order_basis
        rupee_value = min(client_value, order_basis)

    # Idempotency fast-path: an already-earned order returns its prior row
    # without recomputing. The AUTHORITATIVE guard against a concurrent
    # double-earn is the atomic claim_earn_for_order below (this read alone is
    # racy -- two callers can both see "not earned").
    if txns.has_earn_for_order(body.customer_id, body.order_id):
        existing = txns.find_for_customer(body.customer_id, limit=20)
        for t in existing:
            if t.get("order_id") == body.order_id and t.get("type") == "EARN":
                return {
                    "awarded": int(t.get("points") or 0),
                    "txn_id": t.get("txn_id"),
                    "deduped": True,
                }

    account = accounts.find_or_create(body.customer_id)
    # Per-line data comes from the ORDER document, never body.items: client
    # lines could omit discount_percent/promo stamps and defeat the >=5%/offer
    # earn gate (same "points are money" stance as the basis clamp above).
    # Effective discounts are re-derived because a superadmin items-edit
    # rebuilds lines without the create-time stamp.
    items = _with_effective_discounts(order_doc.get("items") or [])
    earn_result = calc_earn_points(
        rupee_value,
        items,
        account.get("tier", "BRONZE"),
        settings,
        cart_discount_percent=float(
            order_doc.get("cart_discount_percent") or 0.0
        ),
    )

    points = int(earn_result.get("points") or 0)
    if points <= 0:
        return {"awarded": 0, "skipped_reason": earn_result.get("skipped_reason")}

    txn_id = str(uuid.uuid4())
    # ATOMIC IDEMPOTENT EARN (no double-earn). A single guarded upsert writes
    # the EARN row only if (customer, order) has none; a racing second caller
    # gets None and we return the existing row WITHOUT bumping the balance, so
    # the points math runs exactly once per (customer, order) even under
    # concurrency. Mirrors the atomic guard redeem uses for the debit.
    claimed = txns.claim_earn_for_order(
        body.customer_id,
        body.order_id,
        {
            "txn_id": txn_id,
            "customer_id": body.customer_id,
            "type": "EARN",
            "points": points,
            "rupee_value": float(rupee_value or 0.0),
            "order_id": body.order_id,
            "reason": body.reason
            or (f"Order {body.order_id}" if body.order_id else "Loyalty earn"),
            "expires_at": expiry_for_earn(settings),
            "tier_at_earn": earn_result.get("tier_at_earn"),
            "tier_multiplier": earn_result.get("tier_multiplier"),
            "created_by": current_user.get("user_id"),
            "created_at": utc_now_naive(),
        },
    )
    if claimed is None:
        # A concurrent earn won the race -> already earned. Return its row; do
        # NOT bump the balance (it was bumped by the winner).
        for t in txns.find_for_customer(body.customer_id, limit=20):
            if t.get("order_id") == body.order_id and t.get("type") == "EARN":
                return {
                    "awarded": int(t.get("points") or 0),
                    "txn_id": t.get("txn_id"),
                    "deduped": True,
                }
        return {"awarded": 0, "deduped": True}

    new_lifetime = int(account.get("lifetime_earned", 0)) + points
    new_tier = compute_tier(new_lifetime, settings)
    accounts.adjust_balance(
        body.customer_id,
        delta_points=points,
        delta_lifetime_earned=points,
        new_tier=new_tier if new_tier != account.get("tier") else None,
    )

    _audit(
        "loyalty.earn",
        current_user,
        {
            "points": points,
            "order_id": body.order_id,
            "rupee_value": rupee_value,
            "client_rupee_value": body.rupee_value,
            "value_clamped": value_clamped,
            "tier_before": account.get("tier"),
            "tier_after": new_tier,
        },
        body.customer_id,
    )

    return {
        "awarded": points,
        "txn_id": txn_id,
        "tier": new_tier,
        "tier_changed": new_tier != account.get("tier"),
        "rupee_value": rupee_value,
        "value_clamped": value_clamped,
    }


# ----------------------------------------------------------------------------
# OTP on redemption (owner ruling 2026-08-30: loyalty-points redemption ONLY,
# never customer creation). Flow when armed + policy on:
#   1. POST /redeem/otp/send    -> code goes to the CUSTOMER's stored mobile
#   2. POST /redeem/otp/verify  -> staff enter the code; server verifies
#   3. POST /redeem             -> consumes the verification, THEN debits
# Dark or policy-off: /redeem behaves exactly as before (step 3 skips the
# consume); the send endpoint answers {"otp_required": false} and sends
# nothing. Gate + lifecycle live in api.services.loyalty_otp (one place).
# ----------------------------------------------------------------------------


@router.post("/redeem/otp/send")
async def redeem_otp_send(
    body: RedeemOtpSendRequest,
    current_user: Dict[str, Any] = Depends(require_roles(*_POS_ROLES)),
):
    """Send a redemption verification code to the customer's OWN mobile.

    The number comes from the customer record - the client cannot supply a
    phone, so staff cannot route the code to themselves.
    """
    if not loyalty_otp.redeem_otp_required(current_user.get("active_store_id")):
        return {"otp_required": False}

    customers = get_customer_repository()
    if customers is None:
        raise HTTPException(status_code=503, detail="Customer store unavailable")
    customer = customers.find_by_id(body.customer_id)
    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found")
    mobile = str(customer.get("mobile") or customer.get("phone") or "").strip()
    if not mobile:
        raise HTTPException(
            status_code=400,
            detail=(
                "This customer has no mobile number on file, so a redemption "
                "code cannot be sent. Add their mobile to the customer record "
                "first."
            ),
        )

    out = await loyalty_otp.start_challenge(
        body.customer_id, mobile, created_by=current_user.get("user_id")
    )
    if not out.get("ok"):
        raise HTTPException(
            status_code=502,
            detail=(
                "Could not send the verification code: "
                f"{out.get('error') or 'sending failed'}. Try again, or check "
                "the messaging setup under Settings -> Integrations."
            ),
        )
    _audit(
        "loyalty.redeem_otp_send",
        current_user,
        {"send_status": out.get("send_status"), "mobile_last4": mobile[-4:]},
        body.customer_id,
    )
    return {
        "otp_required": True,
        "sent_to_last4": mobile[-4:],
        "send_status": out.get("send_status"),
        "expires_in_seconds": out.get("expires_in_seconds"),
    }


@router.post("/redeem/otp/verify")
async def redeem_otp_verify(
    body: RedeemOtpVerifyRequest,
    current_user: Dict[str, Any] = Depends(require_roles(*_POS_ROLES)),
):
    """Check the staff-entered code. A wrong or expired code refuses with a
    plain message and burns NOTHING - no points move here or on any later
    redeem attempt until a correct code is entered."""
    ok, reason = loyalty_otp.verify_challenge(body.customer_id, body.code)
    if not ok:
        raise HTTPException(status_code=400, detail=reason)
    _audit("loyalty.redeem_otp_verified", current_user, {}, body.customer_id)
    return {"verified": True}


def _read_account(accounts, customer_id: str) -> Dict[str, Any]:
    """What the account really holds, for the doors that act on its debits; a
    failed read RAISES instead of answering with find_or_create's empty seed.
    A customer with no account still gets the empty row."""
    return accounts.read_or_raise(customer_id) or accounts.find_or_create(customer_id)


def _redeem_key(order_id: Optional[str]) -> Optional[str]:
    """One bill's redemption identity on the account's debit (None for a
    standalone goodwill redeem, which stays one redemption per press)."""
    return f"redeem:{order_id}" if order_id else None


def _redeem_claim(account: Optional[Dict[str, Any]], key: Optional[str]) -> Optional[Dict[str, Any]]:
    """The debit already applied under `key` (money_guard's marker on the
    account), or None."""
    if not key:
        return None
    for entry in (account or {}).get("money_ledger") or []:
        if entry.get("idempotency_key") == key:
            return entry
    return None


def _redeem_row(customer_id: str, order_id: Optional[str], claim: Dict[str, Any]) -> Dict[str, Any]:
    """The ONE ledger row of a debit, built from the snapshot the debit itself
    carries -- so whoever completes it (the press, its retry, a cancel, a
    return, the tender) records the result that was authorised, never one
    re-priced from today's settings."""
    return {
        "txn_id": claim["txn_id"],
        "customer_id": customer_id,
        "type": "REDEEM",
        "points": abs(int(claim.get("delta") or 0)),
        "rupee_value": float(claim.get("rupee_value") or 0),
        "order_id": order_id,
        "reason": f"Redeem on order {order_id}" if order_id else "Manual redeem",
        "expires_at": None,
        "was_capped": bool(claim.get("was_capped")),
        "created_by": claim.get("created_by"),
        "created_at": utc_now_naive(),
    }


def _save_redeem_row(txns, row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Insert `row` (its _id is the debit's txn_id, so a twin collides) and
    return the row that stands, or None when none landed. create() swallows
    every other insert error into None, so that answer is never trusted alone;
    an unreadable ledger RAISES -- the outcome is unknown, not "none landed"."""
    try:
        saved = txns.create(row, raise_on_duplicate=True)
    except Exception as exc:  # noqa: BLE001
        if exc.__class__.__name__ != "DuplicateKeyError":
            raise
        saved = None
    return saved or txns.collection.find_one({"txn_id": row["txn_id"]})


def _complete_redeem_row(txns, customer_id: str, order_id: str, claim: Dict[str, Any]) -> None:
    """Best-effort ledger completion for the doors that must not fail on it
    (the debit on the account stays the truth either way)."""
    try:
        if _save_redeem_row(txns, _redeem_row(customer_id, order_id, claim)) is None:
            logger.error("loyalty debit %s on order %s still has no ledger row",
                         claim.get("txn_id"), order_id)
    except Exception as exc:  # noqa: BLE001
        logger.error("loyalty debit %s ledger completion failed: %s", claim.get("txn_id"), exc)


def complete_bill_redemption(order_id: str, customer_id: str) -> None:
    """Write the ledger row of a bill's landed debit if it is missing, so a
    LOYALTY tender can claim the burn the till could not confirm. Never raises."""
    try:
        accounts = get_loyalty_account_repository()
        txns = get_loyalty_transaction_repository()
        account = accounts.collection.find_one({"customer_id": customer_id})
        claim = _redeem_claim(account, _redeem_key(order_id))
    except Exception as exc:  # noqa: BLE001
        logger.warning("bill redemption check failed for order %s: %s", order_id, exc)
        return
    if claim:
        _complete_redeem_row(txns, customer_id, order_id, claim)


def _is_walk_in(customer_id: Any) -> bool:
    """Walk-in pseudo-customers never earn or redeem: nothing to reverse."""
    return str(customer_id).startswith(("walkin-", "walk-in"))


def _reversal_settled(outcome: Dict[str, Any]) -> bool:
    """True when a reversal needs nothing more. No customer on the record is
    nothing to reverse, the cancel and return doors' own reading."""
    return bool(outcome.get("ok")) or outcome.get("reason") == "missing_ids"


def settle_cancelled_bill(order: Dict[str, Any], orders) -> Dict[str, Any]:
    """Run the one reversal engine for a CANCELLED bill and make its flag say
    what is now true: the redeem door and the reconciliation sweep both end here,
    so a bill that was healed never keeps saying it failed."""
    outcome = reverse_for_cancel(order.get("order_id"), order.get("customer_id"))
    failed = not _reversal_settled(outcome)
    if not outcome.get("waived") and bool(order.get("loyalty_reversal_failed")) != failed:
        orders.update(order.get("order_id"), {"loyalty_reversal_failed": failed})
    return outcome


def _refuse_if_cancelled(body: "RedeemRequest") -> None:
    """A cancelled bill takes no redemption -- and any debit it still holds is
    handed back FIRST, through the one reversal engine, so the refusal can never
    strand points. An unreadable bill RAISES (a 5xx, "not confirmed" at the
    till): only a bill read as live may pass, or a debit landing after the cancel
    is answered as a success. What that 5xx leaves behind, no staff door can
    reach: reconcile_loyalty_reversals finds it."""
    orders = get_order_repository()
    if orders is None:
        raise HTTPException(status_code=503, detail="Order store unavailable")
    order = orders.read_or_raise(body.order_id)
    if (
        not order
        or order.get("status") != "CANCELLED"
        or order.get("customer_id") != body.customer_id
    ):
        return
    outcome = settle_cancelled_bill(order, orders)
    if not _reversal_settled(outcome):
        raise HTTPException(
            status_code=503,
            detail={
                "ok": False,
                "reason": "cancelled_reversal_pending",
                "message": (
                    "This bill was cancelled, but its points could not be put "
                    "back yet. They go back on their own within a few minutes; "
                    "if they cannot, the admin gets a task."
                ),
            },
        )
    raise HTTPException(
        status_code=409,
        detail={
            "ok": False,
            "reason": "order_cancelled",
            "message": (
                "This bill was cancelled, so no points can be redeemed on it. "
                + ("An admin closed its points exception: any correction to the "
                   "customer's points is made by hand." if outcome.get("waived") else
                   "Any points taken for it are back on the customer's account.")
            ),
        },
    )


def _finish_redeem(
    accounts,
    txns,
    body: "RedeemRequest",
    claim: Dict[str, Any],
    current_user: Dict[str, Any],
    otp_verified: bool = False,
) -> Dict[str, Any]:
    """Turn a landed debit into its ledger row and its answer. `claim` is the
    debit's snapshot, so every press of one bill answers the same result. A
    success is only ever reported with the row on the books."""
    if int(claim.get("requested_points") or 0) != body.points:
        # This bill's redemption already landed for another amount.
        raise HTTPException(
            status_code=409,
            detail={
                "ok": False,
                "reason": "already_redeemed",
                "redeemed_points": abs(int(claim.get("delta") or 0)),
                "message": (
                    "Points were already redeemed on this bill for a "
                    "different amount. No further points were deducted."
                ),
            },
        )
    row = _redeem_row(body.customer_id, body.order_id, claim)
    saved = _save_redeem_row(txns, row)
    if saved is None and body.order_id:
        # The debit stands under the bill's key, so nothing is lost: a retry,
        # the tender, a cancel or a return completes it. 5xx, because the till
        # reads a 4xx as "no points were taken".
        logger.error("redeem debit %s on order %s has no ledger row yet",
                     claim.get("txn_id"), body.order_id)
        raise HTTPException(
            status_code=503,
            detail={
                "ok": False,
                "reason": "redeem_not_recorded",
                "message": (
                    "The points were taken but could not be recorded yet. Press "
                    "again - no more points will be deducted."
                ),
            },
        )
    if saved is None:
        # Goodwill has no key, so a retry would burn again: hand this one back.
        points = int(row["points"])
        status, _doc = _apply_reversal_balance(
            accounts, body.customer_id, row["txn_id"], points, 0, points, None
        )
        if status in ("underflow", "failed"):
            logger.error("goodwill debit %s could not be recorded or handed back",
                         row["txn_id"])
            raise HTTPException(
                status_code=500,
                detail="The redemption could not be confirmed. Check the customer's points.",
            )
        raise HTTPException(
            status_code=503,
            detail="The redemption could not be recorded. No points were deducted. Try again.",
        )
    if saved is row:
        _audit(
            "loyalty.redeem",
            current_user,
            {
                # Only stamped when the OTP gate actually ran - the dark /
                # policy-off audit row stays byte-identical to before this gate
                # existed.
                **({"otp_verified": True} if otp_verified else {}),
                "requested_points": claim.get("requested_points"),
                "capped_points": row["points"],
                "rupee_value": row["rupee_value"],
                "order_id": body.order_id,
            },
            body.customer_id,
        )
    if body.order_id:
        # The bill may have been cancelled while this press ran; its reversal
        # could not have seen this debit.
        _refuse_if_cancelled(body)
    out = {
        "redeemed_points": int(saved.get("points") or 0),
        "rupee_value": float(saved.get("rupee_value") or 0),
        "was_capped": bool(saved.get("was_capped")),
        "txn_id": saved.get("txn_id"),
    }
    return out if saved is row else {**out, "replayed": True}


@router.post("/redeem")
async def redeem(
    body: RedeemRequest,
    current_user: Dict[str, Any] = Depends(require_roles(*_POS_ROLES)),
):
    """Deduct points and return the rupee discount they map to.

    Gated to the POS money family (_POS_ROLES) -- redeem debits a customer's
    balance, so it must not be reachable by every authenticated role. The
    atomic guarded debit below is unchanged.
    """
    accounts = get_loyalty_account_repository()
    txns = get_loyalty_transaction_repository()
    if accounts is None or txns is None:
        raise HTTPException(status_code=503, detail="Loyalty store unavailable")

    # IDEMPOTENT per (customer, order): a redeem pressed again for the same
    # bill -- a retry after an unconfirmed answer -- returns the burn that
    # already landed, never debits twice.
    if body.order_id:
        _refuse_if_cancelled(body)
        coll = getattr(txns, "collection", None)
        prior = coll.find_one({"customer_id": body.customer_id, "order_id": body.order_id,
                               "type": "REDEEM"}) if coll is not None else None
        if prior:
            return {
                "redeemed_points": int(prior.get("points") or 0),
                "rupee_value": float(prior.get("rupee_value") or 0),
                "was_capped": bool(prior.get("was_capped")),
                "txn_id": prior.get("txn_id"),
                "replayed": True,
            }

    # Unreadable -> 5xx, never the 400 a zero seed would earn: this may be the
    # retry of a landed debit, and the till reads a 4xx as "no points were taken".
    account = _read_account(accounts, body.customer_id)

    # EXACTLY-ONCE per bill (L2-LOYALTY-F01): the read above cannot stop two
    # overlapping presses, so the DEBIT itself carries the bill's key and the
    # result it authorised (both ride in the guarded write). If a debit already
    # landed under it but its ledger row did not (lost answer / process died),
    # this retry just completes THAT debit: nothing is priced again, so a
    # settings or balance change since cannot alter what it was worth.
    redeem_key = _redeem_key(body.order_id)
    claimed = _redeem_claim(account, redeem_key)
    if claimed:
        return _finish_redeem(accounts, txns, body, claimed, current_user)

    settings = _settings_safe()

    # OVER-REDEEM GUARD (security): when a redemption IS tied to an order, it must
    # be bounded by that order -- otherwise points worth more than the order could
    # be redeemed, minting rupee value the sale never earned. A STANDALONE redeem
    # (no order) is ALLOWED (owner decision: goodwill/manual redemption) and stays
    # bounded by the customer's point balance.
    #   * If order_id / order_value is supplied, derive a ceiling and cap to it.
    #     The POS redeem flow always sends both (POSLayout -> loyaltyApi.redeem
    #     with order_id + order_value), so the cap applies at real checkout.
    #   * When order_id is present, look the order up and derive the
    #     AUTHORITATIVE ceiling from the order's grand_total (never trust the
    #     client order_value alone). The order must belong to this customer.
    #   * The redeemed rupee_value is then hard-capped to the order ceiling
    #     below (in addition to calc_redeem's max_pct cap).
    order_ceiling: Optional[float] = None
    if body.order_id:
        orders = get_order_repository()
        if orders is None:
            raise HTTPException(status_code=503, detail="Order store unavailable")
        order_doc = orders.read_or_raise(body.order_id)
        if not order_doc:
            raise HTTPException(status_code=404, detail="Order not found")
        if (order_doc.get("customer_id") or "") != body.customer_id:
            raise HTTPException(
                status_code=400,
                detail="Order does not belong to this customer",
            )
        order_ceiling = max(float(order_doc.get("grand_total") or 0.0), 0.0)
    elif body.order_value is not None:
        # No order_id, but an explicit order_value was supplied -> use it as the
        # ceiling (a manual redeem tied to a known cart total).
        order_ceiling = max(float(body.order_value), 0.0)
    # else: NO order linkage -> a STANDALONE / goodwill redemption (owner-allowed:
    # points may be redeemed without a bill). order_ceiling stays None so the
    # order-value cap below is skipped; the redemption is STILL bounded by the
    # customer's point balance (calc_redeem + the atomic try_debit guard), so it
    # can never mint rupee value beyond the points actually earned. The
    # over-redeem hole this fix closes is redeeming MORE than the order is worth
    # WHEN an order is present -- that path is capped below.

    # Feed calc_redeem the AUTHORITATIVE ceiling (the order's grand_total when we
    # resolved one), not the raw client order_value, so its max_pct cap is
    # computed against the real order total.
    result = calc_redeem(
        body.points,
        int(account.get("balance_points", 0)),
        order_ceiling,
        settings,
    )
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result)

    capped_points = int(result["capped_points"])
    rupee_value = float(result["rupee_value"])

    # HARD over-redeem reject: the rupee value redeemed can NEVER exceed the
    # order's own value. calc_redeem's percentage cap only bites when a
    # max_redeem_pct_of_order < 100 is configured; this is the unconditional
    # floor that closes the "redeem more rupees than the order is worth" hole
    # regardless of settings. 1-paisa epsilon for float noise.
    if order_ceiling is not None and rupee_value > order_ceiling + 0.01:
        raise HTTPException(
            status_code=400,
            detail={
                "ok": False,
                "reason": "exceeds_order_value",
                "rupee_value": rupee_value,
                "order_value": round(order_ceiling, 2),
                "message": (
                    "Redemption value exceeds the order's value; points redeemed "
                    "cannot be worth more than the order they discount."
                ),
            },
        )

    # OTP GATE (owner ruling 2026-08-30: loyalty redemption only). When the
    # gate is on (policy msg.loyalty_otp "on" AND DISPATCH_MODE armed), the
    # customer must have verified a code sent to their own mobile, and that
    # verification is CONSUMED here - atomically, one verification = one
    # redemption - BEFORE any points are debited. No consumable verification
    # -> plain refusal with the balance untouched. Dark or policy-off, this
    # block is a no-op and the redeem behaves exactly as before.
    otp_gate_on = loyalty_otp.redeem_otp_required(
        current_user.get("active_store_id")
    )
    if otp_gate_on and not loyalty_otp.consume_verified(body.customer_id):
        raise HTTPException(
            status_code=403,
            detail=(
                "This store requires the customer's OTP to redeem loyalty "
                "points. Send the code to the customer's mobile and enter it "
                "before applying the redemption. No points have been "
                "deducted."
            ),
        )

    # ATOMIC GUARDED DEBIT (no double-spend). The Python balance check above
    # (calc_redeem) is advisory only -- two concurrent redeems can both pass it.
    # The authoritative debit is a single find_one_and_update whose FILTER
    # requires balance_points >= capped_points, so only one of two racing
    # redemptions for the same last points can match. On no-match the balance is
    # insufficient (or another redeem won the race) -> 409, and we DON'T write a
    # ledger row, so the immutable ledger never records a redeem that didn't
    # actually decrement the balance.
    snapshot = {
        "order_id": body.order_id,
        "requested_points": result.get("requested_points"),
        "rupee_value": rupee_value,
        "was_capped": result.get("was_capped", False),
        "redeem_rupee_per_point": result.get("redeem_rupee_per_point"),
        "created_by": current_user.get("user_id"),
    }
    debited = accounts.try_debit(
        body.customer_id,
        capped_points,
        delta_lifetime_redeemed=capped_points,
        idempotency_key=redeem_key,
        ledger_extra=snapshot if redeem_key else None,
    )
    if debited is None and redeem_key:
        # RAW read (find_by_id swallows errors into None): an unreadable
        # account must raise -> 5xx, which the till treats as "not confirmed",
        # never as the 4xx "no points were taken".
        now = accounts.collection.find_one({"customer_id": body.customer_id})
        if _redeem_claim(now, redeem_key):
            # This press's own debit landed but its answer was lost (or a twin
            # press's did): carry on with that debit.
            debited = now
    if debited is None:
        # Re-read for an accurate "available" in the message (best-effort).
        try:
            current = int(
                (accounts.find_by_id(body.customer_id) or {}).get("balance_points", 0)
            )
        except Exception:  # noqa: BLE001
            current = int(account.get("balance_points", 0))
        raise HTTPException(
            status_code=409,
            detail={
                "ok": False,
                "reason": "insufficient_balance",
                "requested_points": capped_points,
                "available_points": current,
                "message": (
                    "Insufficient points balance -- the balance changed before "
                    "this redemption could be applied."
                ),
            },
        )

    # A bill's ONE ledger row takes the debit's own txn_id (its _id), so the
    # two presses that shared one debit cannot write two rows: the second
    # insert collides and answers with the row that landed.
    claim = _redeem_claim(debited, redeem_key) or {
        "txn_id": str(uuid.uuid4()),
        "delta": -capped_points,
        **snapshot,
    }
    return _finish_redeem(
        accounts, txns, body, claim, current_user, otp_verified=otp_gate_on
    )


@router.post("/adjust")
async def adjust(
    body: AdjustRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Manual credit/debit. SUPERADMIN/ADMIN only."""
    if not _is_admin(current_user):
        raise HTTPException(status_code=403, detail="Admin role required")
    if body.points == 0:
        raise HTTPException(status_code=400, detail="points cannot be zero")

    accounts = get_loyalty_account_repository()
    txns = get_loyalty_transaction_repository()
    if accounts is None or txns is None:
        raise HTTPException(status_code=503, detail="Loyalty store unavailable")

    settings = _settings_safe()
    account = accounts.find_or_create(body.customer_id)
    points = int(body.points)

    delta_lifetime_earned = points if points > 0 else 0
    new_lifetime = int(account.get("lifetime_earned", 0)) + delta_lifetime_earned
    new_tier = compute_tier(new_lifetime, settings)
    tier_to_set = new_tier if new_tier != account.get("tier") else None

    updated_account: Optional[Dict[str, Any]] = None
    if points < 0:
        # DEBIT -> atomic guarded decrement (no negative balance / double-spend).
        # Same guard-in-filter as redeem: only succeeds while balance covers it.
        updated_account = accounts.try_debit(
            body.customer_id,
            abs(points),
            new_tier=tier_to_set,
        )
        if updated_account is None:
            raise HTTPException(
                status_code=400,
                detail="cannot debit below zero balance",
            )
    else:
        # CREDIT is safe to apply unconditionally.
        updated_account = accounts.adjust_balance(
            body.customer_id,
            delta_points=points,
            delta_lifetime_earned=delta_lifetime_earned,
            new_tier=tier_to_set,
        )

    # Ledger row only AFTER the balance actually moved -> the immutable ledger
    # never records a debit that didn't decrement the balance.
    txn_id = str(uuid.uuid4())
    txns.create(
        {
            "txn_id": txn_id,
            "customer_id": body.customer_id,
            "type": "ADJUST",
            "points": abs(points),
            "delta": points,  # signed copy for clarity
            "rupee_value": 0.0,
            "order_id": None,
            "reason": body.reason,
            "expires_at": None,
            "created_by": current_user.get("user_id"),
            "created_at": utc_now_naive(),
        }
    )

    _audit(
        "loyalty.adjust",
        current_user,
        {"delta": points, "reason": body.reason},
        body.customer_id,
    )

    # Prefer the authoritative post-update balance; fall back to the snapshot.
    if isinstance(updated_account, dict) and "balance_points" in updated_account:
        balance_after = int(updated_account.get("balance_points", 0))
    else:
        balance_after = int(account.get("balance_points", 0)) + points

    return {
        "txn_id": txn_id,
        "delta": points,
        "balance_after": balance_after,
        "tier": new_tier,
    }


@router.get("/program-stats")
async def program_stats(current_user: Dict[str, Any] = Depends(get_current_user)):
    """Chain-wide loyalty program summary: total members, tier mix, and points
    issued / redeemed / outstanding with the redemption rate.

    Loyalty accounts are global (no store_id), so this reflects the whole
    program. Aggregated in a single pass over loyalty_accounts; fail-soft to an
    empty envelope when the store is unavailable.
    """
    empty: Dict[str, Any] = {
        "total_members": 0,
        "by_tier": {},
        "active_points_balance": 0,
        "points_issued": 0,
        "points_redeemed": 0,
        "redemption_rate": 0.0,
        "avg_points_per_member": 0,
    }
    repo = get_loyalty_account_repository()
    if repo is None:
        return empty
    try:
        pipeline = [
            {
                "$facet": {
                    "totals": [
                        {
                            "$group": {
                                "_id": None,
                                "total_members": {"$sum": 1},
                                "active_points_balance": {
                                    "$sum": {"$ifNull": ["$balance_points", 0]}
                                },
                                "points_issued": {
                                    "$sum": {"$ifNull": ["$lifetime_earned", 0]}
                                },
                                "points_redeemed": {
                                    "$sum": {"$ifNull": ["$lifetime_redeemed", 0]}
                                },
                            }
                        }
                    ],
                    "by_tier": [
                        {
                            "$group": {
                                "_id": {"$ifNull": ["$tier", "BRONZE"]},
                                "count": {"$sum": 1},
                            }
                        }
                    ],
                }
            }
        ]
        agg = list(repo.collection.aggregate(pipeline))
    except Exception:
        logger.warning("loyalty program-stats aggregation failed", exc_info=True)
        return empty

    if not agg:
        return empty
    facet = agg[0]
    totals_list = facet.get("totals") or []
    totals = totals_list[0] if totals_list else {}
    by_tier = {
        str(row.get("_id") or "BRONZE").upper(): int(row.get("count", 0) or 0)
        for row in (facet.get("by_tier") or [])
    }
    total_members = int(totals.get("total_members", 0) or 0)
    active_balance = int(totals.get("active_points_balance", 0) or 0)
    issued = int(totals.get("points_issued", 0) or 0)
    redeemed = int(totals.get("points_redeemed", 0) or 0)
    return {
        "total_members": total_members,
        "by_tier": by_tier,
        "active_points_balance": active_balance,
        "points_issued": issued,
        "points_redeemed": redeemed,
        "redemption_rate": round(redeemed / issued * 100, 1) if issued else 0.0,
        "avg_points_per_member": (
            round(active_balance / total_members) if total_members else 0
        ),
    }


@router.get("/settings")
async def read_settings(current_user: Dict[str, Any] = Depends(get_current_user)):
    return _settings_safe()


@router.put("/settings")
async def write_settings(
    body: SettingsPatch,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    if not _is_superadmin(current_user):
        raise HTTPException(status_code=403, detail="SUPERADMIN required")
    repo = get_loyalty_settings_repository()
    if repo is None:
        raise HTTPException(status_code=503, detail="Loyalty store unavailable")
    patch = body.model_dump(exclude_unset=True)
    if not patch:
        return _settings_safe()
    merged = repo.update(patch)
    _audit("loyalty.settings.update", current_user, {"patch": patch}, "settings")
    return merged


def _expire_lot(
    txns: Any,
    accounts: Any,
    customer_id: str,
    lot_id: str,
    expirable: int,
    actor: Optional[str],
    run_id: str,
    keep_points: int = 0,
    seen: Optional[Dict[str, Any]] = None,
    ceiling_points: Optional[int] = None,
) -> int:
    """Expire ONE lot as a resumable operation; return the points THIS run
    finished expiring (0 = nothing left to shed, or another run finished it).

    Three writes, each confirmed from the STORED row before the next, the
    "finished" mark last:
      1. balance debit, keyed on the lot (its marker rides in the same write);
      2. the EXPIRE ledger row, at a fixed id per lot (EXPIRE-<lot>);
      3. the ``expired`` mark on the EARN lot.
    A failure or a lost reply anywhere RAISES and leaves the lot due, so the
    next sweep resumes at the first step that is not stored yet, with the
    amount that was actually debited -- never a second debit, never a second
    row, and never a lot marked finished with one of the two missing.
    The debit takes all of ``expirable`` or nothing: when the balance does not
    hold it above ``keep_points`` (the unexpired lots' share), or the account
    changed after the sweep read it, the lot waits. The EXPIRE row records
    what was actually debited (a resumed lot keeps its first debit).
    """
    debited = accounts.expiry_debited_points(customer_id, lot_id)
    if debited is None and expirable > 0:
        accounts.debit_for_expiry(
            customer_id, lot_id, expirable, keep_points=keep_points, actor=actor,
            seen=seen, ceiling_points=ceiling_points,
        )
        debited = accounts.expiry_debited_points(customer_id, lot_id)
        if debited is None:
            raise RuntimeError(f"expiry debit not confirmed for {lot_id}")
    if debited:
        expire_id = f"EXPIRE-{lot_id}"
        if txns.collection.find_one({"txn_id": expire_id}) is None:
            txns.create(
                {
                    "txn_id": expire_id,
                    "customer_id": customer_id,
                    "type": "EXPIRE",
                    "points": debited,
                    "rupee_value": 0.0,
                    "order_id": None,
                    "reason": f"Auto-expire of {lot_id}",
                    "source_earn_txn_id": lot_id,
                    "expires_at": None,
                    "created_by": actor,
                    "created_at": utc_now_naive(),
                }
            )
            if txns.collection.find_one({"txn_id": expire_id}) is None:
                raise RuntimeError(f"expiry ledger row not confirmed for {lot_id}")
    marked_by_this_run = txns.mark_expired(lot_id, run_id)
    return int(debited or 0) if marked_by_this_run else 0


def _pending_reversal_credits(ledger: List[Dict[str, Any]], seen: Dict[str, Any]) -> List[str]:
    """Reversal markers that restore points but whose balance move has not
    landed yet: written FIRST, healed later by _ensure_reversal_applied, and
    their txn_id is not in the account's applied_reversals as read in
    ``seen``. Their points are on the ledger but not on the balance. A marker
    without this guard's fields predates it and its money moved (as there)."""
    applied = set(seen.get("applied_reversals") or [])
    return [
        r.get("txn_id")
        for r in ledger
        if str(r.get("type") or "").upper() == "ADJUST"
        and int(r.get("points") or 0) > 0
        and _REVERSAL_ORDER_FIELD in r
        and "reversed_earn_points" in r
        and r.get("txn_id") not in applied
    ]


def _unrowed_redeem_rows(ledger: List[Dict[str, Any]], seen: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Bill-redeem debits on the account (money_ledger marker under
    ``redeem:<order>``, as read in ``seen``) whose REDEEM row is not in
    ``ledger``: the points left the balance, so FIFO must charge them to the
    oldest lots like any redemption (F-1438-B). The amount is what
    ``_bill_redeemed`` adds for the missing row -- the one rule, never a copy.
    Each comes back as a REDEEM row at the debit's own instant. RAISES when a
    debit carries no readable time: placed wrongly it could price a lot wrong,
    so that customer's lots wait."""
    out: List[Dict[str, Any]] = []
    for claim in seen.get("money_ledger") or []:
        key = str(claim.get("idempotency_key") or "")
        if not key.startswith("redeem:"):
            continue
        order_id = key[len("redeem:"):]
        points = _bill_redeemed(ledger, order_id, claim)[0] - _bill_redeemed(ledger, order_id)[0]
        if points <= 0:
            continue
        if not claim.get("created_at"):
            raise ValueError(f"redeem debit {claim.get('txn_id')!r} carries no time")
        out.append({"txn_id": claim.get("txn_id"), "type": "REDEEM", "points": points,
                    "order_id": order_id, "created_at": claim.get("created_at")})
    return out


@router.post("/expire")
async def expire_sweep(
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Cron-style sweep: for every EARN row whose expires_at <= now, take the
    lot's UNSPENT remainder off the balance, write the balancing EXPIRE row and
    mark the source EARN as expired (see ``_expire_lot`` for the order and the
    recovery rule).

    P2-C fix: the old code expired ``min(lot.points, account_balance)`` per lot.
    The account balance can belong to NEWER, non-expired lots, so a customer who
    earned an old (now-expiring) lot, spent it, then earned a fresh lot would
    have the FRESH lot's points destroyed when the old lot expired. We now use
    per-lot FIFO (``expirable_points_by_lot``): redemptions consume the oldest
    lots first, so an expired lot only sheds the points it still holds -- newer
    lots are never touched.

    Answers 200 only when every due lot is finished. If any lot could not be
    finished (a failed read or write, or a balance that no longer covers it) the
    answer is 503 with the counts of what did finish; running the sweep again
    finishes the rest exactly once.
    """
    if not _is_admin(current_user):
        raise HTTPException(status_code=403, detail="Admin role required")
    txns = get_loyalty_transaction_repository()
    accounts = get_loyalty_account_repository()
    if txns is None or accounts is None:
        raise HTTPException(status_code=503, detail="Loyalty store unavailable")

    now = utc_now_naive()  # expires_at is stamped from the UTC clock (RUN-02)
    try:
        candidates = txns.find_expired_unprocessed(now)
    except Exception:  # noqa: BLE001
        logger.exception("[LOYALTY] expiry sweep could not read the due lots")
        raise HTTPException(
            status_code=503, detail="Loyalty store unavailable"
        ) from None

    by_customer: Dict[str, List[Dict[str, Any]]] = {}
    for c in candidates:
        cid = c.get("customer_id")
        if cid:
            by_customer.setdefault(cid, []).append(c)

    run_id = str(uuid.uuid4())
    actor = current_user.get("user_id")
    expired_txns = 0
    total_points = 0
    incomplete: List[Any] = []

    for customer_id, rows in by_customer.items():
        # Per-lot FIFO over the customer's FULL ledger decides how many points
        # each expired lot may shed (its unspent remainder), so we never expire
        # points that were already redeemed or belong to a newer, valid lot.
        try:
            # Read the account's last-write stamp BEFORE the ledger: the debit
            # refuses if the account changed after this point (see
            # debit_for_expiry), so a stale ledger can never price it.
            seen = accounts.expiry_account_version(customer_id)
            ledger = txns.ledger_for_expiry(customer_id)
            # The FIFO maths stays inside this guard: one customer whose ledger
            # cannot be priced (an unreadable timestamp) waits, listed in the
            # 503, and every later customer is still processed (F-1438-B).
            ledger = ledger + _unrowed_redeem_rows(ledger, seen)
            expirable_by_lot = expirable_points_by_lot(ledger, now)
            keep_points = points_held_by_unexpired_lots(
                ledger, now, not_in_balance=_pending_reversal_credits(ledger, seen),
            )
            # What the ledger says the balance holds: the valid share plus the
            # due lots whose expiry debit has not landed. A balance above it
            # (a credit whose row never landed) makes the lots wait.
            debited = {
                str(m.get("idempotency_key"))
                for m in seen.get("money_ledger") or [] if m.get("idempotency_key")
            }
            due_left = sum(
                pts for lot, pts in expirable_by_lot.items()
                if accounts._expiry_key(lot) not in debited
            )
        except Exception:  # noqa: BLE001
            logger.exception("[LOYALTY] expiry: ledger unreadable for %s", customer_id)
            incomplete.extend(r.get("txn_id") for r in rows)
            continue

        for row in rows:
            lot_id = row.get("txn_id")
            try:
                if not lot_id:
                    raise RuntimeError("EARN lot without a txn_id")
                points = _expire_lot(
                    txns, accounts, customer_id, lot_id,
                    int(expirable_by_lot.get(lot_id, 0)), actor, run_id,
                    keep_points=keep_points, seen=seen,
                    ceiling_points=keep_points + due_left,
                )
            except Exception:  # noqa: BLE001
                logger.exception("[LOYALTY] expiry not finished for lot %s", lot_id)
                incomplete.append(lot_id)
                continue
            if accounts._expiry_key(lot_id) not in debited:
                due_left -= int(expirable_by_lot.get(lot_id, 0))
            if points:
                expired_txns += 1
                total_points += points

    summary = {"expired_txns": expired_txns, "points_expired": total_points}
    _audit(
        "loyalty.expire",
        current_user,
        {**summary, **({"incomplete_lots": incomplete} if incomplete else {})},
        "system",
    )
    if incomplete:
        raise HTTPException(
            status_code=503,
            detail={
                **summary,
                "incomplete": len(incomplete),
                "incomplete_lots": incomplete[:50],
                "message": (
                    "Some expired lots could not be finished. Nothing was "
                    "lost or taken twice; run the sweep again to finish them."
                ),
            },
        )
    return summary


# ============================================================================
# CRM-13: LOYALTY REWARD CATALOG
# ============================================================================
# Staff can define redeemable "rewards" that a customer may exchange points for.
# Each reward has a point cost, an optional cash-value equivalent, an
# availability cap and an optional expiry date.  Redemption is always via the
# normal loyalty-redeem path (points deducted from the account ledger);
# the catalog is the *description* of what can be redeemed, not a separate
# transactional ledger.
#
# Reward types:
#   DISCOUNT   – a percentage or fixed-amount discount voucher
#   FREE_ITEM  – a physical reward (free glasses-cloth, case, etc.)
#   VOUCHER    – store credit / gift voucher
#   EXPERIENCE – event ticket, eye-test, etc.
# ============================================================================

_REWARD_TYPES = {"DISCOUNT", "FREE_ITEM", "VOUCHER", "EXPERIENCE"}
_REWARD_CATALOG_ROLES = ("ADMIN", "AREA_MANAGER", "STORE_MANAGER")


class RewardCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=120)
    type: Literal["DISCOUNT", "FREE_ITEM", "VOUCHER", "EXPERIENCE"]
    description: Optional[str] = None
    point_cost: int = Field(..., ge=1)
    # Cash-equivalent value (optional — for display on the FE).
    cash_value: Optional[float] = Field(None, ge=0)
    # For DISCOUNT type: percentage or fixed amount.
    discount_pct: Optional[float] = Field(None, ge=0, le=100)
    discount_fixed: Optional[float] = Field(None, ge=0)
    # Cap on total redemptions (None = unlimited).
    max_redemptions: Optional[int] = Field(None, ge=1)
    # Availability window.
    valid_from: Optional[str] = None
    valid_until: Optional[str] = None
    active: bool = True
    store_id: Optional[str] = None


class RewardUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=2, max_length=120)
    description: Optional[str] = None
    point_cost: Optional[int] = Field(None, ge=1)
    cash_value: Optional[float] = Field(None, ge=0)
    discount_pct: Optional[float] = Field(None, ge=0, le=100)
    discount_fixed: Optional[float] = Field(None, ge=0)
    max_redemptions: Optional[int] = Field(None, ge=1)
    valid_from: Optional[str] = None
    valid_until: Optional[str] = None
    active: Optional[bool] = None
    store_id: Optional[str] = None


def _reward_db():
    try:
        from database.connection import get_db
        return get_db().db
    except Exception:
        return None


@router.get("/rewards")
async def list_rewards(
    store_id: Optional[str] = Query(None),
    active_only: bool = Query(True),
    limit: int = Query(100, le=500),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """List the reward catalog (visible to all authenticated staff)."""
    db = _reward_db()
    if db is None:
        return {"rewards": [], "total": 0}
    query: Dict[str, Any] = {}
    if store_id:
        query["store_id"] = store_id
    if active_only:
        query["active"] = True
    rewards = list(db.get_collection("loyalty_rewards").find(query).sort("point_cost", 1).limit(limit))
    for r in rewards:
        r.pop("_id", None)
    return {"rewards": rewards, "total": len(rewards)}


@router.post("/rewards")
async def create_reward(
    req: RewardCreate,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Create a new loyalty reward (ADMIN/AREA_MANAGER/STORE_MANAGER)."""
    if not any(role in (current_user.get("roles") or []) for role in ("SUPERADMIN", *_REWARD_CATALOG_ROLES)):
        raise HTTPException(status_code=403, detail="Insufficient permissions")
    db = _reward_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    reward_id = f"RWD-{datetime.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:8].upper()}"
    doc = {
        "reward_id": reward_id,
        "name": req.name,
        "type": req.type,
        "description": req.description,
        "point_cost": req.point_cost,
        "cash_value": req.cash_value,
        "discount_pct": req.discount_pct,
        "discount_fixed": req.discount_fixed,
        "max_redemptions": req.max_redemptions,
        "redemption_count": 0,
        "valid_from": req.valid_from,
        "valid_until": req.valid_until,
        "active": req.active,
        "store_id": req.store_id,
        "created_by": current_user.get("user_id", "unknown"),
        "created_at": utc_now_iso(),
        "updated_at": utc_now_iso(),
    }
    db.get_collection("loyalty_rewards").insert_one(doc)
    _audit("loyalty.reward.create", current_user, {"name": req.name, "type": req.type}, reward_id)
    doc.pop("_id", None)
    return {"message": "Reward created", "reward": doc}


@router.get("/rewards/{reward_id}")
async def get_reward(
    reward_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Fetch a single reward from the catalog."""
    db = _reward_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    doc = db.get_collection("loyalty_rewards").find_one({"reward_id": reward_id})
    if not doc:
        raise HTTPException(status_code=404, detail="Reward not found")
    doc.pop("_id", None)
    return doc


@router.put("/rewards/{reward_id}")
async def update_reward(
    reward_id: str,
    req: RewardUpdate,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Update a reward entry (ADMIN/AREA_MANAGER/STORE_MANAGER)."""
    if not any(role in (current_user.get("roles") or []) for role in ("SUPERADMIN", *_REWARD_CATALOG_ROLES)):
        raise HTTPException(status_code=403, detail="Insufficient permissions")
    db = _reward_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    doc = db.get_collection("loyalty_rewards").find_one({"reward_id": reward_id})
    if not doc:
        raise HTTPException(status_code=404, detail="Reward not found")
    updates = req.model_dump(exclude_unset=True, exclude_none=True)
    if not updates:
        doc.pop("_id", None)
        return doc
    updates["updated_at"] = utc_now_iso()
    db.get_collection("loyalty_rewards").update_one({"reward_id": reward_id}, {"$set": updates})
    _audit("loyalty.reward.update", current_user, {"fields": list(updates.keys())}, reward_id)
    fresh = db.get_collection("loyalty_rewards").find_one({"reward_id": reward_id})
    fresh.pop("_id", None)
    return {"message": "Reward updated", "reward": fresh}


@router.delete("/rewards/{reward_id}")
async def delete_reward(
    reward_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Delete a reward from the catalog (ADMIN/SUPERADMIN only)."""
    if not _is_admin(current_user):
        raise HTTPException(status_code=403, detail="ADMIN or SUPERADMIN required")
    db = _reward_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    doc = db.get_collection("loyalty_rewards").find_one({"reward_id": reward_id})
    if not doc:
        raise HTTPException(status_code=404, detail="Reward not found")
    db.get_collection("loyalty_rewards").delete_one({"reward_id": reward_id})
    _audit("loyalty.reward.delete", current_user, {"name": doc.get("name")}, reward_id)
    return {"message": "Reward deleted", "reward_id": reward_id}


# ============================================================================
# Internal hook -- called by orders.py
# ============================================================================


def earn_for_order_internal(
    customer_id: Optional[str],
    order_id: str,
    items: Optional[List[Dict[str, Any]]],
    rupee_value: float,
    user_id: Optional[str] = None,
    store_id: Optional[str] = None,
    cart_discount_percent: float = 0.0,
) -> Dict[str, Any]:
    """Fire-and-forget earn invocation from the order-create path.

    Always returns a dict — never raises. Wrapped in try/except by the
    caller anyway, but every internal call is also caught here so we
    never bubble a stack trace to the order response.
    """
    if not customer_id:
        return {"awarded": 0, "skipped_reason": "no_customer"}
    try:
        accounts = get_loyalty_account_repository()
        txns = get_loyalty_transaction_repository()
        if accounts is None or txns is None:
            return {"awarded": 0, "skipped_reason": "no_db"}

        settings = _settings_safe()
        if not settings.get("enabled", True):
            return {"awarded": 0, "skipped_reason": "loyalty_disabled"}

        # Fast-path idempotency read (the atomic claim below is the real guard).
        if order_id and txns.has_earn_for_order(customer_id, order_id):
            return {"awarded": 0, "skipped_reason": "already_earned"}

        account = accounts.find_or_create(customer_id)
        result = calc_earn_points(
            rupee_value,
            items or [],
            account.get("tier", "BRONZE"),
            settings,
            cart_discount_percent=cart_discount_percent,
        )
        points = int(result.get("points") or 0)
        if points <= 0:
            return {"awarded": 0, "skipped_reason": result.get("skipped_reason")}

        txn_id = str(uuid.uuid4())
        # ATOMIC IDEMPOTENT EARN: write the EARN row only if (customer, order)
        # has none; a racing caller gets None and we skip the balance bump, so
        # the order earns exactly once even under concurrency (same guard as the
        # POST /earn endpoint + redeem's atomic debit).
        claimed = txns.claim_earn_for_order(
            customer_id,
            order_id,
            {
                "txn_id": txn_id,
                "customer_id": customer_id,
                "type": "EARN",
                "points": points,
                "rupee_value": float(rupee_value or 0.0),
                "order_id": order_id,
                "reason": f"Order {order_id}",
                "expires_at": expiry_for_earn(settings),
                "tier_at_earn": result.get("tier_at_earn"),
                "tier_multiplier": result.get("tier_multiplier"),
                "store_id": store_id,
                "created_by": user_id,
                "created_at": utc_now_naive(),
            },
        )
        if claimed is None:
            return {"awarded": 0, "skipped_reason": "already_earned"}
        new_lifetime = int(account.get("lifetime_earned", 0)) + points
        new_tier = compute_tier(new_lifetime, settings)
        accounts.adjust_balance(
            customer_id,
            delta_points=points,
            delta_lifetime_earned=points,
            new_tier=new_tier if new_tier != account.get("tier") else None,
        )
        return {"awarded": points, "txn_id": txn_id, "tier": new_tier}
    except Exception as exc:
        logger.warning("earn_for_order_internal failed: %s", exc)
        return {"awarded": 0, "skipped_reason": "error", "error": str(exc)}


# Ledger fields that tag an ADJUST row as "this row already reversed the
# loyalty of some order". `return_id` is the returns flow (BUG-099);
# `cancel_of_order_id` is the order-cancel flow (F4). `reversal_of_order_id` is
# the CANONICAL one written by BOTH flows -- the per-flow ids stay for audit and
# per-retry idempotency, but the ORDER is what must only ever be reversed once.
_REVERSAL_MARKER_FIELDS = ("return_id", "cancel_of_order_id")
_REVERSAL_ORDER_FIELD = "reversal_of_order_id"
def _read_order_ledger(txns, customer_id: str, order_id: str, account: Dict[str, Any]):
    """Every ledger row for (customer, order), plus whether the read SUCCEEDED.

    Two problems with `find_for_customer(customer_id, limit=1000)`:
      * it swallows every driver error and returns [], so a read blip is
        indistinguishable from "this order earned nothing" -- and the reversal
        then reports ok=True / clawed 0 / no failure flag;
      * the hard limit=1000 silently truncates a long-lived customer's ledger,
        so an old order's EARN row can fall off the end and never be clawed.

    Preferred path is a direct order-scoped query through the collection: it
    cannot truncate, and a driver error RAISES so we can report it. Falls back
    to the repo method, where an empty ledger for an account that has earned in
    its lifetime is treated as a failed read rather than an empty one.
    """
    coll = getattr(txns, "collection", None)
    if coll is not None:
        try:
            rows = list(coll.find({"customer_id": customer_id, "order_id": order_id}))
            return rows, True
        except Exception as exc:  # noqa: BLE001
            logger.warning("order-scoped ledger read failed: %s", exc)
            return [], False
    try:
        rows = txns.find_for_customer(customer_id, limit=1000)
    except Exception as exc:  # noqa: BLE001
        logger.warning("ledger read raised: %s", exc)
        return [], False
    if not rows and int(account.get("lifetime_earned", 0) or 0) > 0:
        # The account has demonstrably earned before, so an empty ledger is a
        # swallowed read error, not an empty history.
        return [], False
    return rows, True


_APPLIED_REVERSALS = "applied_reversals"


def _apply_reversal_balance(
    accounts,
    customer_id: str,
    txn_id: str,
    net_delta: int,
    earned: int,
    redeemed: int,
    new_tier: Optional[str],
):
    """Move the balance for reversal `txn_id`. EXACTLY ONCE, BY CONSTRUCTION.

    Returns (status, doc) where status is one of:
      "applied"          -- this call moved the money
      "already_applied"  -- some earlier call moved it; this call did nothing
      "underflow"        -- the balance no longer covers the clawback
      "failed"           -- the write itself errored
      "unguarded"        -- no collection available (test/legacy shape only)

    THE WHOLE DESIGN IS THE FILTER. `applied_reversals: {"$ne": txn_id}` makes
    the same reversal id unable to apply twice under ANY interleaving, and
    `$addToSet` records it in the SAME atomic write. That replaces four rounds of
    verify-after-the-fact machinery -- the tri-state landed check, the
    exact-equality already-landed comparison, the incomplete-marker flag and the
    verification_unknown trap -- all of which tried to PROVE a write landed
    afterwards. A matched filter IS the proof, and an unmatched one is equally
    definitive: re-read the doc and the array says which case it was.

    Why the old approach could not work: the marker was written BEFORE the money
    moved and cleared only after, so for that whole window a marker mid-flight
    was indistinguishable from one whose money never landed -- and two workers
    (Dockerfile runs --workers 4) both applied the same $inc. The exact-equality
    fallback only held while the account was frozen; any ordinary earn between
    failure and retry defeated it.

    The underflow guard rides in the same filter for a negative delta, so a
    concurrent redeem cannot drive balance_points negative.
    """
    coll = getattr(accounts, "collection", None)
    updater = getattr(coll, "find_one_and_update", None) if coll is not None else None
    if not callable(updater):
        # No atomic surface (a hand-rolled fake). Best effort, clearly labelled;
        # production always has a real collection via BaseRepository.
        try:
            updated = accounts.adjust_balance(
                customer_id,
                delta_points=net_delta,
                delta_lifetime_earned=-earned,
                delta_lifetime_redeemed=-redeemed,
                new_tier=new_tier,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("adjust_balance raised: %s", exc)
            return "failed", None
        logger.warning(
            "loyalty reversal %s applied WITHOUT the exactly-once guard "
            "(no collection on the account repo)", txn_id,
        )
        return "unguarded", updated

    flt: Dict[str, Any] = {
        "customer_id": customer_id,
        _APPLIED_REVERSALS: {"$ne": txn_id},
    }
    if net_delta < 0:
        flt["balance_points"] = {"$gte": abs(int(net_delta))}
    inc: Dict[str, Any] = {}
    if net_delta:
        inc["balance_points"] = net_delta
    if earned:
        inc["lifetime_earned"] = -earned
    if redeemed:
        inc["lifetime_redeemed"] = -redeemed
    set_block: Dict[str, Any] = {"updated_at": utc_now_naive()}
    if new_tier:
        set_block["tier"] = new_tier
    update: Dict[str, Any] = {
        "$addToSet": {_APPLIED_REVERSALS: txn_id},
        "$set": set_block,
    }
    if inc:
        update["$inc"] = inc
    try:
        doc = updater(flt, update)
    except Exception as exc:  # noqa: BLE001
        logger.error("guarded reversal write failed: %s", exc)
        return "failed", None
    if doc is not None:
        # find_one_and_update returns the PRE-image; report the post-state.
        after = dict(doc)
        after["balance_points"] = int(doc.get("balance_points", 0)) + net_delta
        after["lifetime_earned"] = int(doc.get("lifetime_earned", 0)) - earned
        after["lifetime_redeemed"] = int(doc.get("lifetime_redeemed", 0)) - redeemed
        return "applied", after
    # No match. Two possibilities, and the array tells us which -- no inference.
    try:
        current = accounts.find_by_id(customer_id) or {}
    except Exception:  # noqa: BLE001
        current = {}
    if txn_id in (current.get(_APPLIED_REVERSALS) or []):
        return "already_applied", current
    return "underflow", current


def _ensure_reversal_applied(
    accounts, marker: Dict[str, Any], account: Dict[str, Any]
) -> Dict[str, Any]:
    """Make sure the money for an EXISTING reversal marker has moved.

    Safe to call any number of times, from any worker, at any point in another
    worker's flow -- that is the entire benefit of keying the write on the
    marker's txn_id. There is nothing to detect and nothing to prove: re-issuing
    the guarded write either applies the outstanding delta or matches nothing.

    This replaces the repair door, which had to guess whether a flagged marker
    was mid-flight or genuinely stranded and got it wrong in both directions.
    """
    txn_id = marker.get("txn_id")
    customer_id = marker.get("customer_id") or ""
    if not txn_id or not customer_id:
        return {"ok": True, "already_reversed": True}

    # PRE-GUARD MARKER -- written by the code running in production TODAY, whose
    # money already moved through adjust_balance and which never touched the
    # account's applied_reversals array.
    #
    # This is the one shape the exactly-once guard cannot see. `$ne` on a
    # MISSING field MATCHES in Mongo, and it matches an EMPTY array just the
    # same, because the guard keys on membership of THIS marker's txn_id. So
    # every legacy marker looks unapplied forever: re-issuing the write would
    # claw a second time (a REGRESSION -- main returns already_reversed with no
    # money move), or, when the $gte guard refuses, report
    # unapplied_reversal=True on every retry of a reversal that main already
    # completed, permanently wedging the cancel retry door open.
    #
    # Detected by SHAPE, not by a backfill: a marker missing this PR's own
    # fields predates the guard. A backfill alone cannot work -- old and new
    # workers coexist during a rolling deploy, so a legacy marker can be written
    # AFTER the migration runs. The shape guard needs no migration and no
    # ordering constraint, and it fails in the safe direction this PR chose:
    # never move money we cannot prove is outstanding.
    if _REVERSAL_ORDER_FIELD not in marker or "reversed_earn_points" not in marker:
        logger.info(
            "loyalty reversal %s predates the exactly-once guard "
            "(cust=%s order=%s) -- its money moved under the old path; "
            "not re-issuing",
            txn_id, customer_id, marker.get("order_id"),
        )
        return {
            "ok": True,
            "already_reversed": True,
            "pre_guard_marker": True,
            "txn_id": txn_id,
        }
    net_delta = int(marker.get("points") or 0)
    earned = int(marker.get("reversed_earn_points") or 0)
    redeemed = int(marker.get("reversed_redeem_points") or 0)

    new_tier = None
    if marker.get("recompute_tier"):
        try:
            settings = _settings_safe()
            lifetime_after = max(0, int(account.get("lifetime_earned", 0)) - earned)
            recomputed = compute_tier(lifetime_after, settings)
            if recomputed != account.get("tier"):
                new_tier = recomputed
        except Exception as exc:  # noqa: BLE001
            logger.warning("reversal tier recompute skipped: %s", exc)

    status, _doc = _apply_reversal_balance(
        accounts, customer_id, txn_id, net_delta, earned, redeemed, new_tier
    )
    out: Dict[str, Any] = {"ok": True, "already_reversed": True, "txn_id": txn_id}
    if status == "applied":
        # The earlier attempt never moved the money; this one did.
        logger.warning(
            "completed a previously-unapplied loyalty reversal %s (cust=%s)",
            txn_id, customer_id,
        )
        out["completed_now"] = True
        out["earned_clawed"] = earned
        out["redeemed_restored"] = redeemed
        out["net_delta"] = net_delta
    elif status in ("underflow", "failed"):
        # STILL unresolved -- and we say so, every time, instead of reporting a
        # cheerful already_reversed that erases the only reconciliation signal.
        logger.error(
            "loyalty reversal %s is STILL UNAPPLIED (cust=%s status=%s)",
            txn_id, customer_id, status,
        )
        return {
            "ok": False,
            "reason": "balance_underflow" if status == "underflow" else
                      "balance_update_failed",
            "unapplied_reversal": True,
            "txn_id": txn_id,
            "net_delta": net_delta,
        }
    return out


def _restore_late_debit(
    accounts, txns, customer_id: str, order_id: str, ledger: List[Dict[str, Any]], claim: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """Hand back a bill debit no reversal counted: it landed after the cancel's
    reversal was written, so that reversal's marker would otherwise short-circuit
    every later call and strand the points.

    Exactly once by its own key: the row's _id and the applied_reversals guard
    both derive from the debit's txn_id. The row deliberately carries no
    reversal-marker field -- it is an addition to the order's one reversal, not
    a second one -- and no `redeem_txn_ids`, so a call that finds the row but not
    the money re-issues the guarded write. None when nothing is outstanding.
    """
    txn_id = claim.get("txn_id")
    _complete_redeem_row(txns, customer_id, order_id, claim)
    if any(txn_id in (t.get("redeem_txn_ids") or []) for t in ledger):
        return None
    points = abs(int(claim.get("delta") or 0))
    restore_id = f"redeem-restore:{txn_id}"
    try:
        saved = _save_redeem_row(txns, {
            "txn_id": restore_id,
            "customer_id": customer_id,
            "type": "ADJUST",
            "points": points,
            "order_id": order_id,
            "reason": f"Restore {points} redeemed on cancelled order {order_id}",
            "created_at": utc_now_naive(),
        })
    except Exception as exc:  # noqa: BLE001
        logger.error("late redeem restore row failed: %s", exc)
        saved = None
    if saved is None:
        return {"ok": False, "reason": "marker_write_failed"}
    status, _doc = _apply_reversal_balance(
        accounts, customer_id, restore_id, points, 0, points, None
    )
    if status == "failed":
        return {"ok": False, "reason": "balance_update_failed", "unapplied_reversal": True}
    # Only the call that moved the points says so: this step re-runs on every
    # sweep tick, and each answer here becomes a reversal_reconciled audit row.
    return {"redeemed_restored": points} if status == "applied" else None


def points_for_rupees(rupees: float, points: int, value: float) -> int:
    """THE conversion of a bill's points-paid rupees into its points (owner
    2026-11-09): at the bill's OWN redemption rate (``value`` rupees bought
    ``points``), half up. Rate 1 when the redemption carries no rupee value.
    returns._points_paid_share prices a return's share through here and the
    reversal gives back exactly the points it names."""
    from decimal import ROUND_HALF_UP, Decimal

    amount = Decimal(str(rupees or 0))
    if points > 0 and value > 0:
        amount = amount * int(points) / Decimal(str(value))
    return int(amount.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _bill_redeemed(rows: List[Dict[str, Any]], order_id: str, claim: Optional[Dict[str, Any]] = None):
    """(points, rupees) the bill redeemed: its REDEEM rows, plus the debit on the
    account when its row is missing."""
    rows = [t for t in rows if t.get("order_id") == order_id and t.get("type") == "REDEEM"]
    points = sum(int(t.get("points") or 0) for t in rows)
    value = sum(float(t.get("rupee_value") or 0) for t in rows)
    if claim and claim.get("txn_id") not in {t.get("txn_id") for t in rows}:
        points += abs(int(claim.get("delta") or 0))
        value += float(claim.get("rupee_value") or 0)
    return points, round(value, 2)


def bill_redemption(order_id: str):
    """(points, rupees) a bill redeemed, read from its REDEEM rows. Raises when
    the ledger cannot be read; (0, 0.0) when there is no loyalty store."""
    txns = get_loyalty_transaction_repository()
    coll = getattr(txns, "collection", None)
    if coll is None or not order_id:
        return 0, 0.0
    return _bill_redeemed(list(coll.find({"order_id": order_id, "type": "REDEEM"})), order_id)


_RETURN_RESTORE = "return_restore_of"


def _restore_return_share(
    accounts, txns, customer_id: str, order_id: str, ledger: List[Dict[str, Any]],
    claim: Optional[Dict[str, Any]], return_id: str, rupees: float,
) -> Optional[Dict[str, Any]]:
    """A LATER return of the bill (another return already wrote the bill's one
    reversal and its order-wide earn claw): give back THIS return's points-paid
    share as points, exactly once (owner 2026-11-09). Its own row, keyed by the
    return; the applied_reversals guard on that key moves the points once. The
    row carries no reversal-marker field, so it is never read as the bill's
    reversal. Capped at what the bill redeemed and no reversal gave back yet.
    None when nothing is owed."""
    txn_id = f"return-restore:{return_id}"
    row = next((t for t in ledger if t.get("txn_id") == txn_id), None)
    if row is None:
        redeemed, value = _bill_redeemed(ledger, order_id, claim)
        given = sum(int(t.get("reversed_redeem_points") or 0) for t in ledger
                    if t.get("type") == "ADJUST" and t.get(_REVERSAL_ORDER_FIELD) == order_id)
        given += sum(int(t.get("points") or 0) for t in ledger if t.get(_RETURN_RESTORE))
        points = max(0, min(points_for_rupees(rupees, redeemed, value), redeemed - given))
        if points <= 0:
            return None
        try:
            row = _save_redeem_row(txns, {
                "txn_id": txn_id,
                "customer_id": customer_id,
                "type": "ADJUST",
                "points": points,
                "order_id": order_id,
                _RETURN_RESTORE: return_id,
                "reason": f"Return {return_id}: restore {points} redeemed on order {order_id}",
                "created_at": utc_now_naive(),
            })
        except Exception as exc:  # noqa: BLE001
            logger.error("return restore row failed: %s", exc)
            row = None
        if row is None:
            return {"ok": False, "reason": "marker_write_failed"}
    points = int(row.get("points") or 0)
    status, _doc = _apply_reversal_balance(accounts, customer_id, txn_id, points, 0, points, None)
    if status in ("failed", "underflow"):
        return {"ok": False, "reason": "balance_update_failed", "unapplied_reversal": True}
    return {"redeemed_restored": points} if status in ("applied", "unguarded") else None


def _earn_claw_id(customer_id: str, order_id: str, net: int) -> str:
    """The id of the step that takes a bill's earn down from `net`, whichever door
    takes it: an edit's claw or a full reversal (cancel / return). Both doors key
    their row on it, so two that read the same ledger collide on one _id and the
    loser reads again: the earn is taken once, never by both (round 11)."""
    return f"earnclaw:{customer_id}:{order_id}:{net}"


def _reverse_order_loyalty(**kw) -> Dict[str, Any]:
    """A pass that lost its claw step to an edit's claw reads again (see
    _earn_claw_id); bounded, and an unfinished one is not ok (flagged)."""
    for _ in range(_REGATE_PASSES):
        out = _reverse_order_loyalty_pass(**kw)
        if not out.get("retry"):
            return out
    return {"ok": False, "reason": "reversal_not_settled"}


def _reverse_order_loyalty_pass(
    *,
    order_id: str,
    customer_id: str,
    marker_field: str,
    marker_value: str,
    reason_prefix: str,
    extra_marker: Optional[Dict[str, Any]] = None,
    block_on_any_prior_reversal: bool = False,
    recompute_tier: bool = False,
    restore_rupees: Optional[float] = None,
) -> Dict[str, Any]:
    """Shared engine behind reverse_for_return (returns) and reverse_for_cancel
    (order cancel): claw back the points EARNED on `order_id` and restore the
    points REDEEMED on it.

    The balance + both lifetime counters move in a SINGLE atomic adjust_balance
    ($inc), and the result is VERIFIED (adjust_balance cannot raise). Never
    raises -- always returns a dict; the caller decides how to surface a failure.

    IDEMPOTENCY, in two independent layers:
      * the ADJUST ledger row tagged ``{marker_field: marker_value}`` is written
        FIRST, against a partial-unique index, so only one caller ever mints a
        reversal for a given return / cancelled order; and
      * the BALANCE MOVE itself is keyed on that row's ``txn_id`` via
        ``applied_reversals`` (see _apply_reversal_balance), so the same
        reversal cannot apply twice under ANY interleaving.
    The second layer is what makes "marker written, money not moved" a
    self-healing state rather than a puzzle: any later call simply re-issues the
    same guarded write, which applies the outstanding delta or matches nothing.

    ``block_on_any_prior_reversal`` treats a reversal written by ANY flow for
    this ORDER as done, so neither cancel-after-return nor a second partial
    return can claw the same points twice.

    ``restore_rupees`` (returns, owner 2026-11-09): give back only THIS
    return's points-paid share, in points at the bill's own rate -- the share
    returns._points_paid_share held back from the money -- instead of the whole
    redemption. The first return's marker carries its share beside the
    order-wide earn claw; a later return restores its share on its own row
    (_restore_return_share). None: the whole redemption (a cancel, or a bill
    whose points never paid a LOYALTY tender).

    ``recompute_tier`` is OPT-IN and belongs to the CANCEL flow only. A cancel
    un-does the whole order, so the tier it bought must come back down. A RETURN
    must NOT move the tier: origin/main's reverse_for_return passed no new_tier,
    and because the return claw is order-wide rather than line-proportional, one
    partial return of a multi-line order would otherwise demote a legitimately
    held tier and permanently cut the customer's earn multiplier.

    buy -> earn 100 / redeem 50, then reverse:
      net balance delta = redeemed(50) - earned(100) = -50 (claw 50 net),
      lifetime_earned -= 100, lifetime_redeemed -= 50.
    """
    accounts = get_loyalty_account_repository()
    txns = get_loyalty_transaction_repository()
    if accounts is None or txns is None:
        return {"ok": False, "reason": "loyalty_db_unavailable"}
    try:
        account = _read_account(accounts, customer_id)
    except Exception as exc:  # noqa: BLE001
        # UNKNOWN is not EMPTY: the debit that says what this bill redeemed lives
        # on this account, so nothing may be concluded -- or written -- without it.
        logger.error(
            "%s account read FAILED for cust=%s order=%s -- refusing to reverse "
            "on an unreadable account: %s",
            reason_prefix, customer_id, order_id, exc,
        )
        return {"ok": False, "reason": "account_read_failed"}
    ledger, read_ok = _read_order_ledger(txns, customer_id, order_id, account)
    if not read_ok:
        # DISTINGUISHABLE from "no loyalty rows". find_for_customer swallows
        # every driver error and returns [], so a transient read blip used to
        # look like an order that simply earned nothing: ok=True, clawed 0,
        # loyalty_reversal_failed=False -- leaving the customer holding
        # redeemable points on a cancelled order with no flag and no retry
        # signal. That is the exact farm-and-cancel hole this reversal exists
        # to close, so it must fail LOUD.
        logger.error(
            "%s ledger read FAILED for cust=%s order=%s -- refusing to reverse "
            "on an unreadable ledger",
            reason_prefix, customer_id, order_id,
        )
        return {"ok": False, "reason": "ledger_read_failed"}

    # The DEBIT on the account, not the ledger, is the truth of what this order
    # redeemed: its row can be missing (write failed, press died) with the
    # points gone, and a ledger-only total would restore nothing.
    claim = _redeem_claim(account, _redeem_key(order_id))

    # Idempotency. A prior reversal row short-circuits -- but we ALWAYS re-issue
    # its guarded balance write first. That is free (the applied_reversals guard
    # makes it a no-op when the money already moved) and it is what finishes a
    # reversal whose marker landed but whose money did not. No flag to inspect,
    # no mid-flight-vs-stranded guess to get wrong.
    for row in ledger:
        if row.get("type") != "ADJUST":
            continue
        same_marker = row.get(marker_field) == marker_value
        same_order = (
            block_on_any_prior_reversal
            and row.get("order_id") == order_id
            and (
                row.get(_REVERSAL_ORDER_FIELD) == order_id
                or any(row.get(f) for f in _REVERSAL_MARKER_FIELDS)
            )
        )
        if not (same_marker or same_order):
            continue
        out = _ensure_reversal_applied(accounts, row, account)
        # `same_order` without `same_marker` is the guard that stops a SECOND
        # PARTIAL RETURN (different return_id, different unique key, no index
        # collision) from reversing the WHOLE order again.
        if out.get("ok") and not same_marker:
            out["reversed_by"] = next(
                (f for f in _REVERSAL_MARKER_FIELDS if row.get(f)),
                _REVERSAL_ORDER_FIELD,
            )
        # Cancel only: a cancel un-does the whole bill, a return's order-wide
        # claw must not grow after the fact.
        if out.get("ok") and claim and marker_field == "cancel_of_order_id":
            out.update(
                _restore_late_debit(accounts, txns, customer_id, order_id, ledger, claim) or {}
            )
        # A later return of the bill: the earn claw is done, its own share is not.
        if out.get("ok") and restore_rupees is not None and not same_marker and row.get("return_id"):
            out.update(_restore_return_share(accounts, txns, customer_id, order_id, ledger, claim,
                                             marker_value, restore_rupees) or {})
        return out

    earned = sum(
        int(t.get("points") or 0)
        for t in ledger
        if t.get("order_id") == order_id and t.get("type") == "EARN"
    )
    # Edit-regate claws (negative ADJUST rows) already took part of this
    # order's earn back; a full reversal must claw only the REMAINDER, or a
    # cancel after an edit-regate double-claws (and double-decrements
    # lifetime_earned, and can refuse on a spurious underflow).
    _regate_claw = sum(
        int(t.get("points") or 0)
        for t in ledger
        if t.get("type") == "ADJUST"
        and t.get("edit_regate_of_order_id") == order_id
    )
    earned = max(0, earned + _regate_claw)
    redeem_rows = [
        t for t in ledger if t.get("order_id") == order_id and t.get("type") == "REDEEM"
    ]
    redeemed = sum(int(t.get("points") or 0) for t in redeem_rows)
    redeem_txn_ids = [t.get("txn_id") for t in redeem_rows]
    if claim and claim.get("txn_id") not in redeem_txn_ids:
        _complete_redeem_row(txns, customer_id, order_id, claim)
        redeemed += abs(int(claim.get("delta") or 0))
        redeem_txn_ids.append(claim.get("txn_id"))
    # A refund that gave back its share on its own row before any reversal
    # (the Shopify refund door, restore_return_points): never handed back twice.
    redeemed = max(0, redeemed - sum(int(t.get("points") or 0) for t in ledger
                                     if t.get("type") == "ADJUST" and t.get(_RETURN_RESTORE)))
    if restore_rupees is not None:
        # The bill's OWN rate (its whole redemption, unreduced) -- the rate
        # returns._points_paid_share held the rupees back at; the reduced total
        # above is only the cap.
        redeemed = max(0, min(redeemed, points_for_rupees(
            restore_rupees, *_bill_redeemed(redeem_rows, order_id, claim))))
    if earned <= 0 and redeemed <= 0:
        return {"ok": True, "earned_clawed": 0, "redeemed_restored": 0, "net_delta": 0}

    # (account was read above, before the ledger, so the read-failure heuristic
    # could compare the ledger against lifetime_earned.)
    balance_before = int(account.get("balance_points", 0))
    net_delta = redeemed - earned  # claw earned, restore redeemed
    if balance_before + net_delta < 0:
        # The clawback would drive the balance negative (the earned points were
        # already spent on a LATER order). Do NOT silently clamp -- escalate so a
        # human reconciles; the caller flags the doc for retry.
        logger.error(
            "%s BALANCE UNDERFLOW cust=%s order=%s ref=%s balance=%s net_delta=%s",
            reason_prefix, customer_id, order_id, marker_value,
            balance_before, net_delta,
        )
        return {"ok": False, "reason": "balance_underflow",
                "balance": balance_before, "net_delta": net_delta}

    # ATOMIC CLAIM (panel must-fix 2). The ledger scan above is ADVISORY only --
    # it is a check-then-write and two concurrent cancels can both pass it. The
    # authoritative guard is the INSERT: the marker row is written with
    # raise_on_duplicate=True against the partial UNIQUE index on
    # (customer_id, <marker_field>) for type=ADJUST (database/connection.py), so
    # exactly ONE of two racing reversals can insert. The loser gets
    # DuplicateKeyError and returns already_reversed BEFORE touching the balance.
    #
    # This is what stops the two-way money bug: without it, two concurrent
    # cancels of a redeem-only order DOUBLE-RESTORE (minting redeemable rupees)
    # and of an earned order DOUBLE-CLAW (burning the customer's points).
    # Marker-before-balance also means the only partial-failure mode is "marker
    # written, balance not moved" -- we fail toward NOT clawing (customer keeps
    # their points) and the caller flags the doc for reconciliation.
    # An earn to claw takes the shared claw step id, so an edit's claw that read
    # the same ledger collides with this row (and this one with it).
    txn_id = _earn_claw_id(customer_id, order_id, earned) if earned > 0 else str(uuid.uuid4())
    marker: Dict[str, Any] = {
        "txn_id": txn_id,
        "customer_id": customer_id,
        "type": "ADJUST",
        "points": net_delta,
        "order_id": order_id,
        marker_field: marker_value,
        # CANONICAL per-ORDER key, written by BOTH flows and backed by its own
        # partial-unique index. The per-flow ids remain the per-retry key; this
        # one is what makes "this order's loyalty has been reversed" a single
        # fact that a second partial return cannot side-step.
        _REVERSAL_ORDER_FIELD: order_id,
        # The two lifetime deltas, so a re-issued guarded write can reconstruct
        # the exact $inc without re-deriving it from a ledger that has moved on.
        "reversed_earn_points": earned,
        "reversed_redeem_points": redeemed,
        # Which debits this reversal hands back, so one that lands later is
        # told apart (see _restore_late_debit).
        "redeem_txn_ids": redeem_txn_ids,
        # Whether THIS flow owns the tier, so a completion applies the same tier
        # rule the primary path did (a cancel drops the tier, a return does not).
        "recompute_tier": bool(recompute_tier),
        # Diagnostics only -- nothing branches on these. Exactly-once is
        # enforced by the applied_reversals guard on the ACCOUNT, not by
        # comparing the account against a remembered snapshot (any ordinary earn
        # between failure and retry defeats that comparison).
        "balance_before": balance_before,
        "reason": (
            f"{reason_prefix}: claw {earned} earned + restore {redeemed} "
            f"redeemed on order {order_id}"
        ),
        "created_at": utc_now_naive(),
    }
    if extra_marker:
        marker.update(extra_marker)
    try:
        claimed = txns.create(marker, raise_on_duplicate=True)
    except Exception as exc:  # noqa: BLE001
        if exc.__class__.__name__ == "DuplicateKeyError":
            if earned > 0:
                # The claw step may have gone to an edit's claw, not a reversal:
                # read again (a reversal row then short-circuits above).
                return {"ok": False, "retry": True}
            # A concurrent reversal won the claim. Do NOT move the balance.
            logger.info(
                "%s lost the reversal claim race (already reversed) cust=%s",
                reason_prefix, customer_id,
            )
            return {"ok": True, "already_reversed": True, "raced": True}
        logger.error("%s marker write failed: %s", reason_prefix, exc)
        return {"ok": False, "reason": "marker_write_failed", "error": str(exc)}
    if claimed is None:
        # create() fail-soft-returned None (write rejected without raising) --
        # we do NOT hold the claim, so we must not move money.
        logger.error("%s marker write returned no row; skipping balance move",
                     reason_prefix)
        return {"ok": False, "reason": "marker_write_failed"}

    # TIER (panel must-fix 9, corrected): lifetime_earned is being decremented,
    # so for a CANCEL the tier it drives must come back down in the SAME
    # adjust_balance call -- otherwise create-order -> cancel leaves a
    # permanently inflated GOLD/PLATINUM multiplier (1.25x / 1.5x) on every
    # FUTURE genuine purchase.
    #
    # OPT-IN ONLY. Doing this unconditionally silently changed the RETURNS money
    # path, which origin/main never touched: because the return claw is
    # order-wide rather than line-proportional, ONE partial return of a two-line
    # order would demote a legitimately held GOLD to SILVER and permanently cut
    # the customer's earn rate. Returns therefore pass recompute_tier=False.
    new_tier = None
    if recompute_tier:
        try:
            settings = _settings_safe()
            lifetime_after = max(0, int(account.get("lifetime_earned", 0)) - earned)
            recomputed = compute_tier(lifetime_after, settings)
            if recomputed != account.get("tier"):
                new_tier = recomputed
        except Exception as exc:  # noqa: BLE001 -- tier math must never block the claw
            logger.warning("%s tier recompute skipped: %s", reason_prefix, exc)

    status, _updated = _apply_reversal_balance(
        accounts, customer_id, txn_id, net_delta, earned, redeemed, new_tier
    )
    if status == "underflow":
        # A concurrent redeem landed between our read and our write. The guarded
        # filter refused rather than driving the balance negative. The marker
        # stays; any later call re-issues the same guarded write and completes
        # it once the balance can cover it.
        logger.error(
            "%s BALANCE UNDERFLOW AT WRITE (marker %s) cust=%s net_delta=%s",
            reason_prefix, txn_id, customer_id, net_delta,
        )
        return {"ok": False, "reason": "balance_underflow", "net_delta": net_delta}
    if status == "failed":
        logger.error(
            "%s balance write FAILED (marker %s) cust=%s -- the marker stands; "
            "a later call will re-issue the same guarded write",
            reason_prefix, txn_id, customer_id,
        )
        return {"ok": False, "reason": "balance_update_failed"}
    if status == "already_applied":
        # Only reachable if this txn_id somehow already rode a write. Harmless
        # and self-consistent: the money is exactly once applied.
        return {"ok": True, "already_reversed": True, "txn_id": txn_id}

    return {
        "ok": True,
        "tier": new_tier or account.get("tier"),
        "tier_changed": new_tier is not None,
        "earned_clawed": earned,
        "redeemed_restored": redeemed,
        "net_delta": net_delta,
        "txn_id": txn_id,
    }


def _with_effective_discounts(items):
    """Return copies of order lines with effective_discount_percent filled.

    A superadmin items-edit rebuilds lines WITHOUT the create-time stamp
    (rebuild_edited_line consults no catalog by design), so any earn math
    that runs after an edit — POST /earn and the edit re-gate — must
    re-derive the implied discount from the catalog or a typed-below-shelf
    price becomes invisible and points over-credit. Fail toward the explicit
    value (pre-existing blindness) when the product can't be resolved.
    """
    try:
        pr = get_product_repository()
    except Exception:  # noqa: BLE001
        pr = None
    out = []
    for line in items or []:
        line = dict(line)
        if line.get("effective_discount_percent") is None:
            try:
                eff = float(line.get("discount_percent") or 0.0)
            except (TypeError, ValueError):
                eff = 0.0
            pid = str(line.get("product_id") or "")
            if (
                pr is not None
                and pid
                and not pid.startswith(("custom-", "lens-", "lens-sug-"))
            ):
                try:
                    product = pr.find_by_id(pid)
                    if product:
                        eff = max(
                            eff,
                            implied_ceiling_discount(
                                line.get("unit_price"),
                                product.get("mrp"),
                                product.get("offer_price"),
                            ),
                        )
                except Exception:  # noqa: BLE001
                    pass
            line["effective_discount_percent"] = round(eff, 4)
        out.append(line)
    return out


_REGATE_PASSES = 8  # each lost race is one other runner's step; net falls every pass
_CLAW_MOVED = ("applied", "already_applied", "unguarded")


def _regate_pass(order_doc, order_id, customer_id, accounts, txns, user_id) -> Dict[str, Any]:
    """One read-compute-claw step of regate_earn_after_edit. `retry`: another
    runner took this very step first; read again and take the next one."""
    # An unreadable account RAISES (_read_account): never find_or_create's empty
    # seed, which read as "points already spent" (a false underflow task, the
    # claw never taken). Raised, the edit stays owed and the next run claws.
    account = _read_account(accounts, customer_id)
    ledger, read_ok = _read_order_ledger(txns, customer_id, order_id, account)
    if not read_ok:
        logger.error(
            "edit-regate ledger read FAILED cust=%s order=%s -- refusing "
            "to claw on an unreadable ledger", customer_id, order_id,
        )
        return {"ok": False, "reason": "ledger_read_failed"}

    # A step whose row landed but whose balance move did not (lost reply,
    # crash, a loser of the race below) is completed first, by its own id.
    owed = _finish_claws(accounts, customer_id, order_id, ledger, account)
    if owed:
        return owed

    earn_rows = [
        t for t in ledger
        if t.get("order_id") == order_id and t.get("type") == "EARN"
    ]
    earned = sum(int(t.get("points") or 0) for t in earn_rows)
    prior_claw = sum(
        int(t.get("points") or 0)
        for t in ledger
        if t.get("type") == "ADJUST"
        and t.get("edit_regate_of_order_id") == order_id
    )
    # A full reversal (cancel/return) already zeroed this order's loyalty.
    if any(
        t.get("type") == "ADJUST"
        and t.get(_REVERSAL_ORDER_FIELD) == order_id
        for t in ledger
    ):
        return {"ok": True, "clawed": 0, "skipped_reason": "already_reversed"}

    net = earned + prior_claw  # prior_claw rows carry negative points
    if net <= 0:
        return {"ok": True, "clawed": 0, "skipped_reason": "nothing_earned"}

    settings = _settings_safe()
    basis = _earn_basis(order_doc)
    tier = (earn_rows[0].get("tier_at_earn") if earn_rows else None) or (
        account.get("tier", "BRONZE")
    )
    target = int(
        calc_earn_points(
            basis,
            _with_effective_discounts(order_doc.get("items") or []),
            tier,
            settings,
            cart_discount_percent=float(
                order_doc.get("cart_discount_percent") or 0.0
            ),
        ).get("points")
        or 0
    )
    delta = net - min(target, net)  # never credit
    if delta <= 0:
        return {"ok": True, "clawed": 0}

    balance = int(account.get("balance_points", 0))
    if balance < delta:
        # Mirror the full-reversal stance: fail toward NOT clawing and
        # escalate loudly rather than driving the balance negative.
        logger.error(
            "edit-regate BALANCE UNDERFLOW cust=%s order=%s balance=%s "
            "delta=%s -- points already spent; human reconciliation needed",
            customer_id, order_id, balance, delta,
        )
        return {"ok": False, "reason": "balance_underflow",
                "balance": balance, "delta": delta}

    step = f"{customer_id}:{order_id}:{net}"
    txn_id = _earn_claw_id(customer_id, order_id, net)
    try:
        row = txns.create(
            {
                "txn_id": txn_id,
                "customer_id": customer_id,
                "type": "ADJUST",
                "points": -delta,
                "order_id": order_id,
                "edit_regate_of_order_id": order_id,
                "edit_regate_step": step,
                "reason": (
                    f"earn re-gate after order edit: order {order_id} now "
                    f"eligible for {min(target, net)} of {net} earned points"
                ),
                "created_by": user_id,
                "created_at": utc_now_naive(),
            },
            raise_on_duplicate=True,
        )
    except Exception as exc:  # noqa: BLE001
        if exc.__class__.__name__ != "DuplicateKeyError":
            raise
        # Another runner took this very step (an edit's claw, or a cancel /
        # return reversal): its row stands, once. The next pass reads again,
        # completes that row's move if it was lost (or stops at the reversal),
        # and takes this bill's own remaining step (its target may be lower).
        return {"ok": False, "retry": True}
    if row is None:
        return {"ok": False, "reason": "claw_write_failed"}
    status, _ = _apply_reversal_balance(accounts, customer_id, txn_id, -delta, delta, 0, None)
    if status not in _CLAW_MOVED:
        return _claw_owed(customer_id, order_id, txn_id, status, delta)
    return {"ok": True, "clawed": delta, "txn_id": txn_id}


def _finish_claws(accounts, customer_id, order_id, rows, account) -> Optional[Dict[str, Any]]:
    """Move the balance of each recorded claw step of this bill on this
    customer's ledger rows that has not moved yet, by its own id (once). None:
    all moved; otherwise what is still owed."""
    applied = set(account.get(_APPLIED_REVERSALS) or [])
    for row in rows:
        if (row.get("edit_regate_step") and row.get("edit_regate_of_order_id") == order_id
                and row.get("txn_id") not in applied):
            pts = int(row.get("points") or 0)
            status, _ = _apply_reversal_balance(accounts, customer_id, row["txn_id"], pts, -pts, 0, None)
            if status not in _CLAW_MOVED:
                return _claw_owed(customer_id, order_id, row["txn_id"], status, -pts)
    return None


def _finish_moved_off_claws(accounts, txns, order_id: str, customer_id: str) -> Optional[Dict[str, Any]]:
    """D81(2), verifier 11-30: a claw recorded against the customer an edit
    later moved the bill off is still finished -- by its own id, on that
    customer's account -- whoever the bill is for now. The re-gate reads only
    the bill's current customer, so such a row was otherwise never moved.
    Raises on a read error (the edit stays owed)."""
    coll = getattr(txns, "collection", None)
    if coll is None:  # ponytail: a repo with no collection (test shape) cannot list by bill
        return None
    rows = list(coll.find({"edit_regate_of_order_id": order_id,
                           "edit_regate_step": {"$exists": True},
                           "customer_id": {"$ne": customer_id}}))
    for other in sorted({str(r.get("customer_id") or "") for r in rows} - {""}):
        owed = _finish_claws(accounts, other, order_id,
                             [r for r in rows if r.get("customer_id") == other],
                             _read_account(accounts, other))
        if owed:
            return owed
    return None


def _claw_owed(customer_id, order_id, txn_id, status, points) -> Dict[str, Any]:
    """A claw row stands whose balance move has not landed (the write failed, or
    a redeem spent the points between the balance check and the move). Owed,
    never final: the edit stays OPEN and every runner retries the move by its
    id (once), so the ledger never shows a claw the account did not take. An
    underflow also puts a task on the Tasks board (edit_ops._points_task)."""
    logger.error(
        "edit-regate claw %s cust=%s order=%s: balance move %s -- the claw row "
        "stands; the edit stays open until the move lands", txn_id, customer_id, order_id, status,
    )
    return {"ok": False, "reason": f"claw_move_{status}", "txn_id": txn_id, "delta": points,
            "customer_id": customer_id}


# A points task closed by hand waives points: only an admin may close one
# (owner ruling 15 of 11-09 / 2026-11-08 for a reversal's exception, which
# also stops its automatic retry; D81 for the edit's 'not yet taken back' task).
POINTS_UNCLAWED_REF = "order_points_unclawed:"
_EXCEPTION_REF = "loyalty_reversal:"
_EXCEPTION_REFS = (POINTS_UNCLAWED_REF, _EXCEPTION_REF)


def is_loyalty_exception(task: Dict[str, Any]) -> bool:
    """THE loyalty points exception check (both prefixes): closing one waives
    points or their automatic retry, so only an admin may (tasks._ensure_may_close)."""
    return str(task.get("source_ref") or "").startswith(_EXCEPTION_REFS)


def regate_earn_after_edit(
    order_doc: Dict[str, Any],
    user_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Re-run the >=5%/offer earn gate after a discount-changing ORDER EDIT
    and claw back points that are no longer eligible (owner hard rule
    2026-08-30 -- earn fires at create, but a superadmin edit can raise
    discounts afterwards and must not leave pre-gate points standing).

    Delta semantics, not full reversal: recompute what the edited order WOULD
    earn now, compare against the order's net earned-so-far (EARN rows minus
    prior regate claws), and claw only the difference. Never credits -- an
    edit that LOWERS a discount does not mint points retroactively. Repeated
    edits converge (net == target -> no write). Fail-soft: always returns a
    dict, never raises.

    Exactly once per step (Codex r7 P2): the claw row's id is the step it
    takes, ``earnclaw:<customer>:<order>:<net before>`` (_earn_claw_id). Net
    only falls (one EARN per order, claws only), so a step is never taken twice
    legitimately, and two overlapping runners that read the same ledger compute
    the same id: the row is the claim (its _id). A full reversal (cancel /
    return) claims the same id for the earn it takes, so an edit's claw and a
    reversal never both take it (round 11). The loser reads again and takes its own next step,
    because its bill may earn less than the winner's (round 10). The balance
    moves under the row's id through _apply_reversal_balance (applied_reversals),
    so a row whose move was lost is completed by the next call, never repeated;
    until it lands the answer is not ok, and the edit stays OPEN.
    """
    order_id = str(order_doc.get("order_id") or "")
    customer_id = str(order_doc.get("customer_id") or "")
    # Every answer names the customer it is about: the points task closes only
    # for that customer (edit_ops._points_task).
    return {"customer_id": customer_id, **_regate(order_doc, order_id, customer_id, user_id)}


def _regate(order_doc, order_id: str, customer_id: str, user_id) -> Dict[str, Any]:
    try:
        accounts = get_loyalty_account_repository()
        txns = get_loyalty_transaction_repository()
        walk_in = not customer_id or customer_id.startswith(("walkin-", "walk-in"))
        if order_id and accounts is not None and txns is not None:
            owed = _finish_moved_off_claws(accounts, txns, order_id, "" if walk_in else customer_id)
            if owed:
                return owed
        if not order_id or walk_in:
            return {"ok": True, "clawed": 0, "skipped_reason": "no_customer"}
        if accounts is None or txns is None:
            return {"ok": False, "reason": "loyalty_db_unavailable"}
        # A lost step race reads again and takes the next step, so overlapping
        # runners end where a serial order would: net = min(earned, each
        # runner's target), each step once.
        for _ in range(_REGATE_PASSES):
            out = _regate_pass(order_doc, order_id, customer_id, accounts, txns, user_id)
            if not out.get("retry"):
                return out
        return {"ok": False, "reason": "regate_not_settled"}
    except Exception as exc:  # noqa: BLE001
        logger.warning("regate_earn_after_edit failed: %s", exc)
        return {"ok": False, "reason": "error", "error": str(exc)}


def reverse_for_return(
    return_id: str, order_id: str, customer_id: str, points_paid_share: Optional[float] = None,
) -> Dict[str, Any]:
    """Reverse loyalty when goods are returned (BUG-099): claw back the points
    EARNED on the original order and restore the points REDEEMED on it.

    Called by returns.create_return after the atomic qty claim. Idempotent on
    return_id, AND -- since the claw is order-wide, not line-proportional -- on
    the ORDER: partial returns are cumulative by design (returns.py:1524), so a
    SECOND partial return of the same order carries a DIFFERENT return_id, hits
    no unique-index collision, and used to reverse the WHOLE order a second time:
    points MINTED and lifetime_redeemed driven NEGATIVE. block_on_any_prior_
    reversal closes that, backed by the canonical reversal_of_order_id index.

    CHOICE OF FIX (the alternative was making the claw line-proportional and
    keying the marker per line): blocking is the conservative option because it
    preserves origin/main's order-wide claw semantics exactly. Re-proportioning
    the return claw would change what every partial return pays back -- a real
    money-behaviour change, which is precisely the class of regression this round
    is correcting. It belongs in its own PR with the accountant in the room.

    TIER IS NOT RECOMPUTED HERE. origin/main passed no new_tier, and because the
    claw is order-wide, one partial return of a multi-line order would otherwise
    demote a legitimately held tier and permanently cut the earn multiplier.

    POINTS GIVEN BACK (owner 2026-11-09): a partial return gives back points IN
    PROPORTION, cumulative per bill, never more than were spent. On a bill whose
    points paid a LOYALTY tender, ``points_paid_share`` is the share the return
    held back from its money (returns._points_paid_share) and exactly that comes
    back as points, on every return of the bill. None: the whole redemption on
    the bill's first return (no LOYALTY tender, or a return recorded before the
    ruling).
    """
    if not customer_id or not order_id or not return_id:
        return {"ok": False, "reason": "missing_ids"}
    if _is_walk_in(customer_id):
        return {"ok": True, "skipped_reason": "walkin", "earned_clawed": 0}
    waived = _waived_outcome(order_id)
    if waived:
        return waived
    def reverse() -> Dict[str, Any]:
        return _reverse_order_loyalty(
            order_id=order_id,
            customer_id=customer_id,
            marker_field="return_id",
            marker_value=return_id,
            reason_prefix=f"Return {return_id}",
            block_on_any_prior_reversal=True,
            recompute_tier=False,
            restore_rupees=points_paid_share,
        )

    out = reverse()
    # Losing the bill's marker insert settles nothing for THIS return: its
    # points-paid share was held back from its money (review 11-09). The
    # winner's row is in the ledger now, so one more pass takes the marker
    # branch, which restores this return's own share (_restore_return_share).
    # A second lost race is not settled: answer a failure so the return stays
    # flagged and the sweep retries it.
    if out.get("raced"):
        out = reverse()
    return {"ok": False, "reason": "reversal_race_unsettled"} if out.get("raced") else out


def restore_return_points(
    return_id: str, order_id: str, customer_id: Optional[str], points_paid_share: float,
) -> Dict[str, Any]:
    """RESTORE ONLY (the Shopify refund door, review 11-09): give back THIS
    refund's points-paid share as points, exactly once (keyed by the return),
    through the same row and guard a later counter return uses
    (_restore_return_share). The order-wide earn claw is NOT run: that door
    never clawed earn. Never raises."""
    cid = str(customer_id or "").strip()
    if not cid or not order_id or not return_id:
        return {"ok": False, "reason": "missing_ids"}
    if _is_walk_in(cid) or float(points_paid_share or 0) <= 0:
        return {"ok": True, "redeemed_restored": 0}
    try:
        waived = _waived_outcome(order_id)
        if waived:
            return waived
        accounts = get_loyalty_account_repository()
        txns = get_loyalty_transaction_repository()
        if accounts is None or txns is None:
            return {"ok": False, "reason": "loyalty_db_unavailable"}
        account = _read_account(accounts, cid)
        ledger, read_ok = _read_order_ledger(txns, cid, order_id, account)
        if not read_ok:
            return {"ok": False, "reason": "ledger_read_failed"}
        out = _restore_return_share(accounts, txns, cid, order_id, ledger,
                                    _redeem_claim(account, _redeem_key(order_id)),
                                    return_id, float(points_paid_share)) or {}
    except Exception as exc:  # noqa: BLE001
        logger.error("restore_return_points failed for %s: %s", return_id, exc)
        return {"ok": False, "reason": "error", "error": str(exc)}
    return out if out.get("ok") is False else {"ok": True, **out}


def reverse_for_cancel(order_id: str, customer_id: Optional[str]) -> Dict[str, Any]:
    """F4: reverse loyalty when an ORDER IS CANCELLED.

    orders.create_order awards points at CREATE (even on a DRAFT) and cancel had
    NO reversal at all, so a cancelled order left redeemable points behind
    (unfunded discounts, plus a farm-and-cancel vector: big order -> points ->
    cancel -> redeem), while any points the customer REDEEMED against that order
    were silently burned. This claws back the EARN and restores the REDEEM.

    IDEMPOTENT ON THE ORDER: the marker is `cancel_of_order_id == order_id`, so a
    retried cancel (or a cancel racing itself) reverses EXACTLY once -- there is
    no per-cancel id to key on, and the order id is the natural key. It also
    stands down when a RETURN already reversed this order, so the two flows can
    never both claw the same points.

    Walk-in pseudo-customers never earn, so they are skipped. Never raises.
    """
    if not order_id:
        return {"ok": False, "reason": "missing_ids"}
    cid = str(customer_id or "").strip()
    if not cid:
        return {"ok": False, "reason": "missing_ids"}
    if _is_walk_in(cid):
        return {"ok": True, "skipped_reason": "walkin", "earned_clawed": 0}
    waived = _waived_outcome(order_id)
    if waived:
        return waived

    def reverse() -> Dict[str, Any]:
        return _reverse_order_loyalty(
            order_id=order_id,
            customer_id=cid,
            marker_field="cancel_of_order_id",
            marker_value=order_id,
            reason_prefix=f"Cancel {order_id}",
            extra_marker={"source": "ORDER_CANCEL"},
            block_on_any_prior_reversal=True,
            # A cancel un-does the ENTIRE order, so the tier that order bought
            # must come back down with it. This is the ONLY caller that asks for
            # it -- see reverse_for_return for why returns must not.
            recompute_tier=True,
        )

    try:
        out = reverse()
        # Losing the marker insert settles nothing: the winner may have read the
        # account before this bill's debit landed. The winner's row is in the
        # ledger now, so one more pass takes the marker branch, which finishes
        # its money and hands back any debit it did not count.
        return reverse() if out.get("raced") else out
    except Exception as exc:  # noqa: BLE001 -- must never break a cancel
        logger.error("reverse_for_cancel failed for order %s: %s", order_id, exc)
        return {"ok": False, "reason": "error", "error": str(exc)}


# ----------------------------------------------------------------------------
# AUTOMATIC RECONCILIATION (owner ruling 2026-11-07: recovery is the system's
# job -- no staff button, no new screen). The scheduler's 10-minute money sweep
# (customers.scheduled_credit_reconcile, no agent switch can stop it) runs this.
# The reversal engine is exactly-once by construction, so re-running it IS the
# recovery; the sweep only decides which rows to run it on. Durable work needs
# no new record: a CANCELLED bill and the debit still on the account are the
# record, and they survive what the press and the cancel do not (a lost answer,
# a dead process, a stamp lost with the blip that failed the reversal).
# ----------------------------------------------------------------------------

# A debit can only land after a cancel while its press is still running, and a
# lost cancel stamp is found on the first tick; this is the tick's reach back
# for a bill nobody flagged. Older bills are not re-judged: historical cancels
# predate the reversal and clawing them now would be a new decision.
# ponytail: a scheduler stopped longer than this leaves an unflagged late debit
# unfound; scan loyalty_accounts.money_ledger for redeem: keys if that happens.
_SWEEP_REACH_DAYS = 7

_EXCEPTION_REASONS = {
    "balance_underflow": (
        "taking the points back would put the customer's balance below zero "
        "(the points this bill earned have already been spent)"
    ),
    "account_read_failed": "the customer's loyalty account could not be read",
    "ledger_read_failed": "the customer's loyalty history could not be read",
    "loyalty_db_unavailable": "the loyalty records could not be reached",
    "exception_read_failed": "the system could not check whether an admin had closed this",
}


def _raise_reversal_exception(coll, id_field: str, doc: Dict[str, Any], what: str, reason: Any) -> None:
    """The visible exception: ONE P1 task for an admin on the existing Tasks
    screen (points are adjusted by admins only). Stamped once it exists, so a
    person who closed it is not re-told every five minutes."""
    from ..dependencies import get_task_repository
    from ..services.task_triggers import _person_holding, active_tasks, create_system_task

    ref = f"{_EXCEPTION_REF}{doc[id_field]}"
    why = _EXCEPTION_REASONS.get(reason, "the points could not be updated")
    repo = get_task_repository()
    created = create_system_task(
        repo,
        title=f"Loyalty points not settled on {what}",
        description=(
            f"The customer's loyalty points on {what} could not be settled "
            f"automatically: {why}. While this task is open the system keeps trying "
            "every few minutes and closes it itself once it works. Only an admin can "
            "close it; once an admin does, the system stops trying on this one for "
            "good and the points stay as they are: any correction is then made by hand. If it stays "
            "open for a day, tell support."
        ),
        priority="P1",
        category="Accounts",
        store_id=doc.get("store_id"),
        dedupe_ref=ref,
        assigned_to=_person_holding("ADMIN", None, any_store=True),
        extra={
            "link": "/orders",
            "payload": {"order_id": doc.get("order_id"), "customer_id": doc.get("customer_id")},
        },
    )
    if created or active_tasks(repo, ref):
        coll.update_one({id_field: doc[id_field]}, {"$set": {"loyalty_exception_task": ref}})


_SETTLED_NOTE = "The points were settled automatically."


def _unstamp_exception(coll, id_field: str, doc: Dict[str, Any]) -> None:
    coll.update_one({id_field: doc[id_field]}, {"$unset": {"loyalty_exception_task": ""}})
    doc.pop("loyalty_exception_task", None)


def _close_reversal_exception(coll, id_field: str, doc: Dict[str, Any]) -> None:
    from ..dependencies import get_task_repository
    from ..services.task_triggers import active_tasks

    repo = get_task_repository()
    for task in active_tasks(repo, doc["loyalty_exception_task"]):
        repo.complete_task(task["task_id"], notes=_SETTLED_NOTE)
    _unstamp_exception(coll, id_field, doc)


def _closed_by_a_person(coll, id_field: str, doc: Dict[str, Any]) -> bool:
    """Owner ruling 2026-11-08: once an admin closes the exception (only an
    admin may: tasks._ensure_may_close), nothing reverses the row on its own
    again -- this sweep and every door (_waived_outcome). The
    stamp outlives only a task nobody is working: the sweep's own close clears
    it right after completing the task, so a stamp beside nothing but the
    sweep's own completed task is that close interrupted, and is finished here.
    Anything else closed (completed by a person, cancelled, deleted) is the
    person's decision, remembered on the row. A task read error RAISES: the
    caller settles nothing on a row it cannot judge."""
    ref = doc.get("loyalty_exception_task")
    if not ref:
        return False
    from ..dependencies import get_task_repository
    from ..services.task_triggers import active_tasks

    repo = get_task_repository()
    if active_tasks(repo, ref):
        return False
    tasks_coll = getattr(repo, "collection", None)
    closed = list(tasks_coll.find({"source_ref": ref}) if tasks_coll is not None
                  else repo.find_many({"source_ref": ref}) or [])
    if closed and all(t.get("completion_notes") == _SETTLED_NOTE and not t.get("completed_by")
                      for t in closed):
        _unstamp_exception(coll, id_field, doc)
        return False
    coll.update_one({id_field: doc[id_field]}, {"$set": {"loyalty_exception_closed": True}})
    logger.warning("loyalty reversal on %s %s left alone: its exception was closed by a person",
                   id_field, doc[id_field])
    return True


def _waived_outcome(order_id: str) -> Optional[Dict[str, Any]]:
    """Owner ruling 2026-11-08 at EVERY door: once an admin closed a points
    exception on this bill -- its cancel's or any of its returns' -- nothing
    reverses the bill's loyalty again on its own (the redeem door, a later
    return, a cancel, the sweep). The reversal is order-wide, so the close is
    too. Reads _closed_by_a_person, which also catches a close the sweep has
    not yet noticed. None = go on and reverse. An unreadable answer refuses the
    reversal (flagged for retry) rather than claw on a guess."""
    orders = get_order_repository()
    bills = getattr(orders, "collection", None)
    if bills is None:
        return None  # no order store: no exception can have been recorded
    either = {"order_id": order_id, "$or": [{"loyalty_exception_task": {"$exists": True}},
                                            {"loyalty_exception_closed": True}]}
    try:
        rows = [(bills, "order_id", d) for d in bills.find(either)]
        db = getattr(bills, "database", None)  # every real collection has one
        if db is not None:
            returns = db.get_collection("returns")
            rows += [(returns, "return_id", d) for d in returns.find(either)]
        closed = any(d.get("loyalty_exception_closed") or _closed_by_a_person(coll, field, d)
                     for coll, field, d in rows)
    except Exception as exc:  # noqa: BLE001
        logger.error("loyalty exception check failed for order %s: %s", order_id, exc)
        return {"ok": False, "reason": "exception_read_failed"}
    if not closed:
        return None
    logger.warning("loyalty reversal on order %s left alone: an admin closed its exception", order_id)
    return {"ok": True, "waived": True, "earned_clawed": 0, "redeemed_restored": 0}


def _after_settling(coll, id_field: str, doc: Dict[str, Any], what: str, outcome: Dict[str, Any]) -> str:
    """One row's outcome, the same for a bill and a return. A failure first seen
    on this tick only sets the flag: a blip heals on the next tick unseen, and
    only a failure that lasts reaches a person."""
    if not _reversal_settled(outcome):
        if doc.get("loyalty_reversal_failed") and not doc.get("loyalty_exception_task"):
            _raise_reversal_exception(coll, id_field, doc, what, outcome.get("reason"))
        return "unresolved"
    if doc.get("loyalty_exception_task"):
        _close_reversal_exception(coll, id_field, doc)
    moved = {
        k: outcome[k] for k in ("earned_clawed", "redeemed_restored", "completed_now") if outcome.get(k)
    }
    if not moved:
        return "clean"
    logger.warning("loyalty reconciled on %s: %s", what, moved)
    _audit(
        "loyalty.reversal_reconciled",
        {"user_id": "system", "username": "system", "active_store_id": doc.get("store_id")},
        {"order_id": doc.get("order_id"), "return_id": doc.get("return_id"), **moved},
        doc.get("customer_id"),
    )
    return "reconciled"


def _return_points_share(bills, doc: Dict[str, Any]) -> Optional[float]:
    """The share a recorded return gives back as points, the one way the counter
    passes it (returns.points_restore_share). An unreadable bill RAISES: the
    row is left for the next tick, never reversed on a guess."""
    from .returns import points_restore_share

    bill = bills.find_one({"order_id": doc.get("order_id")}, {"_id": 0, "payments": 1})
    return points_restore_share(bill, doc.get("points_paid_share"))


def reconcile_loyalty_reversals() -> Dict[str, int]:
    """Finish every cancel and return reversal no staff door can reach. Safe to
    run from any worker at any moment, beside a press or a cancel: the engine's
    marker and applied_reversals guards decide who moves the money. One row's
    failure never stops the next. Returns counts for the log."""
    counts = {"reconciled": 0, "unresolved": 0, "clean": 0}
    orders = get_order_repository()
    if orders is None:
        return counts
    bills = orders.collection
    returns = bills.database.get_collection("returns")
    reach = (datetime.now(timezone.utc) - timedelta(days=_SWEEP_REACH_DAYS)).isoformat()
    fields = {
        "_id": 0, "order_id": 1, "order_number": 1, "customer_id": 1, "store_id": 1,
        "loyalty_reversal_failed": 1, "loyalty_exception_task": 1,
    }
    for order in bills.find(
        {"status": "CANCELLED", "loyalty_exception_closed": {"$ne": True},
         "$or": [{"loyalty_reversal_failed": True},
                 {"loyalty_exception_task": {"$exists": True}},
                 {"cancelled_at": {"$gte": reach}}]},
        fields,
    ):
        what = f"cancelled bill {order.get('order_number') or order.get('order_id')}"
        try:
            if _closed_by_a_person(bills, "order_id", order):
                counts["clean"] += 1  # a person decided: nothing moves
                continue
            outcome = settle_cancelled_bill(order, orders)
            counts[_after_settling(bills, "order_id", order, what, outcome)] += 1
        except Exception as exc:  # noqa: BLE001
            counts["unresolved"] += 1
            logger.error("loyalty reconcile failed on %s: %s", what, exc)
    for doc in returns.find(
        {"status": "COMPLETED", "loyalty_exception_closed": {"$ne": True},
         "$or": [{"loyalty_reversal_failed": True}, {"loyalty_exception_task": {"$exists": True}}]},
        {**fields, "return_id": 1, "points_paid_share": 1, "shopify_refund_id": 1},
    ):
        try:
            counts[settle_return_points(returns, doc, bills)] += 1
        except Exception as exc:  # noqa: BLE001
            counts["unresolved"] += 1
            logger.error("loyalty reconcile failed on return %s: %s", doc.get("return_id"), exc)
    if counts["reconciled"] or counts["unresolved"]:
        logger.warning("loyalty reversals reconciled: %s", counts)
    return counts


def settle_return_points(returns, doc: Dict[str, Any], bills=None) -> str:
    """ONE recorded return's unfinished points step: the sweep's per-return
    step, also run when a Shopify refund already credited is sent again
    (shopify_refund._finish_points_step). The return's flag is cleared only
    once the points are settled; an admin's close (the waiver) moves nothing.
    Returns the sweep's count key. May raise: the caller leaves the row flagged."""
    what = f"return {doc.get('return_id')}"
    if _closed_by_a_person(returns, "return_id", doc):
        return "clean"  # a person decided: nothing moves
    if doc.get("shopify_refund_id"):
        # The Shopify refund door restores its points share only.
        outcome = restore_return_points(doc.get("return_id"), doc.get("order_id"),
                                        doc.get("customer_id"), doc.get("points_paid_share") or 0)
    else:
        outcome = reverse_for_return(doc.get("return_id"), doc.get("order_id"), doc.get("customer_id"),
                                     points_paid_share=_return_points_share(bills, doc))
    if _reversal_settled(outcome):
        returns.update_one({"return_id": doc.get("return_id")}, {"$set": {"loyalty_reversal_failed": False}})
    return _after_settling(returns, "return_id", doc, what, outcome)


def points_waived(order_id: Optional[str]) -> bool:
    """True when an admin closed a points exception on this bill (the waiver,
    owner 2026-11-08): its points are settled by head office and nothing gives
    them back automatically, so no door may promise that they go back (D28).
    An unreadable answer is not a waiver. Never raises."""
    try:
        return bool(order_id) and bool((_waived_outcome(order_id) or {}).get("waived"))
    except Exception as exc:  # noqa: BLE001
        logger.error("points waiver check failed for order %s: %s", order_id, exc)
        return False
