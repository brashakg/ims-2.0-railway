"""Expense-vs-revenue, customer acquisition, brand sell-through, targets."""

from fastapi import Depends, HTTPException, Query
from typing import Optional
from datetime import date, datetime, timedelta
from api.utils.event_time import utc_now_naive
from ...utils.ist import (
    now_ist,
    ist_day_start_utc,
)
from ..auth import get_current_user, require_roles
from ...dependencies import store_in_view
from ...services import product_cost
from ...services.cost_mask import mask_cost
from ...services.margin_basis import (
    cost_by_product,
    line_unit_cost,
    order_revenue_ex_gst,
)
from ...dependencies import (
    get_order_repository,
    get_stock_repository,
    get_customer_repository,
    get_db,
    validate_store_access,
)
from ._shared import (
    _REPORT_FINANCE_ROLES,
    _item_revenue,
    _orders_in_window,
    router,
)

# ============================================================================
# FINANCE & CUSTOMER REPORTS
# ============================================================================


@router.get("/finance/expense-vs-revenue")
async def expense_vs_revenue(
    store_id: Optional[str] = Query(None),
    from_date: date = Query(...),
    to_date: date = Query(...),
    current_user: dict = Depends(require_roles(*_REPORT_FINANCE_ROLES)),
):
    """Expense vs revenue comparison"""
    active_store = store_in_view(store_id, current_user)
    order_repo = get_order_repository()

    # Cost, profit and margin are the accounts roles' only (owner ruling
    # 2026-10-12); anyone else keeps the revenue.
    def _out(body):
        return mask_cost(
            body, current_user, "product", extra=("cost", "profit", "margin_percent")
        )

    if order_repo is None:
        return _out({"revenue": 0, "cost": 0, "profit": 0, "margin_percent": 0})

    # BUG-104, BOUND rule: found in the round-3 closing sweep -- same
    # typed-IST-range defect as /sales/by-salesperson (see the comment there).
    from_dt = ist_day_start_utc(from_date)
    to_dt = ist_day_start_utc(to_date + timedelta(days=1)) - timedelta(
        microseconds=1
    )
    orders = _orders_in_window(
        order_repo,
        store_id=active_store,
        start_dt=from_dt,
        end_dt=to_dt,
    )

    # Both sides ex-GST (services/margin_basis): revenue is the bills' taxable
    # value and cost each line's unit cost -- its cost_at_sale, else the
    # product's catalogue cost, as the P&L reads it. (A line never carries
    # cost_price, so this read 0 and called the whole bill profit.)
    revenue = sum(order_revenue_ex_gst(o) for o in orders)
    cost_map = cost_by_product(get_db())
    cost = 0.0

    for order in orders:
        for item in order.get("items", []):
            try:
                qty = float(item.get("quantity") or 1)
            except (TypeError, ValueError):
                continue
            cost += (line_unit_cost(item, cost_map) or 0.0) * qty
    # Pieces sold before their supplier bill (owner 2026-11-01 (a)), and
    # written-off stock at cost on its shop and day (D162) -- as on /pnl.
    # This door does not net customer returns, so a returned piece written
    # off as damaged keeps its sale cost above: the part its loss row
    # repeats comes off (finance returned_loss_cost), one cost per piece.
    from ..finance._shared import returned_loss_cost

    scope = dict(store_ids=[active_store] if active_store else None,
                 from_day=from_date, to_day=to_date)
    for reader in (product_cost.variance_by, product_cost.stock_loss_by):
        cost += reader(get_db(), **scope).get(None, 0.0)
    cost -= sum(returned_loss_cost(get_db(), cost_map, scope["store_ids"], from_date, to_date).values())

    profit = revenue - cost
    margin_percent = (profit / revenue * 100) if revenue > 0 else 0

    return _out(
        {
            "revenue": round(revenue, 2),
            "cost": round(cost, 2),
            "profit": round(profit, 2),
            "margin_percent": round(margin_percent, 2),
        }
    )


@router.get("/customers/acquisition")
async def customer_acquisition(
    store_id: Optional[str] = Query(None),
    from_date: date = Query(...),
    to_date: date = Query(...),
    current_user: dict = Depends(get_current_user),
):
    """Customer acquisition/retention report"""
    active_store = store_in_view(store_id, current_user)
    customer_repo = get_customer_repository()
    order_repo = get_order_repository()

    if customer_repo is None or order_repo is None:
        # No database is not "0 customers": say the report could not be read.
        raise HTTPException(
            status_code=503, detail="Could not read the customer report. Please try again."
        )

    # BUG-104, BOUND rule (the bound moves BACKWARD). from_date/to_date are
    # IST calendar days the caller typed; created_at is a stored naive-UTC
    # instant. Naive-midnight bounds dropped every customer/order created
    # 00:00-05:30 IST on the first requested day (they fell before the
    # window) and mis-claimed the same IST window of the day after to_date.
    from_dt = ist_day_start_utc(from_date)
    to_dt = ist_day_start_utc(to_date + timedelta(days=1)) - timedelta(
        microseconds=1
    )

    # The shop's customers by THE customer-ownership rule (home_store_id /
    # preferred_store_id, CustomerRepository.store_scope) -- the same rule the
    # customer list uses. It used to read `store_id`, which no customer writer
    # sets, so a shop's report said 0 customers (audit PR #1427, D52). Only
    # created_at is needed; a failed read is a 503, never a report of zeros.
    from database.repositories.customer_repository import CustomerRepository

    try:
        all_customers = customer_repo.find_many(
            CustomerRepository.store_scope(active_store) if active_store else {},
            limit=0,
            strict=True,
        ) or []
        orders = _orders_in_window(
            order_repo,
            store_id=active_store,
            start_dt=from_dt,
            end_dt=to_dt,
            strict=True,
        )
    except Exception as exc:  # noqa: BLE001 -- any read fault
        raise HTTPException(
            status_code=503, detail="Could not read the customer report. Please try again."
        ) from exc

    # New customers — created_at within window. Mongo stamps `created_at`
    # as a real datetime, but legacy seeds may have it as ISO string.
    def _in_window(ca) -> bool:
        if isinstance(ca, datetime):
            return from_dt <= ca <= to_dt
        if isinstance(ca, str) and len(ca) >= 10:
            # Legacy string rows carry no reliable frame: compare their raw
            # day against the REQUESTED calendar days, exactly as before
            # (deliberately NOT the shifted bounds above).
            return from_date.isoformat() <= ca[:10] <= to_date.isoformat()
        return False

    new_customers = len([c for c in all_customers if _in_window(c.get("created_at"))])

    # Returning customers: placed >1 order in the window.
    repeat_customers: dict = {}
    for order in orders:
        cust_id = order.get("customer_id")
        if cust_id:
            repeat_customers[cust_id] = repeat_customers.get(cust_id, 0) + 1
    total_buyers = len(repeat_customers)
    returning_customers = sum(1 for n in repeat_customers.values() if n > 1)

    # Retention% = returning customers as a share of all unique buyers
    # in the window. The previous formula divided by `new_customers`,
    # which produced > 100% whenever a returning buyer wasn't also a
    # new signup.
    retention_percent = (
        round(returning_customers / total_buyers * 100, 2) if total_buyers > 0 else 0.0
    )

    return {
        "new_customers": new_customers,
        "returning_customers": returning_customers,
        "total_customers": len(all_customers),
        "retention_percent": retention_percent,
    }


@router.get("/inventory/brand-sellthrough")
async def brand_sellthrough(
    store_id: Optional[str] = Query(None),
    from_date: date = Query(...),
    to_date: date = Query(...),
    current_user: dict = Depends(get_current_user),
):
    """Brand-wise sell-through report"""
    active_store = store_in_view(store_id, current_user)
    order_repo = get_order_repository()
    stock_repo = get_stock_repository()

    if order_repo is None:
        return {"data": [], "summary": {}}

    # BUG-104, BOUND rule: found in the round-3 closing sweep -- same
    # typed-IST-range defect as /sales/by-salesperson (see the comment there).
    from_dt = ist_day_start_utc(from_date)
    to_dt = ist_day_start_utc(to_date + timedelta(days=1)) - timedelta(
        microseconds=1
    )
    orders = _orders_in_window(
        order_repo,
        store_id=active_store,
        start_dt=from_dt,
        end_dt=to_dt,
    )

    # Track brand sales (uses _item_revenue helper to handle the
    # current item_total/unit_price schema + legacy fall-throughs).
    by_brand = {}
    for order in orders:
        for item in order.get("items", []):
            brand = item.get("brand", "Unbranded")
            if brand not in by_brand:
                by_brand[brand] = {
                    "brand": brand,
                    "quantity_sold": 0,
                    "revenue": 0,
                    "avg_price": 0,
                    "sellthrough_percent": 0,
                }
            by_brand[brand]["quantity_sold"] += int(item.get("quantity") or 1)
            by_brand[brand]["revenue"] += _item_revenue(item)

    # Calculate average price
    for brand in by_brand.values():
        if brand["quantity_sold"] > 0:
            brand["avg_price"] = round(brand["revenue"] / brand["quantity_sold"], 2)

    # Get current stock by brand
    if stock_repo:
        current_stock = stock_repo.find_many(
            {"store_id": active_store} if active_store else {}, limit=0
        )
        by_brand_stock = {}
        for item in current_stock:
            brand = item.get("brand", "Unbranded")
            if brand not in by_brand_stock:
                by_brand_stock[brand] = 0
            by_brand_stock[brand] += item.get("quantity", 0)

        # Calculate sell-through percent
        for brand in by_brand.values():
            if brand["brand"] in by_brand_stock:
                total_stock = brand["quantity_sold"] + by_brand_stock[brand["brand"]]
                brand["sellthrough_percent"] = (
                    round((brand["quantity_sold"] / total_stock * 100), 2)
                    if total_stock > 0
                    else 0
                )

    return {
        "data": list(by_brand.values()),
        "summary": {
            "total_brands": len(by_brand),
            "total_quantity_sold": sum(b["quantity_sold"] for b in by_brand.values()),
            "total_revenue": round(sum(b["revenue"] for b in by_brand.values()), 2),
        },
    }


# ============================================================================
# SALES TARGETS ENDPOINT
# ============================================================================


@router.get("/targets")
async def get_targets(
    store_id: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
):
    """
    Get sales targets for a store (daily and monthly).
    Returns configurable defaults or targets from database.
    """
    active_store = store_in_view(store_id, current_user, one_shop=True) or "store-001"

    # Default targets
    targets = {
        "store_id": active_store,
        "daily_target": 50000,
        "monthly_target": 1500000,
        "currency": "INR",
        "period": now_ist().strftime("%Y-%m"),
        "created_at": utc_now_naive().isoformat(),
    }

    # Fetch from targets collection in database if available
    try:
        db = get_db()
        if db:
            targets_coll = db.get_collection("targets")
            stored = targets_coll.find_one({"store_id": active_store})
            if stored:
                stored.pop("_id", None)
                targets.update(stored)
    except Exception:
        pass  # Fall back to defaults

    return targets


