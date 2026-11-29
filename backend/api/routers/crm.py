"""
IMS 2.0 - CRM Router
====================
Enterprise CRM endpoints for customer 360 views, segmentation,
lifecycle management, and customer intelligence
"""

from api.utils.event_time import utc_now_iso, utc_now_naive

from fastapi import APIRouter, HTTPException, Depends, Query, Path, Body
from pydantic import BaseModel, Field
from pymongo.errors import DuplicateKeyError
from typing import Any, Dict, List, Optional, Literal
from datetime import datetime, date, timedelta, timezone
from api.utils.event_time import utc_now_naive
import re
import hashlib
import json
import uuid
import logging

logger = logging.getLogger(__name__)

from .auth import get_current_user, require_roles
from ..dependencies import (
    resolve_store_scope,
    get_customer_repository,
    get_loyalty_account_repository,
    get_order_repository,
    get_prescription_repository,
    filter_docs_by_store,
    get_task_repository,
    get_audit_repository,
)
from ..services.online_order_status import SALE_DONE_ANY_CASE
from ..services.task_triggers import create_system_task

# Customer store-ownership is single-sourced in the customers router; import
# it rather than re-deriving the rule here (this file previously had none on
# the 360 door).
from .customers import customer_in_scope

router = APIRouter()


# ============================================================================
# DATA ACCESS ADAPTER
# ============================================================================
# This router was originally written against a unified `db` query object that
# never existed. The adapter below provides the legacy query API expected by
# the endpoints below, delegating to the real repositories where possible.
# Missing data returns empty lists rather than 500s, which lets the frontend
# render the Customer 360 / CRM screens even when collections are empty.


class _CRMDataAdapter:
    """Adapter exposing the query API the CRM endpoints were written against."""

    def query_customer(self, customer_id: str):
        repo = get_customer_repository()
        return repo.find_by_id(customer_id) if repo else None

    def query_all_customers(self):
        repo = get_customer_repository()
        return repo.find_many({}, limit=0) if repo else []

    def query_customers_by_store(self, store_id: str):
        repo = get_customer_repository()
        if not repo:
            return []
        # Store is recorded under different keys across data sources:
        # TechCherry import uses `preferred_store_id`, native docs use
        # `home_store_id`, and older/legacy code wrote `primary_store_id`
        # or `store_id`. OR all four so no store-scoped customer is missed.
        return repo.find_many(
            {
                "$or": [
                    {"preferred_store_id": store_id},
                    {"home_store_id": store_id},
                    {"primary_store_id": store_id},
                    {"store_id": store_id},
                ]
            },
            limit=0,
        )

    def query_customer_orders(self, customer_id: str):
        repo = get_order_repository()
        return repo.find_by_customer(customer_id) if repo else []

    def query_customer_prescriptions(self, customer_id: str):
        repo = get_prescription_repository()
        if repo and hasattr(repo, "find_by_customer"):
            return repo.find_by_customer(customer_id)
        # Fallback: prescriptions embedded in customer document
        customer = self.query_customer(customer_id)
        return customer.get("prescriptions", []) if customer else []

    def query_customer_interactions(self, customer_id: str, limit: int = 100):
        # Interactions are stored as an array on the customer document.
        customer = self.query_customer(customer_id)
        if not customer:
            return []
        interactions = customer.get("interactions", []) or []
        return interactions[:limit]

    def create_customer_interaction(self, interaction_data: dict) -> bool:
        repo = get_customer_repository()
        if not repo:
            return False
        try:
            repo.collection.update_one(
                {"customer_id": interaction_data["customer_id"]},
                {"$push": {"interactions": interaction_data}},
            )
            return True
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning("Failed to persist customer interaction: %s", exc)
            return False


db = _CRMDataAdapter()


# ============================================================================
# SCHEMAS
# ============================================================================


class CustomerStatsResponse(BaseModel):
    """Customer lifetime value and engagement statistics"""

    total_lifetime_value: float
    total_orders: int
    last_order_date: Optional[str] = None
    last_order_amount: Optional[float] = None
    customer_since_date: str
    preferred_store: str
    average_order_value: float
    visit_frequency: float  # visits per month
    referral_count: int = 0
    active_loans: int = 0


class InteractionRecord(BaseModel):
    """Customer interaction history entry"""

    id: str
    type: Literal["call", "sms", "email", "whatsapp", "in_person"]
    date: str
    notes: str
    duration: Optional[int] = None  # minutes
    initiated_by: str  # 'Customer' or 'Business'


class LoyaltyTierResponse(BaseModel):
    """Customer loyalty program data"""

    tier: Literal["Bronze", "Silver", "Gold", "Platinum", "Diamond"]
    points: int
    points_to_next_tier: int
    redeemed_points: int
    total_points_earned: int
    member_since: str
    birthday_month: Optional[int] = None


class PrescriptionWithStatusResponse(BaseModel):
    """Prescription with renewal status.

    id / issue_date are Optional and renewal_status allows "unknown" so a
    legacy prescription with a null id or missing issue_date is returned
    gracefully (status "unknown") rather than 500'ing the whole 360 view.
    """

    id: Optional[str] = None
    customer_id: Optional[str] = None
    issue_date: Optional[str] = None
    expiry_date: Optional[str] = None
    sph_od: Optional[float] = None
    cyl_od: Optional[float] = None
    axis_od: Optional[int] = None
    add_od: Optional[float] = None
    pd_od: Optional[float] = None
    sph_os: Optional[float] = None
    cyl_os: Optional[float] = None
    axis_os: Optional[int] = None
    add_os: Optional[float] = None
    pd_os: Optional[float] = None
    doctor_name: Optional[str] = None
    renewal_status: Literal["current", "upcoming", "expired", "unknown"]
    days_until_renewal: Optional[int] = None


class Customer360Response(BaseModel):
    """Complete 360-degree customer view"""

    id: str
    name: str
    phone: str
    email: Optional[str]
    address: Optional[str]
    created_at: str
    stats: CustomerStatsResponse
    loyalty_data: LoyaltyTierResponse
    prescriptions: List[PrescriptionWithStatusResponse]
    interactions_count: int
    # Message-events timeline (delivered / read / failed / clicked rows from
    # the message_events spine, mobile-primary match, newest first). Additive
    # and default-empty so pre-spine clients and a spine hiccup change nothing.
    message_timeline: List[Dict[str, Any]] = []


class CustomerSegmentResponse(BaseModel):
    """Customer segmentation result"""

    segment_id: str
    segment_name: str
    customer_count: int
    avg_lifetime_value: float
    description: str


class LifecyclePhase(BaseModel):
    """Customer lifecycle phase"""

    phase: Literal["prospect", "new", "active", "at_risk", "inactive", "vip"]
    reason: str
    recommended_action: str


# ============================================================================
# ENDPOINTS
# ============================================================================


@router.get("")
@router.get("/")
async def get_crm_root():
    """Root endpoint for customer CRM overview"""
    return {
        "module": "crm",
        "status": "active",
        "message": "CRM overview endpoint ready",
    }


@router.get("/customers/360/{customer_id}", response_model=Customer360Response)
async def get_customer_360(
    customer_id: str = Path(..., description="Customer ID"),
    current_user: dict = Depends(get_current_user),
):
    """
    Get complete 360-degree customer view with stats, loyalty, prescriptions,
    and interaction history.

    **Includes:**
    - Lifetime value and order statistics
    - Loyalty program status with tier
    - Complete prescription history with renewal status
    - Recent interaction history
    - Engagement metrics
    """
    try:
        # Fetch customer from database
        customer = db.query_customer(customer_id)
        if not customer:
            raise HTTPException(status_code=404, detail="Customer not found")
        # Object-level store scope. The 360 payload is this customer's whole
        # life -- lifetime value, order history, prescriptions, loyalty -- so
        # an out-of-scope read is a 404 (same as GET /customers/{id}): we do
        # not even confirm the id exists in another store.
        if not customer_in_scope(customer, current_user):
            raise HTTPException(status_code=404, detail="Customer not found")

        # Fetch orders and calculate stats
        orders = db.query_customer_orders(customer_id)
        stats = _calculate_customer_stats(customer, orders)

        # Calculate loyalty tier — pass customer_id so we read the real points
        # balance from loyalty_accounts, and customer for birthday_month from DOB.
        # member_since must be a string for the response model -- coerce a
        # datetime created_at to ISO so it never 422s.
        created_at_iso = _to_iso(customer.get("created_at")) or ""
        loyalty_data = _calculate_loyalty_tier(
            stats["total_lifetime_value"], created_at_iso,
            customer_id=customer_id, customer_doc=customer,
        )

        # Fetch prescriptions with renewal status
        prescriptions = db.query_customer_prescriptions(customer_id)
        prescriptions_with_status = [
            _add_prescription_status(rx) for rx in prescriptions
        ]

        # Get interaction count
        interactions = db.query_customer_interactions(customer_id, limit=100)

        # Message timeline from the message_events spine (delivery reports,
        # reads, failures, link clicks -- mobile-primary match). Fail-soft []
        # so a spine hiccup never 500s the whole 360 view.
        try:
            from ..services.message_events import customer_message_timeline

            message_timeline = customer_message_timeline(
                customer.get("mobile") or customer.get("phone")
            )
        except Exception:  # noqa: BLE001
            message_timeline = []

        return {
            "id": customer_id,
            "name": customer.get("name", ""),
            "phone": customer.get("phone", ""),
            "email": customer.get("email"),
            "address": customer.get("address"),
            "created_at": created_at_iso,
            "stats": stats,
            "loyalty_data": loyalty_data,
            "prescriptions": prescriptions_with_status,
            "interactions_count": len(interactions),
            "message_timeline": message_timeline,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("CRM operation failed: %s", e)
        raise HTTPException(
            status_code=500, detail="An internal error occurred. Please try again."
        )


@router.get("/customers/{customer_id}/lifecycle", response_model=LifecyclePhase)
async def get_customer_lifecycle_phase(
    customer_id: str = Path(..., description="Customer ID"),
    current_user: dict = Depends(get_current_user),
):
    """
    Determine customer lifecycle phase based on engagement metrics.

    **Phases:**
    - prospect: No purchases yet
    - new: First purchase within 90 days
    - active: Regular purchases in last 6 months
    - at_risk: No purchases in 6+ months
    - inactive: No purchases in 12+ months
    - vip: High lifetime value (₹100k+) or frequent buyer
    """
    try:
        customer = db.query_customer(customer_id)
        if not customer:
            raise HTTPException(status_code=404, detail="Customer not found")

        orders = db.query_customer_orders(customer_id)
        return _determine_lifecycle_phase(customer, orders)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("CRM operation failed: %s", e)
        raise HTTPException(
            status_code=500, detail="An internal error occurred. Please try again."
        )


@router.get("/customers/segment/rfm", response_model=List[CustomerSegmentResponse])
async def get_rfm_segmentation(
    current_user: dict = Depends(
        require_roles("SUPERADMIN", "ADMIN", "STORE_MANAGER")
    ),
):
    """
    RFM (Recency, Frequency, Monetary) segmentation of customers.

    **Segments:**
    - Champions: Recent, frequent, high spenders
    - Loyal Customers: Consistent, regular purchases
    - Big Spenders: High lifetime value
    - At Risk: Were regular, now declining engagement
    - Lost: No activity in 12+ months

    MANAGER-ONLY and STORE-SCOPED. The response carries no personal data -- it
    is counts and an average lifetime value per segment -- but that is the
    business's own numbers, and this door was AUTHENTICATED, so any signed-in
    cashier could read the company's average customer value. It also called
    query_all_customers() with no store filter, so a single-store manager was
    served every store's customers; the churn endpoint immediately above it has
    always scoped by store. ADMIN and SUPERADMIN keep the company-wide view.
    """
    try:
        # THE shop rule: a non-admin's own shop; a login with no shop the
        # reserved no-shop id, so it segments nobody (R4) -- it used to fall
        # through to every shop's customers.
        store_id = resolve_store_scope(None, current_user)
        roles = current_user.get("roles", []) or []
        sees_all = any(r in ("SUPERADMIN", "ADMIN") for r in roles)
        if not sees_all and store_id and hasattr(db, "query_customers_by_store"):
            all_customers = db.query_customers_by_store(store_id)
        else:
            all_customers = db.query_all_customers()
            if not sees_all and store_id:
                all_customers = [
                    c
                    for c in all_customers
                    if store_id
                    in (c.get("store_ids", []) + [c.get("primary_store_id", "")])
                ]
        segments = _perform_rfm_segmentation(all_customers)
        return segments
    except Exception as e:
        logger.error("CRM operation failed: %s", e)
        raise HTTPException(
            status_code=500, detail="An internal error occurred. Please try again."
        )


@router.get(
    "/customers/{customer_id}/interactions", response_model=List[InteractionRecord]
)
async def get_customer_interactions(
    customer_id: str = Path(..., description="Customer ID"),
    limit: int = Query(50, ge=1, le=500),
    interaction_type: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
):
    """
    Get complete interaction history for a customer including calls, SMS,
    emails, WhatsApp messages, and in-person visits.

    **Interaction Types:**
    - call: Phone calls with duration
    - sms: SMS messages
    - email: Email communications
    - whatsapp: WhatsApp messages
    - in_person: In-store or face-to-face visits
    """
    try:
        interactions = db.query_customer_interactions(customer_id, limit=limit)
        if interaction_type:
            interactions = [i for i in interactions if i["type"] == interaction_type]
        return interactions
    except Exception as e:
        logger.error("CRM operation failed: %s", e)
        raise HTTPException(
            status_code=500, detail="An internal error occurred. Please try again."
        )


@router.post("/customers/{customer_id}/interactions", response_model=InteractionRecord)
async def create_customer_interaction(
    customer_id: str = Path(..., description="Customer ID"),
    interaction: InteractionRecord = Body(...),
    current_user: dict = Depends(get_current_user),
):
    """Log a new customer interaction (call, message, visit, etc.)"""
    try:
        customer = db.query_customer(customer_id)
        if not customer:
            raise HTTPException(status_code=404, detail="Customer not found")

        interaction_id = str(uuid.uuid4())
        interaction_data = {
            "id": interaction_id,
            "customer_id": customer_id,
            **interaction.dict(),
        }
        db.create_customer_interaction(interaction_data)
        return interaction_data
    except HTTPException:
        raise
    except Exception as e:
        logger.error("CRM operation failed: %s", e)
        raise HTTPException(
            status_code=500, detail="An internal error occurred. Please try again."
        )


@router.get(
    "/customers/{customer_id}/prescriptions",
    response_model=List[PrescriptionWithStatusResponse],
)
async def get_customer_prescriptions(
    customer_id: str = Path(..., description="Customer ID"),
    current_user: dict = Depends(get_current_user),
):
    """Get all prescriptions for a customer with renewal status indicators"""
    try:
        # BUG-088: clinical Rx is store-scoped PII -- never return another store's
        # prescriptions to a store-level caller (admins are cross-store).
        prescriptions = filter_docs_by_store(
            db.query_customer_prescriptions(customer_id), current_user
        )
        return [_add_prescription_status(rx) for rx in prescriptions]
    except Exception as e:
        logger.error("CRM operation failed: %s", e)
        raise HTTPException(
            status_code=500, detail="An internal error occurred. Please try again."
        )


@router.get("/customers/churn-risk/list", response_model=List[dict])
async def get_churn_risk_customers(
    risk_level: Literal["high", "medium", "low"] = Query("high"),
    limit: int = Query(50, ge=1, le=500),
    current_user: dict = Depends(
        require_roles("SUPERADMIN", "ADMIN", "STORE_MANAGER")
    ),
):
    """
    Get list of customers at risk of churning based on engagement metrics.

    MANAGER-ONLY, and projected. This door used to be AUTHENTICATED while the
    only screen that calls it (/customers/segmentation) was gated to
    SUPERADMIN / ADMIN / STORE_MANAGER -- gated on the page, not on the server.
    Any signed-in cashier could ask for limit=500 and receive five hundred
    COMPLETE customer documents, because the helper returned {**customer}:
    address, credit limit, GSTIN, store credit, family members. The role gate
    now matches the screen, and the response carries only the fields the
    churn list actually renders.

    **Risk Levels:**
    - high: No purchases in 6+ months, was previously active
    - medium: Declining purchase frequency
    - low: Minor engagement decline
    """
    try:
        # THE shop rule (resolve_store_scope): an admin every shop, anyone else
        # their own shop, a login with no shop nobody (R4) -- it used to fall
        # through to every shop's customers.
        store_id = resolve_store_scope(None, current_user)
        # Filter customers by store to prevent cross-store data leakage
        if store_id and hasattr(db, "query_customers_by_store"):
            all_customers = db.query_customers_by_store(store_id)
        else:
            all_customers = db.query_all_customers()
            # Fallback: filter in-memory if store_id is available
            if store_id:
                all_customers = [
                    c
                    for c in all_customers
                    if store_id
                    in (c.get("store_ids", []) + [c.get("primary_store_id", "")])
                ]
        at_risk = _identify_churn_risk_customers(all_customers, risk_level)
        return at_risk[:limit]
    except Exception as e:
        logger.error("Churn risk query failed: %s", e)
        raise HTTPException(
            status_code=500, detail="Failed to retrieve churn risk data"
        )


# ============================================================================
# F40 - VIP churn watchlist (#40)
# Personalised-interval VIP churn (vip_churn_risk subdoc written nightly by
# ORACLE's EOD scan). Read-only watchlist + an admin "Intervene" action that
# creates a P1 task (deduped per 30-day window). SUPERADMIN/ADMIN only;
# ADMIN is store-scoped. Never touches orders / prices / balances.
# ============================================================================

_VIP_INTERVENTIONS = (
    "PERSONAL_CALL",
    "EXCLUSIVE_OFFER",
    "LOYALTY_BONUS",
    "WINBACK_WHATSAPP",
)


class VipInterveneBody(BaseModel):
    intervention_type: Literal[
        "PERSONAL_CALL", "EXCLUSIVE_OFFER", "LOYALTY_BONUS", "WINBACK_WHATSAPP"
    ]
    notes: str = Field(default="", max_length=500)


def _vip_store_guard(current_user: dict, store_id: Optional[str]) -> Optional[str]:
    """SUPERADMIN sees any/all stores; ADMIN must operate within an owned store.
    Returns the effective store_id (may be None for SUPERADMIN all-stores)."""
    roles = current_user.get("roles", []) or []
    if "SUPERADMIN" in roles:
        return store_id
    owned = list(current_user.get("store_ids", []) or [])
    active = current_user.get("active_store_id")
    if active and active not in owned:
        owned.append(active)
    if store_id is None:
        store_id = active or (owned[0] if owned else None)
    if store_id not in owned:
        raise HTTPException(status_code=403, detail="Not permitted for this store")
    return store_id


@router.get("/vip-churn")
async def get_vip_churn_watchlist(
    store_id: Optional[str] = Query(None),
    risk_label: Optional[Literal["WATCH", "HIGH"]] = Query(None),
    sort_by: Literal["overdue_by_days", "ltv", "last_purchase_days_ago"] = Query(
        "overdue_by_days"
    ),
    limit: int = Query(50, ge=1, le=500),
    current_user: dict = Depends(require_roles("SUPERADMIN", "ADMIN")),
):
    """Ranked VIP-churn watchlist (WATCH/HIGH) + the latest daily snapshot trend.
    Fail-soft: no DB -> empty envelope (200, never 500)."""
    store_id = _vip_store_guard(current_user, store_id)
    db = _crm_get_db()
    if db is None:
        return {"customers": [], "trend": None, "total": 0}
    labels = [risk_label] if risk_label else ["WATCH", "HIGH"]
    query: dict = {"vip_churn_risk.risk_label": {"$in": labels}}
    if store_id:
        query["$or"] = [
            {"store_ids": store_id},
            {"primary_store_id": store_id},
            {"store_id": store_id},
        ]
    try:
        rows = list(db.get_collection("customers").find(query, {"_id": 0}))
    except Exception:  # noqa: BLE001
        rows = []

    def _ltv(c: dict) -> float:
        return float(c.get("total_lifetime_value", c.get("ltv", 0)) or 0)

    def _sort_key(c: dict):
        if sort_by == "ltv":
            return -_ltv(c)
        return -float((c.get("vip_churn_risk") or {}).get(sort_by, 0) or 0)

    rows.sort(key=_sort_key)
    customers = []
    for c in rows[:limit]:
        vr = c.get("vip_churn_risk") or {}
        customers.append(
            {
                "customer_id": c.get("customer_id"),
                "name": c.get("name") or c.get("full_name") or "",
                "store_id": c.get("primary_store_id")
                or (c.get("store_ids") or [None])[0],
                "ltv": round(_ltv(c), 2),
                "vip_churn_risk": {
                    k: vr.get(k)
                    for k in (
                        "usual_interval_days",
                        "last_purchase_days_ago",
                        "overdue_by_days",
                        "risk_score",
                        "risk_label",
                        "narrative",
                    )
                },
            }
        )
    trend = None
    try:
        snap_q = {"store_id": store_id} if store_id else {}
        snap = list(
            db.get_collection("vip_churn_snapshots")
            .find(snap_q, {"_id": 0})
            .sort("scanned_at", -1)
            .limit(1)
        )
        if snap:
            s = snap[0]
            trend = {
                "scanned_at": s.get("scanned_at"),
                "vip_count": s.get("vip_count"),
                "watch_count": s.get("watch_count"),
                "high_risk_count": s.get("high_risk_count"),
            }
    except Exception:  # noqa: BLE001
        trend = None
    return {"customers": customers, "trend": trend, "total": len(customers)}


@router.post("/vip-churn/{customer_id}/intervene")
async def intervene_vip_churn(
    customer_id: str,
    body: VipInterveneBody,
    current_user: dict = Depends(require_roles("SUPERADMIN", "ADMIN")),
):
    """Create a P1 CRM task for a VIP-churn intervention (deduped per 30-day window
    via the tasks engine). Audited. WINBACK_WHATSAPP additionally queues a PENDING
    notification row that MEGAPHONE drains (honouring DISPATCH_MODE) -- it does NOT
    send synchronously. No order/price/balance is touched."""
    cust = None
    try:
        repo = get_customer_repository()
        cust = repo.find_by_id(customer_id) if repo else None
    except Exception:  # noqa: BLE001
        cust = None
    if not cust:
        raise HTTPException(status_code=404, detail="customer not found")
    # The intervene target store is the CUSTOMER's own, resolved across EVERY
    # canonical store field (TechCherry=preferred_store_id, native=home_store_id,
    # legacy=primary_store_id/store_ids/store_id). Do NOT backfill to the caller's
    # store -- a non-SUPERADMIN who doesn't own the customer's store is DENIED
    # (was a cross-store write IDOR: P1-grade task/audit/notification on any store).
    store_id = (
        cust.get("preferred_store_id")
        or cust.get("home_store_id")
        or cust.get("primary_store_id")
        or (cust.get("store_ids") or [None])[0]
        or cust.get("store_id")
    )
    roles = current_user.get("roles", []) or []
    if "SUPERADMIN" not in roles:
        owned = list(current_user.get("store_ids", []) or [])
        active = current_user.get("active_store_id")
        if active and active not in owned:
            owned.append(active)
        if not store_id or store_id not in owned:
            raise HTTPException(
                status_code=403,
                detail="Not permitted to intervene for this customer's store",
            )

    # 30-day rolling window so a fresh window allows a new task; same window dedupes.
    window = (datetime.now() - datetime(2020, 1, 1)).days // 30
    dedupe_ref = f"vip_intervene:{customer_id}:{window}"
    task = create_system_task(
        repo=get_task_repository(),
        title=f"VIP win-back ({body.intervention_type})",
        description=(body.notes or "")[:500]
        or f"VIP churn intervention for {customer_id}",
        priority="P1",
        category="CRM",
        store_id=store_id,
        dedupe_ref=dedupe_ref,
    )
    already_intervened = task is None

    try:
        arepo = get_audit_repository()
        if arepo is not None:
            arepo.create(
                {
                    "action": "VIP_CHURN_INTERVENTION",
                    "entity_type": "customer",
                    "entity_id": customer_id,
                    "user_id": current_user.get("user_id"),
                    "user_name": current_user.get("full_name")
                    or current_user.get("username"),
                    "store_id": store_id,
                    "severity": "INFO",
                    "source": "crm",
                    "before_state": {},
                    "after_state": {
                        "intervention_type": body.intervention_type,
                        "notes": body.notes,
                        "deduped": already_intervened,
                    },
                }
            )
    except Exception:  # noqa: BLE001
        pass

    if body.intervention_type == "WINBACK_WHATSAPP" and not already_intervened:
        db = _crm_get_db()
        if db is not None:
            try:
                phone = (cust or {}).get("mobile") or (cust or {}).get("phone")
                db.get_collection("notification_logs").insert_one(
                    {
                        "notification_id": f"NTF-VIP-{uuid.uuid4().hex[:10]}",
                        "kind": "vip_winback",
                        "channel": "whatsapp",
                        "customer_id": customer_id,
                        "customer_phone": phone,
                        "status": "PENDING",
                        "created_at": utc_now_naive(),
                    }
                )
            except Exception:  # noqa: BLE001
                pass

    return {
        "ok": True,
        "task_id": (task or {}).get("task_id"),
        "intervention_type": body.intervention_type,
        "already_intervened": already_intervened,
    }


# ============================================================================
# F39 - NBA (next-best-action) daily call list (#39)
# A ranked daily list of customers a STORE associate should MANUALLY PHONE
# today. This is a CALL LIST, not a message channel: nothing here sends
# WhatsApp/SMS. Marking a card done/skipped records an in-app follow_up doc
# (the durable audit), never a provider send.
#
# Reuses the merged campaign_segments resolvers + the persisted vip_churn_risk
# subdoc (READ, never recomputed). 15 cards/day with 2 reserved VIP slots, both
# caps from E2 policy. Single-doc writes only (standalone Mongo, no transactions).
# ============================================================================


class NbaDismissBody(BaseModel):
    customer_id: str = Field(..., description="Customer whose card is being skipped")
    reason: Literal["not_interested", "already_called", "no_answer", "wrong_number"]


class NbaCompleteBody(BaseModel):
    customer_id: str = Field(..., description="Customer whose card is being completed")
    outcome_notes: str = Field(..., min_length=10, max_length=2000)
    follow_up_scheduled_date: Optional[str] = Field(
        default=None, description="Optional YYYY-MM-DD to schedule a next follow-up"
    )


def _nba_card_for(doc: dict, customer_id: str) -> Optional[dict]:
    for card in (doc or {}).get("cards", []):
        if card.get("customer_id") == customer_id:
            return card
    return None


_OUTCOME_NOT_SAVED = (
    "The call outcome could not be saved. Try again; if it did save, the "
    "retry says so and records nothing twice."
)
_ALREADY_RECORDED = "This call was already recorded; its outcome is kept. Reload the list."
_LIST_UNREADABLE = "Today's list could not be read; try again."
# D87: a Skip or changed entry on a call another action already saved.
_CHANGED_DETAILS = (
    "This call was already saved. The saved outcome is kept and its next "
    "reminder is set. Reload the list."
)
# D69: the call is saved but the next reminder is not -- said plainly, and the
# card stays on the list; pressing Retry (the same request) sets it once.
_NEXT_NOT_SET = (
    "Call saved. The next reminder was NOT set. Press Retry; the call is not "
    "recorded twice."
)
# D84: the action's audit row is written before success is answered; when it
# is not, the card stays and the same request pressed again writes it once.
_AUDIT_NOT_WRITTEN = (
    "Call saved. Its audit record was NOT written. Press Retry; the call is "
    "not recorded twice."
)
_AUDIT_NOT_WRITTEN_NOTHING_SAVED = (
    "Nothing was saved: the audit record could not be written. Try again."
)


def _action_key(door: str, store_id: str, day: str, customer_id: str, **intent) -> str:
    """THE identity of one work-list action: the door, the card and what staff
    entered. Stored on every record the action writes, so a retry of the SAME
    action (lost answer, double press, two tabs at once) is recognised and
    finishes what is missing, while a CHANGED retry is refused (Codex PR-1428
    r2), never acknowledged over the outcome already saved."""
    raw = json.dumps(
        {"door": door, "store": store_id, "day": day, "customer": customer_id, **intent},
        sort_keys=True,
    )
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def _day_record_id(kind: str, door: str, store_id: str, day: str, customer_id: str) -> str:
    """Fixed follow-up id for a record a work-list card writes on ``day``: the
    same card always names the same record, so it can only ever exist once."""
    digest = hashlib.sha256(f"{kind}|{door}|{store_id}|{day}|{customer_id}".encode())
    return "FU-{}-{}".format(day.replace("-", ""), digest.hexdigest()[:8].upper())


def _insert_once(coll, doc: dict, action_key: str) -> None:
    """Write ``doc`` exactly once: its follow_up_id is also its ``_id``, the
    unique key Mongo enforces on every collection, so two overlapping requests
    or a retry after a lost answer cannot store it twice (no extra index is
    needed). The record already there from THIS action is success; one from a
    different action is a 409. Any other failure RAISES to the caller."""
    fid = doc["follow_up_id"]
    existing = coll.find_one({"follow_up_id": fid})
    if existing is None:
        try:
            coll.insert_one({**doc, "_id": fid, "action_key": action_key})
            return
        except DuplicateKeyError:
            existing = coll.find_one({"_id": fid})
    if (existing or {}).get("action_key") != action_key:
        raise HTTPException(status_code=409, detail=_CHANGED_DETAILS)


def _next_doc(door: str, store_id: str, day: str, customer_id: str, fields: dict) -> dict:
    """The next reminder one work-list action asks for. Stored on the action's
    outcome record too (``requested_next``), so whoever meets that record later
    can finish it (D69)."""
    return {
        "follow_up_id": _day_record_id("next", door, store_id, day, customer_id),
        "customer_id": customer_id,
        "store_id": store_id,
        "status": "pending",
        "outcome": None,
        "completed_at": None,
        "completed_by": None,
        **fields,
    }


def _schedule_next_once(db, next_doc: dict, action_key: str, call_saved: bool) -> str:
    """The requested next reminder, once (D69). A failed write is a 503 BEFORE
    the card leaves the list: "Call saved. The next reminder was NOT set." when
    the call itself is saved, so the same request pressed again sets it."""
    next_id = next_doc["follow_up_id"]
    try:
        _insert_once(db.get_collection("follow_ups"), next_doc, action_key)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("[CRM] next reminder %s not saved: %s", next_id, exc)
        raise HTTPException(
            status_code=503, detail=_NEXT_NOT_SET if call_saved else _OUTCOME_NOT_SAVED
        )
    return next_id


def _schedule_next_once_or_clear(db, next_doc, action_key, call_saved, coll, store_id,
                                 day, array, customer_id, on_list: bool) -> str:
    """_schedule_next_once; when the reminder was already written by ANOTHER
    action (409) that action's work is done, so the card leaves the list
    before the refusal -- it never sticks there all day."""
    try:
        return _schedule_next_once(db, next_doc, action_key, call_saved)
    except HTTPException as exc:
        if exc.status_code == 409:
            _finish_other_action_at(db, next_doc["follow_up_id"], action_key)
            if on_list:
                _mark_list_entry_done(coll, store_id, day, array, customer_id)
        raise


def _close_linked_follow_up(
    db, follow_up_id: str, store_id: str, update: dict, action_key: str,
    saved_audit: dict, next_doc: Optional[dict] = None,
) -> str:
    """Close the follow-up a work-list card is linked to, through THE open
    predicate the follow-ups page uses (follow_ups.close_open_follow_up):
    "closed" / "already_closed" / "own" / "missing". "own" = it was closed by
    THIS action already (a retry after a lost answer, or the twin of two
    overlapping requests): the caller finishes the remaining steps. A write
    that fails is a 503, so staff never get a success for an outcome that was
    not saved (Codex PR-1428 r1)."""
    from .follow_ups import close_open_follow_up

    update = {**update, "$set": {**update["$set"], "action_key": action_key,
                                 "requested_next": next_doc, "saved_audit": saved_audit}}
    coll = db.get_collection("follow_ups")
    fu = {}
    try:
        state = close_open_follow_up(coll, follow_up_id, store_id, update)
        if state == "already_closed":
            fu = coll.find_one({"follow_up_id": follow_up_id, "store_id": store_id}) or {}
            if fu.get("action_key") == action_key:
                return "own"
    except Exception as exc:  # noqa: BLE001
        logger.warning("[CRM] linked follow-up %s not saved: %s", follow_up_id, exc)
        raise HTTPException(status_code=503, detail=_OUTCOME_NOT_SAVED)
    if state == "already_closed" and fu.get("action_key"):
        # Closed by another work-list action (a changed retry, a Skip after
        # Done): its outcome is kept and what it asked for is finished.
        _finish_saved_action(db, fu)
        return "other_action"
    return state


def _finish_saved_action(db, record: dict) -> None:
    """A work-list card whose outcome another action already saved: write the
    next reminder THAT action asked for (once, under its key, with its date)
    so the card can leave the list without losing it (D69). Nothing to finish
    (no reminder asked for, or already written) is a no-op; a failed write is
    the 503 "Call saved. The next reminder was NOT set." and the card stays.
    Then THAT action's own audit row (D84), fixed id, once: its request may
    have ended in a 503 before the row was written, and staff moved on."""
    key = (record or {}).get("action_key")
    if not key:
        return
    if record.get("requested_next"):
        _schedule_next_once(db, record["requested_next"], key, call_saved=True)
    if record.get("saved_audit"):
        _nba_audit(record["saved_audit"], key)


def _finish_other_action_at(db, follow_up_id: str, action_key: str) -> bool:
    """The record ``follow_up_id`` was written by ANOTHER work-list action
    (a next reminder of an unlinked card): finish that action (its audit row)
    before this press is refused or the card leaves the list. A read failure
    is a 503; the card stays."""
    try:
        rec = db.get_collection("follow_ups").find_one({"follow_up_id": follow_up_id})
    except Exception as exc:  # noqa: BLE001
        logger.warning("[CRM] record %s unreadable: %s", follow_up_id, exc)
        raise HTTPException(status_code=503, detail=_LIST_UNREADABLE)
    if rec and rec.get("action_key") and rec["action_key"] != action_key:
        _finish_saved_action(db, rec)
        return True
    return False


def _refuse_closed_by_another(state, coll, store_id, day, array, customer_id) -> None:
    """A linked follow-up already closed with ANOTHER outcome keeps it (409)
    and the card leaves the list. The saved action's own next reminder was
    written first (_finish_saved_action), so taking the card off never loses
    it (D69) and a card whose list write failed never comes back all day."""
    if state in ("already_closed", "other_action"):
        _mark_list_entry_done(coll, store_id, day, array, customer_id)
        raise HTTPException(
            status_code=409,
            detail=_CHANGED_DETAILS if state == "other_action" else _ALREADY_RECORDED,
        )


def _replay_or_refuse(db, action_key: str, record_ids: list) -> None:
    """The card is already off today's list. The SAME action pressed again
    (a retry after a lost answer, a double press) is recognised by a record it
    wrote (or by its audit row) and goes on -- every step after this is
    write-once, so it repeats nothing and answers with the same ids. Anything else is a 409. A read
    failure is a 503, never a guess."""
    ids = [i for i in record_ids if i]
    try:
        mine = bool(ids) and db.get_collection("follow_ups").find_one(
            {"follow_up_id": {"$in": ids}, "action_key": action_key}
        ) is not None
        if not mine:
            # A card with no record to key on (no follow-up, no next date):
            # its audit row, written before the card left the list (D84).
            arepo = get_audit_repository()
            mine = arepo is not None and bool(arepo.find_by_id(f"AUD-CRM-{action_key}"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[CRM] replay check failed: %s", exc)
        raise HTTPException(status_code=503, detail=_OUTCOME_NOT_SAVED)
    if not mine:
        raise HTTPException(status_code=409, detail=_ALREADY_RECORDED)


def _mark_list_entry_done(coll, store_id: str, day: str, array: str, customer_id: str) -> None:
    """Take a customer off today's work-list (NBA card / reactivation entry).
    Runs AFTER the outcome is saved; a failure is a 503 telling staff to
    reload (a retry then answers already-recorded, never a second outcome)."""
    try:
        coll.find_one_and_update(
            {"store_id": store_id, "date": day, f"{array}.customer_id": customer_id},
            {"$set": {f"{array}.$.dismissed": True}},
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[CRM] work-list entry %s not cleared: %s", customer_id, exc)
        raise HTTPException(
            status_code=503,
            detail="The outcome was saved but the list could not be updated. Reload the list.",
        )


def _audit_spec(action: str, customer_id: str, store_id: str, current_user: dict,
                detail: dict) -> dict:
    """The audit row one work-list action owes, decided BEFORE its first
    write and stored on every record it writes (``saved_audit``), so whoever
    finishes the action later writes the row with the action's own user."""
    return {
        "action": action,
        "entity_id": customer_id,
        "store_id": store_id,
        "user_id": current_user.get("user_id") or current_user.get("id"),
        "user_name": current_user.get("full_name") or current_user.get("username"),
        "after_state": detail,
    }


def _saved_spec(db, action_key: str, record_ids: list, spec: dict) -> dict:
    """The audit identity THIS action saved on its first record
    (``saved_audit``): an identical retry pressed by someone else finishes the
    action under the person who saved it, never under the retrier (Codex
    PR-1428 r3 R3-A). No record yet (nothing saved, or a record from before
    saved_audit existed) -> this request's own spec. A read failure RAISES:
    the row is never written under a guessed person."""
    ids = [i for i in (record_ids or []) if i]
    if db is None or not ids:
        return spec
    rec = db.get_collection("follow_ups").find_one(
        {"follow_up_id": {"$in": ids}, "action_key": action_key,
         "saved_audit": {"$exists": True}}
    )
    return (rec or {}).get("saved_audit") or spec


def _nba_audit(spec: dict, action_key: str, saved: bool = True,
               db=None, record_ids: Optional[list] = None) -> None:
    """THE audit row of one work-list action, ONE per action: its id is fixed
    by the action (``AUD-CRM-<action_key>``) and ``_id`` is unique in Mongo, so
    a retry after a lost answer or a double press stores it once. D84: it is
    written AND read back before success is answered; a missing repository, a
    failed write or a row that cannot be confirmed is a 503 with the card
    still on the list, and the identical retry writes it. Two overlapping
    identical requests store one row and the hash chain stays whole: the
    shared append (audit_chain.append_audit_entry, #1411) leaves a seq whose
    insert was refused on its fixed id to the next writer, so GET
    /audit/verify stays intact (Codex PR-1428 r3 R3-B, native test)."""
    log_id = f"AUD-CRM-{action_key}"
    arepo = None
    try:
        arepo = get_audit_repository()
        if arepo is not None and not arepo.find_by_id(log_id):
            spec = _saved_spec(db, action_key, record_ids, spec)
            arepo.create(
                {
                    "log_id": log_id,
                    "action": spec["action"],
                    "entity_type": "customer",
                    "entity_id": spec["entity_id"],
                    "user_id": spec.get("user_id"),
                    "user_name": spec.get("user_name"),
                    "store_id": spec.get("store_id"),
                    "severity": "INFO",
                    "source": "crm.nba",
                    "before_state": {},
                    "after_state": spec.get("after_state") or {},
                }
            )
        written = arepo is not None and bool(arepo.find_by_id(log_id))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[CRM] audit row %s not written: %s", log_id, exc)
        written = False
    if not written:
        raise HTTPException(
            status_code=503,
            detail=_AUDIT_NOT_WRITTEN if saved else _AUDIT_NOT_WRITTEN_NOTHING_SAVED,
        )


@router.get("/nba/{store_id}")
async def get_nba_call_list(
    store_id: str = Path(..., description="Store ID"),
    date: Optional[str] = Query(
        None, description="YYYY-MM-DD; defaults to today (IST)"
    ),
    current_user: dict = Depends(get_current_user),
):
    """Today's ranked NBA call list for a store (max cards/day, 2 reserved VIP
    slots). Reads the MEGAPHONE-written nba_scores doc; if absent (the agent has
    not run yet), scores synchronously as a fallback. The internal `score` is
    NEVER in the response -- associates see `rank`. Dismissed cards are excluded.

    Store-scoped (validate_store_access): a store-scoped role gets 403 for another
    store. Fail-soft: no DB -> empty list."""
    from fastapi import HTTPException as _HX

    from ..dependencies import validate_store_access
    from ..services import nba_call_list as nba

    store_id = validate_store_access(store_id, current_user)
    db = _crm_get_db()
    target_date = date or nba._today_ist()
    if db is None:
        return {
            "store_id": store_id,
            "date": target_date,
            "generated_at": None,
            "cards": [],
        }

    try:
        doc = db.get_collection("nba_scores").find_one(
            {"store_id": store_id, "date": target_date}
        )
    except Exception as exc:  # noqa: BLE001
        # A failed read is not "no list today": rescoring here would show
        # cards without their follow-ups and forget today's done ones.
        logger.warning("[CRM] nba list read failed for %s: %s", store_id, exc)
        raise HTTPException(status_code=503, detail=_LIST_UNREADABLE)

    if doc:
        return {
            "store_id": store_id,
            "date": target_date,
            "generated_at": doc.get("generated_at"),
            "cards": nba.public_cards(doc.get("cards", [])),
        }

    # Fallback: score synchronously (capped) so the page is never empty just
    # because the agent has not ticked yet.
    cards = nba.score_nba(db, store_id, max_customers=200)
    return {
        "store_id": store_id,
        "date": target_date,
        "generated_at": datetime.utcnow().isoformat(),
        "cards": nba.public_cards(cards),
    }


@router.post("/nba/{store_id}/dismiss")
async def dismiss_nba_card(
    store_id: str = Path(..., description="Store ID"),
    body: NbaDismissBody = Body(...),
    current_user: dict = Depends(get_current_user),
):
    """Skip a card: mark it dismissed in today's nba_scores doc (single-doc
    update) and resolve its pre-created follow_up to status=skipped with the
    reason. Writes an audit row. A dismissed customer does not reappear today."""
    from ..dependencies import validate_store_access
    from ..services import nba_call_list as nba

    store_id = validate_store_access(store_id, current_user)
    db = _crm_get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")

    target_date = nba._today_ist()
    scores = db.get_collection("nba_scores")
    doc = scores.find_one(
        {"store_id": store_id, "date": target_date, "cards.customer_id": body.customer_id}
    )
    card = _nba_card_for(doc, body.customer_id) if doc else None
    follow_up_id = (card or {}).get("follow_up_id")
    key = _action_key("nba_dismiss", store_id, target_date, body.customer_id,
                      reason=body.reason)
    if card and card.get("dismissed"):
        _replay_or_refuse(db, key, [follow_up_id])
    spec = _audit_spec("nba.dismissed", body.customer_id, store_id, current_user,
                       {"reason": body.reason, "follow_up_id": follow_up_id})

    # Outcome first, through the shared open predicate: a closed follow-up
    # keeps its outcome (409), a failed write is a 503 and the card stays.
    if follow_up_id:
        from .follow_ups import close_follow_up_update

        state = _close_linked_follow_up(
            db, follow_up_id, store_id,
            close_follow_up_update(
                "skipped", body.reason, "",
                current_user.get("user_id") or current_user.get("id"),
                utc_now_iso(),
            ),
            key, spec,
        )
        _refuse_closed_by_another(state, scores, store_id, target_date, "cards",
                                  body.customer_id)
    elif card and _finish_other_action_at(
            db, _day_record_id("next", "nba", store_id, target_date, body.customer_id), key):
        # An unlinked card another action already saved (its next reminder):
        # that action is finished (its audit row) and its outcome is kept.
        _refuse_closed_by_another("other_action", scores, store_id, target_date, "cards",
                                  body.customer_id)

    # D84: the audit row BEFORE the card leaves the list and success is said.
    _nba_audit(spec, key, saved=bool(follow_up_id), db=db, record_ids=[follow_up_id])
    if card:
        _mark_list_entry_done(scores, store_id, target_date, "cards", body.customer_id)
    return {"ok": True}


@router.post("/nba/{store_id}/complete")
async def complete_nba_card(
    store_id: str = Path(..., description="Store ID"),
    body: NbaCompleteBody = Body(...),
    current_user: dict = Depends(get_current_user),
):
    """Complete a card after the staff member calls the customer: mark it
    dismissed in today's nba_scores doc, resolve the pre-created follow_up to
    status=completed with the outcome notes, and optionally insert a NEW follow_up
    for a scheduled next touch. Writes an audit row. NO message is sent -- this is
    a pure in-app record of a manual call (WhatsApp ban; F39 is dark)."""
    from ..dependencies import validate_store_access
    from ..services import nba_call_list as nba

    store_id = validate_store_access(store_id, current_user)
    db = _crm_get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")

    target_date = nba._today_ist()
    scores = db.get_collection("nba_scores")
    doc = scores.find_one(
        {"store_id": store_id, "date": target_date, "cards.customer_id": body.customer_id}
    )
    card = _nba_card_for(doc, body.customer_id) if doc else None
    follow_up_id = (card or {}).get("follow_up_id")
    key = _action_key("nba_complete", store_id, target_date, body.customer_id,
                      notes=body.outcome_notes, next=body.follow_up_scheduled_date)
    if card and card.get("dismissed"):
        _replay_or_refuse(db, key, [
            follow_up_id,
            _day_record_id("next", "nba", store_id, target_date, body.customer_id),
        ])

    now_iso = utc_now_iso()
    user_id = current_user.get("user_id") or current_user.get("id")
    next_doc = _next_doc(
        "nba", store_id, target_date, body.customer_id,
        {
            "customer_name": (card or {}).get("customer_name", ""),
            "customer_phone": (card or {}).get("customer_mobile", ""),
            "type": "general",
            "scheduled_date": body.follow_up_scheduled_date,
            "notes": "Scheduled from NBA call list",
            "created_at": now_iso,
        },
    ) if body.follow_up_scheduled_date else None
    spec = _audit_spec(
        "nba.completed", body.customer_id, store_id, current_user,
        {"follow_up_id": follow_up_id,
         "next_follow_up_id": next_doc["follow_up_id"] if next_doc else None},
    )
    if next_doc:
        next_doc["saved_audit"] = spec
    call_saved = False
    if follow_up_id:
        from .follow_ups import close_follow_up_update

        # L1-F48: the call's notes go into the attempt history; the card's
        # headline stays as the follow-up's context note. Saved FIRST through
        # the shared open predicate (Codex PR-1428 r1): a closed follow-up
        # keeps its outcome (409, and no next follow-up is added twice); a
        # failed write is a 503 and the card stays for the retry.
        state = _close_linked_follow_up(
            db, follow_up_id, store_id,
            close_follow_up_update(
                "completed", "completed", body.outcome_notes, user_id, now_iso
            ),
            key, spec, next_doc,
        )
        _refuse_closed_by_another(state, scores, store_id, target_date, "cards",
                                  body.customer_id)
        call_saved = state in ("closed", "own")
    elif card and _finish_other_action_at(
            db, _day_record_id("next", "nba", store_id, target_date, body.customer_id), key):
        # An unlinked card another action already saved (its next reminder):
        # that action is finished (its audit row) and its outcome is kept.
        _refuse_closed_by_another("other_action", scores, store_id, target_date, "cards",
                                  body.customer_id)

    # D69: the next reminder BEFORE the card leaves the list, written once.
    next_follow_up_id = None
    if next_doc:
        next_follow_up_id = _schedule_next_once_or_clear(
            db, next_doc, key, call_saved, scores, store_id, target_date, "cards",
            body.customer_id, bool(card),
        )
    # D84: the audit row BEFORE the card leaves the list and success is said.
    _nba_audit(spec, key, saved=call_saved or bool(next_follow_up_id), db=db,
               record_ids=[follow_up_id, next_follow_up_id])
    if card:
        _mark_list_entry_done(scores, store_id, target_date, "cards", body.customer_id)
    return {"ok": True, "next_follow_up_id": next_follow_up_id}


# ============================================================================
# F41 - Lapsed-patient reactivation (#41)
# An in-app, per-store REACTIVATION WORK-LIST of clinically lapsed patients (no
# confirmed order AND no prescription exam in the lapse window, default 24
# months). This is a WORK-LIST, not a message channel: nothing here sends
# WhatsApp/SMS and nothing mints a voucher. Marking an entry Reached/Skipped
# records an in-app reactivation_call follow_up doc (the durable audit), NEVER a
# provider send (WhatsApp ban -- STATUS COMMS DIRECTIVE; #41 reactivation-send is
# DEFERRED; F41 ships DARK exactly like the #39 NBA call list).
#
# Reuses the merged campaign_segments._resolve_lapsed_patient resolver + the
# persisted vip_churn_risk subdoc (READ, never recomputed). Lapse window + cohort
# size from E2 policy. Single-doc writes only (standalone Mongo, no transactions).
# ============================================================================


class ReactivationLogBody(BaseModel):
    customer_id: str = Field(..., description="Lapsed patient being actioned")
    outcome: Literal[
        "reached", "no_answer", "not_interested", "wrong_number", "scheduled_visit"
    ]
    notes: str = Field(default="", max_length=2000)
    follow_up_scheduled_date: Optional[str] = Field(
        default=None,
        description="Optional YYYY-MM-DD to schedule a next reactivation touch",
    )


def _reactivation_entry_for(doc: dict, customer_id: str) -> Optional[dict]:
    for e in (doc or {}).get("entries", []):
        if e.get("customer_id") == customer_id:
            return e
    return None


@router.get("/reactivation/{store_id}")
async def get_reactivation_worklist(
    store_id: str = Path(..., description="Store ID"),
    date: Optional[str] = Query(
        None, description="YYYY-MM-DD; defaults to today (IST)"
    ),
    preview: bool = Query(False, description="Read-only: never persists a cohort doc"),
    current_user: dict = Depends(get_current_user),
):
    """Today's reactivation work-list for a store: ranked lapsed patients (VIPs
    first, then most-lapsed), capped by the E2 cohort size. Reads the
    MEGAPHONE-built reactivation_cohorts doc; if absent, builds synchronously as a
    fallback so the page is never empty. `preview=true` ALWAYS computes live and
    NEVER persists (a pure read-only count for Settings).

    Store-scoped (validate_store_access): a store-scoped role gets 403 for another
    store. NO message is sent and NO voucher is minted -- this is an in-app
    work-list only. Fail-soft: no DB -> empty list."""
    from ..dependencies import validate_store_access
    from ..services import lapsed_reactivation as react

    store_id = validate_store_access(store_id, current_user)
    db = _crm_get_db()
    target_date = date or react._today_ist()
    if db is None:
        return {
            "store_id": store_id,
            "date": target_date,
            "generated_at": None,
            "entries": [],
        }

    if not preview:
        try:
            doc = db.get_collection("reactivation_cohorts").find_one(
                {"store_id": store_id, "date": target_date}
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[CRM] reactivation list read failed for %s: %s", store_id, exc)
            raise HTTPException(status_code=503, detail=_LIST_UNREADABLE)
        if doc:
            return {
                "store_id": store_id,
                "date": target_date,
                "generated_at": doc.get("generated_at"),
                "lapse_months": doc.get("lapse_months"),
                "entries": react.public_entries(doc.get("entries", [])),
            }

    # Fallback / preview: build synchronously (read-only -- no persist, no send).
    entries = react.build_cohort(db, store_id)
    return {
        "store_id": store_id,
        "date": target_date,
        "generated_at": datetime.utcnow().isoformat(),
        "entries": react.public_entries(entries),
    }


@router.post("/reactivation/{store_id}/log")
async def log_reactivation_outcome(
    store_id: str = Path(..., description="Store ID"),
    body: ReactivationLogBody = Body(...),
    current_user: dict = Depends(get_current_user),
):
    """Record the outcome of a reactivation outreach after the staff member calls
    / visits the lapsed patient: mark the entry done in today's
    reactivation_cohorts doc (single-doc update), resolve the linked
    reactivation_call follow_up (creating one if MEGAPHONE has not pre-created it),
    and optionally schedule a NEXT reactivation touch. Writes an audit row.

    A customer NOT on today's persisted work-list is a 404 (not_on_todays_list)
    and writes NOTHING -- an off-list outcome must not orphan a reactivation_call
    follow_up into the analytics (audit F41-P3).

    NO message is sent and NO voucher is minted -- this is a pure in-app record of
    a manual outreach (WhatsApp ban; F41 is dark)."""
    from ..dependencies import validate_store_access
    from ..services import lapsed_reactivation as react

    store_id = validate_store_access(store_id, current_user)
    db = _crm_get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")

    target_date = react._today_ist()
    cohorts = db.get_collection("reactivation_cohorts")
    doc = cohorts.find_one(
        {"store_id": store_id, "date": target_date, "entries.customer_id": body.customer_id}
    )
    entry = _reactivation_entry_for(doc, body.customer_id) if doc else None
    if entry is None:
        # Off-list outcome (audit F41-P3): the customer is NOT on today's
        # persisted work-list (no cohort doc for today, or no matching entry).
        # Inserting a reactivation_call follow_up here would orphan-pollute the
        # analytics, so record NOTHING and fail loudly.
        raise HTTPException(status_code=404, detail="not_on_todays_list")
    follow_up_id = entry.get("follow_up_id")
    now_iso = utc_now_iso()
    user_id = current_user.get("user_id") or current_user.get("id")
    reached = body.outcome in ("reached", "scheduled_visit")
    status = "completed" if reached else "skipped"
    next_doc = _next_doc(
        "reactivation", store_id, target_date, body.customer_id,
        {
            "customer_name": entry.get("customer_name", ""),
            "customer_phone": entry.get("customer_mobile", ""),
            "type": "reactivation_call",
            "scheduled_date": body.follow_up_scheduled_date,
            "notes": "Scheduled from reactivation work-list",
            "created_at": now_iso,
        },
    ) if body.follow_up_scheduled_date else None
    key = _action_key("reactivation", store_id, target_date, body.customer_id,
                      outcome=body.outcome, notes=body.notes,
                      next=body.follow_up_scheduled_date)
    # The record written when MEGAPHONE had not pre-created one: its id is
    # fixed per store / day / customer.
    own_record_id = "FU-{}-{}".format(
        target_date.replace("-", ""),
        hashlib.sha256(
            f"reactivation|{store_id}|{target_date}|{body.customer_id}".encode()
        ).hexdigest()[:8].upper(),
    )
    spec = _audit_spec(
        "reactivation.logged", body.customer_id, store_id, current_user,
        {"outcome": body.outcome, "follow_up_id": follow_up_id or own_record_id,
         "next_follow_up_id": next_doc["follow_up_id"] if next_doc else None},
    )
    if next_doc:
        next_doc["saved_audit"] = spec
    if entry.get("dismissed"):
        _replay_or_refuse(db, key, [
            follow_up_id or own_record_id,
            _day_record_id("next", "reactivation", store_id, target_date, body.customer_id),
        ])

    if follow_up_id:
        from .follow_ups import close_follow_up_update

        state = _close_linked_follow_up(
            db, follow_up_id, store_id,
            close_follow_up_update(status, body.outcome, body.notes, user_id, now_iso),
            key, spec, next_doc,
        )
        _refuse_closed_by_another(state, cohorts, store_id, target_date, "entries",
                                  body.customer_id)
        call_saved = state in ("closed", "own")
    else:
        call_saved = True
        # MEGAPHONE had not pre-created one (e.g. synchronous fallback work-list):
        # write the in-app reactivation_call follow_up RECORD now (NOT a message).
        # Its id is fixed per store / day / customer and is also its _id, so two
        # overlapping requests or a retry after a lost answer find the same
        # record (a CHANGED retry is a 409); a failed write is a 503.
        follow_up_id = own_record_id
        records = db.get_collection("follow_ups")
        try:
            _insert_once(
                records,
                {
                    "follow_up_id": follow_up_id,
                    "customer_id": body.customer_id,
                    "customer_name": entry.get("customer_name", ""),
                    "customer_phone": entry.get("customer_mobile", ""),
                    "store_id": store_id,
                    "type": "reactivation_call",
                    "scheduled_date": target_date,
                    "status": status,
                    "outcome": body.outcome,
                    "notes": body.notes,
                    "created_at": now_iso,
                    "completed_at": now_iso,
                    "completed_by": user_id,
                    "requested_next": next_doc,
                    "saved_audit": spec,
                },
                key,
            )
        except HTTPException:
            # Saved by another action: its outcome is kept (409). What THAT
            # action asked for is finished, then the entry leaves the list
            # (D69) -- it never sticks behind an outcome already saved.
            try:
                saved = records.find_one({"follow_up_id": follow_up_id}) or {}
            except Exception as exc:  # noqa: BLE001
                logger.warning("[CRM] reactivation record %s unreadable: %s", follow_up_id, exc)
                raise HTTPException(status_code=503, detail=_LIST_UNREADABLE)
            _finish_saved_action(db, saved)
            _mark_list_entry_done(cohorts, store_id, target_date, "entries", body.customer_id)
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("[CRM] reactivation record %s not saved: %s", follow_up_id, exc)
            raise HTTPException(status_code=503, detail=_OUTCOME_NOT_SAVED)

    # D69: the next reminder BEFORE the entry leaves the list, written once.
    next_follow_up_id = None
    if next_doc:
        next_follow_up_id = _schedule_next_once_or_clear(
            db, next_doc, key, call_saved, cohorts, store_id, target_date, "entries",
            body.customer_id, True,
        )
    # D84: the audit row BEFORE the entry leaves the list and success is said.
    _nba_audit(spec, key, db=db, record_ids=[follow_up_id, next_follow_up_id])
    _mark_list_entry_done(cohorts, store_id, target_date, "entries", body.customer_id)
    return {
        "ok": True,
        "follow_up_id": follow_up_id,
        "next_follow_up_id": next_follow_up_id,
    }


@router.get("/reactivation/{store_id}/analytics")
async def get_reactivation_analytics(
    store_id: str = Path(..., description="Store ID"),
    days: int = Query(90, ge=1, le=365, description="Look-back window (days)"),
    current_user: dict = Depends(get_current_user),
):
    """Reactivation outcomes for a store over the look-back window, aggregated from
    the in-app reactivation_call follow_up records (the durable outcome log -- NOT
    a notification/send log). Returns total reached / no_answer / not_interested /
    scheduled_visit + the count of patients currently on the live work-list.

    Store-scoped. Read-only. Fail-soft: no DB -> zeroed envelope."""
    from ..dependencies import validate_store_access
    from ..services import lapsed_reactivation as react

    store_id = validate_store_access(store_id, current_user)
    db = _crm_get_db()
    empty = {
        "store_id": store_id,
        "window_days": days,
        "logged": 0,
        "reached": 0,
        "no_answer": 0,
        "not_interested": 0,
        "scheduled_visit": 0,
        "wrong_number": 0,
        "currently_lapsed": 0,
    }
    if db is None:
        return empty

    since_iso = (utc_now_naive() - timedelta(days=days)).isoformat()
    counts = {
        "reached": 0,
        "no_answer": 0,
        "not_interested": 0,
        "scheduled_visit": 0,
        "wrong_number": 0,
    }
    logged = 0
    try:
        for fu in (
            db.get_collection("follow_ups")
            .find(
                {
                    "store_id": store_id,
                    "type": "reactivation_call",
                    "completed_at": {"$gte": since_iso},
                },
                {"_id": 0, "outcome": 1},
            )
            .limit(50000)
        ):
            logged += 1
            oc = str(fu.get("outcome") or "")
            if oc in counts:
                counts[oc] += 1
    except Exception:  # noqa: BLE001
        pass

    currently_lapsed = 0
    try:
        currently_lapsed = len(react.build_cohort(db, store_id))
    except Exception:  # noqa: BLE001
        currently_lapsed = 0

    return {
        "store_id": store_id,
        "window_days": days,
        "logged": logged,
        **counts,
        "currently_lapsed": currently_lapsed,
    }


@router.get("/customers/{customer_id}/cl-refill-status")
async def get_cl_refill_status(
    customer_id: str = Path(..., description="Customer ID"),
    current_user: dict = Depends(get_current_user),
):
    """
    Contact-lens auto-refill signal for a customer (CRM-2).

    Looks at the customer's most recent contact-lens order, uses the SKU's
    pack_size + daily_wear flag (assumed 1 lens/eye/day for daily disposables,
    or pack_size/30 days for monthlies) to predict when they will run out,
    and returns a refill_due_date + days_remaining.

    No supplied CL order -> has_cl_history false. Orders that cannot be read
    (no DB, a failed query) -> 503, so "no history" is never a guess.

    GET /crm/customers/{customer_id}/cl-refill-status
    """
    db_conn = _crm_get_db()
    empty = {
        "customer_id": customer_id,
        "has_cl_history": False,
        "refill_due_date": None,
        "days_remaining": None,
        "last_cl_order_id": None,
        "last_cl_order_date": None,
        "sku": None,
        "modality": None,
        "pack_size": None,
        "note": "No contact-lens order history found",
    }
    # Object-level store scope, the SAME rule + non-disclosing 404 as the 360
    # view (L1-F17): this payload is the customer's last order id/date, SKU and
    # pack -- a guessed id from another shop must not even confirm it exists.
    customer = db.query_customer(customer_id)
    if not customer or not customer_in_scope(customer, current_user):
        raise HTTPException(status_code=404, detail="Customer not found")
    from ..services import cl_refill as clr

    # THE supply rule + CL categories + refill clock the store worklist uses
    # (L1-F18/F19, D50): received CL orders only (selected BEFORE the limit,
    # so newer frame sales never hide them), one clock per product / eye, the
    # earliest due drives. An unreadable history is a 503, never "No
    # contact-lens order history found".
    if db_conn is None:
        raise HTTPException(status_code=503, detail="Order history unavailable; try again")
    try:
        supplies = clr.latest_supplies(
            db_conn.get_collection("orders"), {"customer_id": customer_id}
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[CRM] cl-refill-status failed for %s: %s", customer_id, exc)
        raise HTTPException(status_code=503, detail="Order history unavailable; try again")
    refill = clr.earliest_refill(supplies)
    if refill is None:
        return empty
    days_remaining = refill["days_remaining"]

    return {
        "customer_id": customer_id,
        "has_cl_history": True,
        "refill_due_date": refill["refill_due_date"],
        "days_remaining": days_remaining,
        "last_cl_order_id": refill["last_cl_order_id"],
        "last_cl_order_date": refill["last_cl_order_date"],
        "sku": refill["sku"] or "",
        "modality": refill["modality"],
        "pack_size": refill["pack_size"],
        "note": (
            "Refill overdue"
            if days_remaining < 0
            else (
                "Refill due within 7 days"
                if days_remaining <= 7
                else "Refill due within 30 days" if days_remaining <= 30 else None
            )
        ),
    }


# ---------------------------------------------------------------------------
# CL auto-refill IN-APP trigger (CRM-2 phase 2): a store worklist + a deduped
# SYSTEM-task creator. NO outbound message -- the customer-facing WhatsApp/SMS
# send stays dark. Staff follow-up only.
# ---------------------------------------------------------------------------


class CLRefillReminderBody(BaseModel):
    """Optional knobs for the reminder-creator. Defaults match the worklist."""

    due_within_days: int = Field(
        14, ge=0, le=120, description="Refill-due horizon (days)"
    )
    assigned_to: Optional[str] = Field(
        None, description="User to own the reminder tasks (default: the actor)"
    )


def _due_refills_or_503(store_id: str, due_within_days: int) -> List[dict]:
    """The store's refill-due rows, or 503 when the orders cannot be read: an
    empty worklist must mean nobody is due (L1-F19), and the reminder creator
    must not report "0 candidates" for an outage."""
    from ..services import cl_refill as clr

    db_conn = _crm_get_db()
    if db_conn is None:
        raise HTTPException(status_code=503, detail="Order history unavailable; try again")
    try:
        return clr.scan_due_refills(db_conn, store_id, due_within_days=due_within_days)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[CRM] cl-refill worklist failed for %s: %s", store_id, exc)
        raise HTTPException(status_code=503, detail="Order history unavailable; try again")


@router.get("/cl-refill/{store_id}/due")
async def get_cl_refill_worklist(
    store_id: str = Path(..., description="Store ID"),
    due_within_days: int = Query(
        14, ge=0, le=120, description="Refill-due horizon (days)"
    ),
    current_user: dict = Depends(get_current_user),
):
    """In-app CL refill-due worklist for a store: customers whose contact-lens
    refill is due within the horizon (default 14 days) or already overdue,
    most-overdue first. Read-only -- NO message sent.

    Store-scoped (validate_store_access): a store-scoped role gets 403 for
    another store. Orders that cannot be read -> 503, never an empty list.
    """
    from ..dependencies import validate_store_access

    store_id = validate_store_access(store_id, current_user)
    rows = _due_refills_or_503(store_id, due_within_days)
    return {
        "store_id": store_id,
        "due_within_days": due_within_days,
        "generated_at": datetime.utcnow().isoformat(),
        "count": len(rows),
        "overdue_count": sum(1 for r in rows if r.get("overdue")),
        "items": rows,
    }


@router.post("/cl-refill/{store_id}/create-reminders")
async def create_cl_refill_reminders(
    store_id: str = Path(..., description="Store ID"),
    body: CLRefillReminderBody = Body(default=CLRefillReminderBody()),
    current_user: dict = Depends(get_current_user),
):
    """Turn the CL refill-due worklist into deduped in-app SYSTEM tasks (the
    SAME task engine the SLA/variance reminders use, so each rides the existing
    bell + escalation ladder). One task PER due customer, deduped by
    source_ref=cl_refill:{customer_id}:{refill_due_date} so a re-run never
    double-creates. NO outbound message is sent.

    Store-scoped. Manager+ (creating follow-up work for the store).
    """
    from ..dependencies import validate_store_access
    from ..services import cl_refill as clr

    _MANAGE = {"SUPERADMIN", "ADMIN", "AREA_MANAGER", "STORE_MANAGER"}
    roles = {str(r).upper() for r in (current_user.get("roles", []) or [])}
    if not (roles & _MANAGE):
        raise HTTPException(
            status_code=403, detail="not permitted to create refill reminders"
        )

    store_id = validate_store_access(store_id, current_user)
    rows = _due_refills_or_503(store_id, body.due_within_days)

    repo = get_task_repository()
    assigned_to = body.assigned_to or current_user.get("user_id")
    created: List[dict] = []
    deduped = 0
    for r in rows:
        cid = r.get("customer_id")
        due_date = r.get("refill_due_date")
        days = int(r.get("days_remaining") or 0)
        name = r.get("customer_name") or cid
        when = "overdue" if r.get("overdue") else f"due in {days}d"
        task = create_system_task(
            repo,
            title=f"Contact-lens refill {when}: {name}",
            description=(
                f"Customer {name} ({cid}) is {when} for a contact-lens refill "
                f"(due {due_date}, last order {r.get('last_cl_order_id')}). "
                f"Call to reorder. SKU {r.get('sku') or 'n/a'}, "
                f"modality {r.get('modality') or 'n/a'}."
            ),
            priority=clr.refill_task_priority(days),
            category="CRM",
            store_id=store_id,
            dedupe_ref=f"cl_refill:{cid}:{due_date}",
            assigned_to=assigned_to,
        )
        if task is None:
            deduped += 1
        else:
            created.append(
                {"task_id": task.get("task_id"), "customer_id": cid}
            )

    return {
        "store_id": store_id,
        "due_within_days": body.due_within_days,
        "candidates": len(rows),
        "created": len(created),
        "deduped": deduped,
        "tasks": created,
    }


@router.get("/customers/{customer_id}/return-risk")
async def get_customer_return_risk(
    customer_id: str = Path(..., description="Customer ID"),
    current_user: dict = Depends(get_current_user),
):
    """
    Return-abuse / serial-returner risk signal for a customer (CRM-5).

    Computes the customer's return-rate (returns / orders) and total return
    count from the `returns` collection. Flags customers with >= 3 returns or
    a return_rate >= 30% as HIGH risk, 1-2 returns or 15-29% rate as MEDIUM,
    else LOW (or NONE for no history). This is an ADVISORY read-only signal
    -- it never blocks a transaction. The risk score is surfaced on Customer
    360 for staff visibility.

    Fail-soft: returns NONE risk when the DB is unavailable.

    GET /crm/customers/{customer_id}/return-risk
    """
    db_conn = _crm_get_db()
    if db_conn is None:
        return {
            "customer_id": customer_id,
            "return_count": 0,
            "order_count": 0,
            "return_rate_pct": 0.0,
            "risk_level": "NONE",
            "note": "Database unavailable",
        }

    try:
        # Count orders (non-cancelled, non-draft).
        order_count = 0
        try:
            order_count = db_conn.get_collection("orders").count_documents(
                {
                    "customer_id": customer_id,
                    "status": {"$nin": ["CANCELLED", "DRAFT"]},
                }
            )
        except Exception:
            pass

        # Count returns linked to this customer.
        return_count = 0
        total_returned_value = 0.0
        try:
            for rdoc in db_conn.get_collection("returns").find(
                {"customer_id": customer_id},
                {"_id": 0, "returned_value": 1, "return_type": 1},
            ):
                return_count += 1
                total_returned_value += float(rdoc.get("returned_value") or 0)
        except Exception:
            pass

        return_rate_pct = (
            round(return_count / order_count * 100, 1) if order_count > 0 else 0.0
        )

        # Risk band: advisory only — never blocks a transaction.
        if return_count >= 3 or return_rate_pct >= 30.0:
            risk_level = "HIGH"
        elif return_count >= 1 or return_rate_pct >= 15.0:
            risk_level = "MEDIUM"
        elif return_count > 0:
            risk_level = "LOW"
        else:
            risk_level = "NONE"

        return {
            "customer_id": customer_id,
            "return_count": return_count,
            "order_count": order_count,
            "return_rate_pct": return_rate_pct,
            "total_returned_value": round(total_returned_value, 2),
            "risk_level": risk_level,
            "note": (
                "Advisory only — does not block transactions. "
                "Review before issuing refund."
                if risk_level == "HIGH"
                else None
            ),
        }
    except Exception as exc:
        logger.warning("[CRM] return-risk failed for %s: %s", customer_id, exc)
        return {
            "customer_id": customer_id,
            "return_count": 0,
            "order_count": 0,
            "return_rate_pct": 0.0,
            "risk_level": "NONE",
            "note": "Error computing return risk",
        }


# ============================================================================
# HELPER FUNCTIONS
# ============================================================================


def _to_dt(value) -> Optional[datetime]:
    """Tolerant date coercion -- the single safe entry point for any value that
    might be a datetime, an ISO string, or None/empty.

    Mongo stores created_at / order_date / issue_date as native datetime
    objects, but legacy/imported rows (or other code paths) may carry ISO
    strings, naive datetimes, None, or even garbage. The old code blindly
    called value.replace("Z","+00:00") -- a str method -- on these, which
    raised AttributeError on a datetime/None and got masked by the generic
    except as a 500. This coerces ALL of those to an aware UTC datetime (or
    None), and never calls .replace on a non-str.
    """
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        # Attach UTC if naive, matching the aware-datetime convention elsewhere.
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value
    if isinstance(value, date):
        # Plain date -> midnight UTC.
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (ValueError, TypeError):
            return None
    return None


def _to_iso(value) -> Optional[str]:
    """Coerce a datetime/str/None to an ISO-8601 string for response bodies.

    The Customer360 / stats / loyalty response models declare created_at /
    member_since / customer_since_date as required `str`; Mongo hands us a
    datetime, which pydantic will NOT auto-coerce to str -> 422 -> 500. This
    normalises both shapes to a string (and falls back to str() rather than
    crashing on an odd type)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        return value
    return str(value)


def _calculate_customer_stats(customer: dict, orders: list) -> dict:
    """Calculate customer engagement and value statistics"""
    total_lifetime_value = sum(order.get("total_amount", 0) for order in orders)
    total_orders = len(orders)
    avg_order_value = total_lifetime_value / total_orders if total_orders > 0 else 0

    last_order = orders[0] if orders else None
    customer_since = _to_dt(customer.get("created_at"))
    if customer_since is not None:
        months_as_customer = (
            datetime.now(customer_since.tzinfo) - customer_since
        ).days / 30
        visit_frequency = total_orders / max(1, months_as_customer)
    else:
        # Unknown signup date -> avoid dividing by an unknown tenure.
        visit_frequency = float(total_orders)

    return {
        "total_lifetime_value": round(total_lifetime_value, 2),
        "total_orders": total_orders,
        "last_order_date": _to_iso(last_order.get("order_date")) if last_order else None,
        "last_order_amount": (last_order.get("total_amount") if last_order else None),
        "customer_since_date": _to_iso(customer.get("created_at")) or "",
        "preferred_store": customer.get("store_id", "Main Store"),
        "average_order_value": round(avg_order_value, 2),
        "visit_frequency": round(visit_frequency, 1),
        "referral_count": 0,
        "active_loans": 0,
    }


def _calculate_loyalty_tier(lifetime_value: float, created_at: str,
                             customer_id: str = "", customer_doc: dict = None) -> dict:
    """Calculate loyalty tier based on lifetime value.

    Reads the real points balance from the loyalty_accounts ledger when
    customer_id is supplied (fail-soft to 0 if the account does not exist or the
    DB is unavailable). `points` / `total_points_earned` / `redeemed_points` were
    previously fabricated as rupee amounts cast to int -- that is wrong; loyalty
    points are earned at the configured rate, not 1pt-per-rupee.
    Also populates birthday_month from the customer DOB if available.
    """
    if lifetime_value >= 100000:
        tier = "Diamond"
    elif lifetime_value >= 50000:
        tier = "Platinum"
    elif lifetime_value >= 25000:
        tier = "Gold"
    elif lifetime_value >= 10000:
        tier = "Silver"
    else:
        tier = "Bronze"

    thresholds = {
        "Bronze": 10000,
        "Silver": 25000,
        "Gold": 50000,
        "Platinum": 100000,
        "Diamond": 100000,
    }
    next_threshold = thresholds[tier]
    points_to_next = max(0, next_threshold - lifetime_value)

    # Read real points balance from the loyalty_accounts ledger.
    balance_points = 0
    lifetime_earned = 0
    lifetime_redeemed = 0
    if customer_id:
        try:
            acct_repo = get_loyalty_account_repository()
            if acct_repo is not None:
                acct = acct_repo.find_or_create(customer_id)
                if acct:
                    balance_points = int(acct.get("balance_points") or 0)
                    lifetime_earned = int(acct.get("lifetime_earned") or 0)
                    lifetime_redeemed = int(acct.get("lifetime_redeemed") or 0)
        except Exception:
            pass  # fail-soft: leave zeros rather than 500 the caller

    # Birthday month from customer DOB field (multiple possible keys).
    birthday_month = None
    if customer_doc:
        dob = (
            customer_doc.get("dob")
            or customer_doc.get("date_of_birth")
            or customer_doc.get("birthday")
        )
        if dob:
            try:
                if isinstance(dob, str):
                    dob = dob[:10]  # "YYYY-MM-DD" prefix
                    birthday_month = int(dob.split("-")[1])
                elif hasattr(dob, "month"):
                    birthday_month = dob.month
            except Exception:
                birthday_month = None

    return {
        "tier": tier,
        "points": balance_points,
        "points_to_next_tier": int(points_to_next),
        "redeemed_points": lifetime_redeemed,
        "total_points_earned": lifetime_earned,
        "member_since": created_at,
        "birthday_month": birthday_month,
    }


def _add_prescription_status(prescription: dict) -> dict:
    """Add renewal status to prescription data.

    Tolerates a None / datetime / missing issue_date (legacy rows) and a
    legacy null id by falling back to prescription_id / id / _id. When the
    issue date is unknown we return status "unknown" rather than crashing.
    issue_date / expiry_date are normalised to ISO strings for the response
    model (which declares them as str)."""
    issue_date = _to_dt(prescription.get("issue_date"))
    expiry_date = _to_dt(prescription.get("expiry_date"))

    renewal_status = "unknown" if issue_date is None else "current"
    days_until_renewal = None

    if expiry_date is not None:
        today = datetime.now(expiry_date.tzinfo)
        days_until = (expiry_date - today).days
        days_until_renewal = max(0, days_until)

        if days_until < 0:
            renewal_status = "expired"
        elif days_until <= 30:
            renewal_status = "upcoming"
        elif issue_date is not None:
            renewal_status = "current"

    # Resolve an id even for legacy docs that never stored one.
    resolved_id = (
        prescription.get("id")
        or prescription.get("prescription_id")
        or prescription.get("_id")
    )

    return {
        **prescription,
        "id": str(resolved_id) if resolved_id is not None else None,
        "issue_date": _to_iso(prescription.get("issue_date")),
        "expiry_date": _to_iso(prescription.get("expiry_date")),
        "renewal_status": renewal_status,
        "days_until_renewal": days_until_renewal,
    }


def _determine_lifecycle_phase(customer: dict, orders: list) -> dict:
    """Determine customer lifecycle phase"""
    if not orders:
        return {
            "phase": "prospect",
            "reason": "No purchase history",
            "recommended_action": "Send welcome offer and introduction email",
        }

    customer_since = _to_dt(customer.get("created_at"))
    if customer_since is not None:
        days_since_signup = (
            datetime.now(customer_since.tzinfo) - customer_since
        ).days
        if days_since_signup <= 90:
            return {
                "phase": "new",
                "reason": "First purchase within 90 days",
                "recommended_action": "Send product recommendations and loyalty program details",
            }

    last_order_date = _to_dt(orders[0].get("order_date"))
    days_since_purchase = (
        (datetime.now(last_order_date.tzinfo) - last_order_date).days
        if last_order_date is not None
        else None
    )
    total_lifetime_value = sum(order.get("total_amount", 0) for order in orders)

    if total_lifetime_value >= 100000 or len(orders) >= 20:
        return {
            "phase": "vip",
            "reason": "High lifetime value or frequent buyer",
            "recommended_action": "Exclusive offers, priority support, VIP events",
        }

    if days_since_purchase is not None and days_since_purchase > 365:
        return {
            "phase": "inactive",
            "reason": f"No purchases in {days_since_purchase} days",
            "recommended_action": "Win-back campaign with special discounts",
        }

    if days_since_purchase is not None and days_since_purchase > 180:
        return {
            "phase": "at_risk",
            "reason": f"No purchases in {days_since_purchase} days",
            "recommended_action": "Re-engagement email with personalized offers",
        }

    recency = (
        f"last order {days_since_purchase} days ago"
        if days_since_purchase is not None
        else "purchase history on file"
    )
    return {
        "phase": "active",
        "reason": f"Regular purchases, {recency}",
        "recommended_action": "Continue regular engagement and loyalty rewards",
    }


_SEGMENT_DEFS = [
    (
        "champions",
        "Champions",
        "Recent, frequent, high-value purchases. VIP tier customers.",
    ),
    ("loyal", "Loyal Customers", "Consistent, regular purchases. Repeat buyers."),
    ("big_spenders", "Big Spenders", "High lifetime value regardless of recency."),
    ("at_risk", "At Risk", "Were regular, now declining engagement."),
    ("lost", "Lost Customers", "No activity in 12+ months."),
]

def _crm_get_db():
    try:
        from ..dependencies import get_db

        conn = get_db()
        if conn is not None and conn.is_connected:
            return conn.db
    except Exception:
        pass
    return None


def _norm_phone(v) -> str:
    if not v:
        return ""
    digits = re.sub(r"\D", "", str(v))
    return digits[-10:] if len(digits) >= 10 else digits


def _empty_segments() -> list:
    return [
        {
            "segment_id": k,
            "segment_name": n,
            "customer_count": 0,
            "avg_lifetime_value": 0,
            "description": d,
        }
        for k, n, d in _SEGMENT_DEFS
    ]


def _perform_rfm_segmentation(customers: list) -> list:
    """Real RFM segmentation computed from the orders collection.

    Each customer is matched to their orders by customer_id (native) or by
    normalised phone (TechCherry orders carry customer_phone, not id). We
    derive Recency (days since last order), Frequency (order count) and
    Monetary (total spend) and bucket purchasers into the five segments.
    Customers with no matched orders are prospects, not an RFM segment, so
    they are excluded rather than padding "Lost". Returns honest zero counts
    when the DB is unavailable. Previously this returned all-zeros (a stub).
    """
    db_conn = _crm_get_db()
    if db_conn is None or not customers:
        return _empty_segments()

    by_cid: dict = {}
    by_phone: dict = {}
    try:
        orders_coll = db_conn.get_collection("orders")
        cursor = orders_coll.find(
            {"status": {"$in": SALE_DONE_ANY_CASE}},
            {
                "_id": 0,
                "customer_id": 1,
                "customer_phone": 1,
                "grand_total": 1,
                "total_amount": 1,
                "created_at": 1,
            },
        ).limit(50000)
        for o in cursor:
            amt = float(o.get("grand_total") or o.get("total_amount") or 0)
            dt = o.get("created_at")
            for key_map, key in (
                (by_cid, o.get("customer_id")),
                (by_phone, _norm_phone(o.get("customer_phone"))),
            ):
                if not key:
                    continue
                rec = key_map.setdefault(
                    key, {"count": 0, "monetary": 0.0, "last": None}
                )
                rec["count"] += 1
                rec["monetary"] += amt
                if dt and (rec["last"] is None or dt > rec["last"]):
                    rec["last"] = dt
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("RFM order aggregation failed: %s", exc)
        return _empty_segments()

    now = datetime.utcnow()

    def _recency_days(last):
        if not last:
            return None
        try:
            if isinstance(last, str):
                last = datetime.fromisoformat(last.replace("Z", "+00:00"))
            if getattr(last, "tzinfo", None) is not None:
                last = last.replace(tzinfo=None)
            return (now - last).days
        except Exception:
            return None

    buckets = {k: {"count": 0, "ltv_sum": 0.0} for k, _, _ in _SEGMENT_DEFS}

    for c in customers:
        stats = by_cid.get(c.get("customer_id"))
        if not stats:
            ph = _norm_phone(c.get("mobile") or c.get("phone"))
            stats = by_phone.get(ph) if ph else None
        if not stats or stats["count"] == 0:
            continue  # no purchase history → prospect, not an RFM segment

        freq = stats["count"]
        monetary = stats["monetary"]
        rdays = _recency_days(stats["last"])
        rdays = rdays if rdays is not None else 99999

        if rdays <= 90 and freq >= 3:
            seg = "champions"
        elif freq >= 3:
            seg = "loyal"
        elif monetary >= 25000:
            seg = "big_spenders"
        elif rdays <= 365:
            seg = "at_risk"
        else:
            seg = "lost"
        buckets[seg]["count"] += 1
        buckets[seg]["ltv_sum"] += monetary

    return [
        {
            "segment_id": k,
            "segment_name": n,
            "customer_count": buckets[k]["count"],
            "avg_lifetime_value": (
                round(buckets[k]["ltv_sum"] / buckets[k]["count"], 2)
                if buckets[k]["count"]
                else 0
            ),
            "description": d,
        }
        for k, n, d in _SEGMENT_DEFS
    ]


# Exactly what the churn panel renders, and nothing else. Spreading the whole
# customer document was how a contact list became a data export: address,
# credit limit, GSTIN, store-credit balance and the family members all rode
# along on every row. Adding a field here is a deliberate act.
_CHURN_ROW_FIELDS = (
    "customer_id",
    "name",
    "phone",
    "mobile",
    "email",
    "loyalty_points",
    "total_purchases",
    "last_order_date",
    "last_purchase_date",
    "created_at",
)


def _churn_row(customer: dict, risk_level: str, days, count) -> dict:
    """One churn-list row: the rendered fields plus the three annotations."""
    row = {k: customer.get(k) for k in _CHURN_ROW_FIELDS if k in customer}
    row["churn_risk_level"] = risk_level
    row["days_since_last_purchase"] = days
    row["total_orders"] = count
    return row


def _identify_churn_risk_customers(customers: list, risk_level: str) -> list:
    """Identify customers at risk of churning using real recency-based signals.

    High:   no purchases in 180+ days (was previously active with >=1 order).
    Medium: 91-179 days since last purchase.
    Low:    31-90 days since last purchase with a declining order trend.

    Previously this was a stub that only handled 'high' via a phantom
    loyalty_points field on the customer doc (CRM-3 fix). Now we look up
    actual orders from the orders collection.
    """
    # Recency thresholds (days since last purchase).
    THRESHOLDS = {
        "high": (180, None),  # >= 180 days
        "medium": (91, 179),  # 91-179 days
        "low": (31, 90),  # 31-90 days
    }
    bounds = THRESHOLDS.get(risk_level)
    if bounds is None:
        return []
    lo, hi = bounds

    db_conn = _crm_get_db()
    if db_conn is None or not customers:
        return []

    # Build a recency map: customer_id -> days since last purchase.
    cid_set = {c.get("customer_id") for c in customers if c.get("customer_id")}
    recency_map: dict = {}
    if cid_set:
        try:
            pipeline = [
                {"$match": {"customer_id": {"$in": list(cid_set)}}},
                {
                    "$group": {
                        "_id": "$customer_id",
                        "last": {"$max": "$created_at"},
                        "count": {"$sum": 1},
                    }
                },
            ]
            now = datetime.utcnow()
            for row in db_conn.get_collection("orders").aggregate(pipeline):
                cid = row["_id"]
                last_raw = row.get("last")
                count = row.get("count", 0)
                if not last_raw or count == 0:
                    continue
                try:
                    if isinstance(last_raw, str):
                        last_raw = datetime.fromisoformat(
                            last_raw.replace("Z", "+00:00")
                        )
                    if getattr(last_raw, "tzinfo", None) is not None:
                        last_raw = last_raw.replace(tzinfo=None)
                    days = (now - last_raw).days
                    recency_map[cid] = {"days": days, "count": count}
                except Exception:
                    pass
        except Exception as exc:
            logger.warning("[CHURN] recency aggregation failed: %s", exc)
            return []

    at_risk = []
    for customer in customers:
        cid = customer.get("customer_id")
        rec = recency_map.get(cid)
        if rec is None:
            # No orders at all — not a "churned" customer, so not in any band.
            continue
        days = rec["days"]
        count = rec["count"]
        # Only flag previously active customers (at least one order).
        if count == 0:
            continue
        in_band = days >= lo and (hi is None or days <= hi)
        if in_band:
            at_risk.append(_churn_row(customer, risk_level, days, count))
    return at_risk


# ============================================================================
# F43 - Centralized VIP personal-triggers engine (STAFF_ALERT slice, DARK)
# ============================================================================
# A VIP customer's personal events (wedding anniversary, birthday + N days, a
# recurring cadence, a one-shot custom date) drive an IN-APP STAFF ALERT a few
# days BEFORE the event so the store can reach out personally. This is the
# STAFF_ALERT slice: it creates a follow_up work-list row + an in-app
# notification (mirroring the VIP-churn intervene + MEGAPHONE _scan_rx_expiring
# patterns). The customer-MESSAGE channel for #43 is DEFERRED under the
# WhatsApp ban -- nothing is sent here; any future customer send would ride
# notification_service as a PENDING row gated by DISPATCH_MODE.
#
# Pure date math + persistence live in api/services/vip_triggers.py.
# ============================================================================

from ..services import vip_triggers as _vtr  # noqa: E402

# Write/manage: CRM management roles. Read also adds CATALOG_MANAGER/OPTOMETRIST
# per the crm.py read-norms (they see the 360 view).
_VIP_WRITE_ROLES = ("STORE_MANAGER", "AREA_MANAGER", "ADMIN", "SUPERADMIN")
_VIP_READ_ROLES = (
    "STORE_MANAGER",
    "AREA_MANAGER",
    "ADMIN",
    "SUPERADMIN",
    "CATALOG_MANAGER",
    "OPTOMETRIST",
)


class VipProfileBody(BaseModel):
    vip_tags: Optional[List[str]] = Field(default=None, max_length=20)
    vip_override: Optional[bool] = None
    note: Optional[str] = Field(default=None, max_length=1000)


class PersonalTriggerCreate(BaseModel):
    customer_id: str = Field(..., min_length=1)
    type: Literal["ANNIVERSARY", "BIRTHDAY_PLUS_N", "RECURRING", "CUSTOM_DATE"]
    base_date: str = Field(..., description="YYYY-MM-DD anchor event date")
    label: str = Field(default="", max_length=120)
    lead_time_days: int = Field(default=7, ge=0, le=365)
    recur_every_days: Optional[int] = Field(default=None, ge=1)
    plus_n_days: Optional[int] = Field(default=None, ge=0)
    store_id: Optional[str] = None


class PersonalTriggerUpdate(BaseModel):
    type: Optional[
        Literal["ANNIVERSARY", "BIRTHDAY_PLUS_N", "RECURRING", "CUSTOM_DATE"]
    ] = None
    base_date: Optional[str] = None
    label: Optional[str] = Field(default=None, max_length=120)
    lead_time_days: Optional[int] = Field(default=None, ge=0, le=365)
    recur_every_days: Optional[int] = Field(default=None, ge=1)
    plus_n_days: Optional[int] = Field(default=None, ge=0)
    active: Optional[bool] = None


def _vip_audit(action: str, customer_id: str, current_user: dict, detail: dict) -> None:
    """Best-effort audit row. Fail-soft -- never undoes the VIP write."""
    try:
        arepo = get_audit_repository()
        if arepo is None:
            return
        arepo.create(
            {
                "action": action,
                "entity_type": "customer",
                "entity_id": customer_id,
                "user_id": current_user.get("user_id"),
                "user_name": current_user.get("full_name")
                or current_user.get("username"),
                "severity": "INFO",
                "source": "crm",
                "before_state": {},
                "after_state": detail,
            }
        )
    except Exception:  # noqa: BLE001
        pass


@router.post("/customers/{customer_id}/vip")
async def set_vip_profile(
    customer_id: str,
    body: VipProfileBody,
    current_user: dict = Depends(require_roles(*_VIP_WRITE_ROLES)),
):
    """Set a customer's VIP profile (vip_tags / vip_override) and/or append a
    personal note. Tags are de-duped + capped; the note is appended, never
    replacing prior notes. Single-doc update + audit. 404 if no such customer."""
    repo = get_customer_repository()
    if repo is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    customer = repo.find_by_id(customer_id)
    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found")

    updates = _vtr.build_vip_update(
        customer,
        vip_tags=body.vip_tags,
        vip_override=body.vip_override,
        note_text=body.note,
        note_by=current_user.get("user_id") or current_user.get("username"),
    )
    if not updates:
        return _vtr.read_vip_profile(customer)
    try:
        repo.update(customer_id, updates)
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="Failed to persist VIP profile")

    refreshed = repo.find_by_id(customer_id) or {**customer, **updates}
    _vip_audit(
        "VIP_PROFILE_SET",
        customer_id,
        current_user,
        {k: updates[k] for k in updates if k != "personal_notes"},
    )
    return _vtr.read_vip_profile(refreshed)


@router.get("/customers/{customer_id}/vip")
async def get_vip_profile(
    customer_id: str,
    current_user: dict = Depends(require_roles(*_VIP_READ_ROLES)),
):
    """Read a customer's VIP profile (tags / override / notes). 404 if absent."""
    repo = get_customer_repository()
    if repo is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    customer = repo.find_by_id(customer_id)
    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found")
    return _vtr.read_vip_profile(customer)


@router.post("/personal-triggers")
async def create_personal_trigger(
    body: PersonalTriggerCreate,
    current_user: dict = Depends(require_roles(*_VIP_WRITE_ROLES)),
):
    """Create a personal trigger for a customer. The store is guarded: a
    non-SUPERADMIN must own the store the trigger is scoped to. 422 on a bad
    type/date combination (validation lives in the pure service)."""
    db_conn = _crm_get_db()
    if db_conn is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    repo = get_customer_repository()
    if repo is not None and not repo.find_by_id(body.customer_id):
        raise HTTPException(status_code=404, detail="Customer not found")

    store_id = _vip_store_guard(current_user, body.store_id)
    payload = body.model_dump()
    try:
        doc = _vtr.create_trigger(
            db_conn,
            customer_id=body.customer_id,
            payload=payload,
            created_by=current_user.get("user_id") or current_user.get("username"),
            store_id=store_id,
        )
    except ValueError as ve:
        raise HTTPException(status_code=422, detail=str(ve))
    except RuntimeError:
        raise HTTPException(status_code=503, detail="Database unavailable")
    _vip_audit(
        "VIP_TRIGGER_CREATE",
        body.customer_id,
        current_user,
        {"trigger_id": doc.get("trigger_id"), "type": doc.get("type")},
    )
    return doc


@router.get("/personal-triggers")
async def list_personal_triggers(
    customer_id: Optional[str] = Query(None),
    store_id: Optional[str] = Query(None),
    active_only: bool = Query(False),
    current_user: dict = Depends(require_roles(*_VIP_READ_ROLES)),
):
    """List personal triggers (optionally filtered by customer / store).
    Store-scoped for non-SUPERADMIN: an explicit store_id is guarded; with no
    store_id a non-SUPERADMIN is scoped to their own store. Fail-soft -> []."""
    db_conn = _crm_get_db()
    if db_conn is None:
        return {"triggers": [], "total": 0}
    roles = current_user.get("roles", []) or []
    if "SUPERADMIN" not in roles:
        # Non-SUPERADMIN is always store-scoped (guard raises 403 on a foreign store).
        store_id = _vip_store_guard(current_user, store_id)
    rows = _vtr.list_triggers(
        db_conn, customer_id=customer_id, store_id=store_id, active_only=active_only
    )
    return {"triggers": rows, "total": len(rows)}


@router.put("/personal-triggers/{trigger_id}")
async def update_personal_trigger(
    trigger_id: str,
    body: PersonalTriggerUpdate,
    current_user: dict = Depends(require_roles(*_VIP_WRITE_ROLES)),
):
    """Edit or deactivate a personal trigger. A non-SUPERADMIN may only touch a
    trigger scoped to a store they own. 404 if not found, 422 on bad shape."""
    db_conn = _crm_get_db()
    if db_conn is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    existing = _vtr.get_trigger(db_conn, trigger_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Trigger not found")
    roles = current_user.get("roles", []) or []
    if "SUPERADMIN" not in roles:
        # Owning-store guard: raises 403 if the caller does not own its store.
        _vip_store_guard(current_user, existing.get("store_id"))

    payload = {k: v for k, v in body.model_dump().items() if v is not None}
    try:
        doc = _vtr.update_trigger(db_conn, trigger_id, payload)
    except ValueError as ve:
        raise HTTPException(status_code=422, detail=str(ve))
    except RuntimeError:
        raise HTTPException(status_code=503, detail="Database unavailable")
    if doc is None:
        raise HTTPException(status_code=404, detail="Trigger not found")
    _vip_audit(
        "VIP_TRIGGER_UPDATE",
        existing.get("customer_id"),
        current_user,
        {"trigger_id": trigger_id, "changes": list(payload.keys())},
    )
    return doc


@router.delete("/personal-triggers/{trigger_id}")
async def delete_personal_trigger(
    trigger_id: str,
    current_user: dict = Depends(require_roles(*_VIP_WRITE_ROLES)),
):
    """Delete a personal trigger. Store-guarded for non-SUPERADMIN. 404 if absent."""
    db_conn = _crm_get_db()
    if db_conn is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    existing = _vtr.get_trigger(db_conn, trigger_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Trigger not found")
    roles = current_user.get("roles", []) or []
    if "SUPERADMIN" not in roles:
        _vip_store_guard(current_user, existing.get("store_id"))
    ok = _vtr.delete_trigger(db_conn, trigger_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Trigger not found")
    _vip_audit(
        "VIP_TRIGGER_DELETE",
        existing.get("customer_id"),
        current_user,
        {"trigger_id": trigger_id},
    )
    return {"ok": True, "trigger_id": trigger_id}
