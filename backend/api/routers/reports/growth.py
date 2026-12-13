"""Sales comparison, growth, profit and discount analysis reports."""

from fastapi import Depends, Query
from ...utils.real_sale import EXCLUDED_ORDER_STATUSES
from typing import Optional
from datetime import date, timedelta
from ...utils.ist import (
    ist_day_start_utc,
    ist_month_window_utc,
)
from ..auth import get_current_user, require_roles
from ...dependencies import store_in_view
from ...services import product_cost
from ...services.cost_mask import mask_cost
from ...services.margin_basis import (
    cost_by_product,
    line_revenue_ex_gst,
    line_unit_cost,
    order_revenue_ex_gst,
)
from ...dependencies import (
    get_db,
    get_order_repository,
    validate_store_access,
)
from ._shared import (
    _REPORT_FINANCE_ROLES,
    _item_revenue,
    _order_revenue,
    _orders_in_window,
    router,
)

# Profit and margin are worked out from cost: the accounts roles' only (owner
# ruling 2026-10-12). Anyone else keeps the revenue and order counts.
_PROFIT_KEYS = ("cost", "profit", "total_profit", "margin_percent")

# ============================================================================
# SALES COMPARISON & GROWTH REPORTS
# ============================================================================


@router.get("/sales/comparison")
async def sales_comparison(
    store_id: Optional[str] = Query(None),
    from_date: date = Query(...),
    to_date: date = Query(...),
    period_type: str = Query("daily"),  # daily, monthly, yearly
    current_user: dict = Depends(get_current_user),
):
    """Daily/Monthly/Yearly sales comparison (current vs previous period)"""
    active_store = store_in_view(store_id, current_user)
    order_repo = get_order_repository()

    if order_repo is None:
        return {"current_period": {}, "previous_period": {}, "comparison": {}}

    # BUG-104, BOUND rule -- BOTH windows together. The typed range is IST
    # calendar days; created_at is a stored naive-UTC instant, so each bound
    # moves BACKWARD 5h30m. The derived previous window must move the SAME
    # way or the seam leaks: prev_to_date + 1 day == from_date, so
    # prev_to_dt == from_dt - 1 microsecond by construction -- no order can
    # fall between (or into both of) adjacent periods.
    from_dt = ist_day_start_utc(from_date)
    to_dt = ist_day_start_utc(to_date + timedelta(days=1)) - timedelta(
        microseconds=1
    )

    # Calculate period difference
    period_days = (to_date - from_date).days
    prev_from_date = from_date - timedelta(days=period_days + 1)
    prev_to_date = from_date - timedelta(days=1)

    prev_from_dt = ist_day_start_utc(prev_from_date)
    prev_to_dt = ist_day_start_utc(prev_to_date + timedelta(days=1)) - timedelta(
        microseconds=1
    )

    current_orders = _orders_in_window(
        order_repo,
        store_id=active_store,
        start_dt=from_dt,
        end_dt=to_dt,
    )
    prev_orders = _orders_in_window(
        order_repo,
        store_id=active_store,
        start_dt=prev_from_dt,
        end_dt=prev_to_dt,
    )

    current_sales = sum(_order_revenue(o) for o in current_orders)
    prev_sales = sum(_order_revenue(o) for o in prev_orders)

    change = ((current_sales - prev_sales) / prev_sales * 100) if prev_sales > 0 else 0

    return {
        "current_period": {
            "sales": round(current_sales, 2),
            "orders": len(current_orders),
            "avg_order_value": (
                round(current_sales / len(current_orders), 2) if current_orders else 0
            ),
        },
        "previous_period": {
            "sales": round(prev_sales, 2),
            "orders": len(prev_orders),
            "avg_order_value": (
                round(prev_sales / len(prev_orders), 2) if prev_orders else 0
            ),
        },
        "comparison": {
            "sales_change_percent": round(change, 2),
            "sales_change_amount": round(current_sales - prev_sales, 2),
            "order_change": len(current_orders) - len(prev_orders),
        },
    }


@router.get("/sales/growth")
async def sales_growth(
    store_id: Optional[str] = Query(None),
    year: int = Query(...),
    month: int = Query(...),
    current_user: dict = Depends(get_current_user),
):
    """MoM (Month-over-Month) and YoY (Year-over-Year) growth percentages"""
    active_store = store_in_view(store_id, current_user)
    order_repo = get_order_repository()

    if order_repo is None:
        return {"current_month": {}, "mom_growth": {}, "yoy_growth": {}}

    # Current month
    # BUG-104: IST month BOUNDS against naive-UTC `created_at` -- the same
    # window payout and budgets use, from the one shared definition, so a
    # growth figure and a payout figure for the same month cannot disagree.
    current_start, current_end = ist_month_window_utc(year, month)
    # Previous month (MoM)
    mom_start, mom_end = ist_month_window_utc(
        year - 1 if month == 1 else year, 12 if month == 1 else month - 1
    )
    # Previous year (YoY)
    yoy_start, yoy_end = ist_month_window_utc(year - 1, month)

    current_orders = _orders_in_window(
        order_repo,
        store_id=active_store,
        start_dt=current_start,
        end_dt=current_end,
        end_exclusive=True,
    )
    mom_orders = _orders_in_window(
        order_repo,
        store_id=active_store,
        start_dt=mom_start,
        end_dt=mom_end,
        end_exclusive=True,
    )
    yoy_orders = _orders_in_window(
        order_repo,
        store_id=active_store,
        start_dt=yoy_start,
        end_dt=yoy_end,
        end_exclusive=True,
    )

    current_sales = sum(_order_revenue(o) for o in current_orders)
    mom_sales = sum(_order_revenue(o) for o in mom_orders)
    yoy_sales = sum(_order_revenue(o) for o in yoy_orders)

    mom_growth = ((current_sales - mom_sales) / mom_sales * 100) if mom_sales > 0 else 0
    yoy_growth = ((current_sales - yoy_sales) / yoy_sales * 100) if yoy_sales > 0 else 0

    return {
        "current_month": {
            "sales": round(current_sales, 2),
            "orders": len(current_orders),
        },
        "mom_growth": {
            "percent": round(mom_growth, 2),
            "previous_month_sales": round(mom_sales, 2),
        },
        "yoy_growth": {
            "percent": round(yoy_growth, 2),
            "previous_year_sales": round(yoy_sales, 2),
        },
    }


# ============================================================================
# PROFIT & DISCOUNT REPORTS
# ============================================================================


@router.get("/profit/by-category")
async def profit_by_category(
    store_id: Optional[str] = Query(None),
    from_date: date = Query(...),
    to_date: date = Query(...),
    current_user: dict = Depends(require_roles(*_REPORT_FINANCE_ROLES)),
):
    """Profit by product category"""
    active_store = store_in_view(store_id, current_user)
    order_repo = get_order_repository()

    if order_repo is None:
        return mask_cost(
            {"data": [], "total_profit": 0}, current_user, "product", extra=_PROFIT_KEYS
        )

    # BUG-104, BOUND rule: found in the round-3 closing sweep -- same
    # typed-IST-range defect as /sales/by-salesperson (see the comment there).
    from_dt = ist_day_start_utc(from_date)
    to_dt = ist_day_start_utc(to_date + timedelta(days=1)) - timedelta(
        microseconds=1
    )

    # Datetime objects, NOT .isoformat() strings -- created_at is a BSON Date
    # so a string filter never matched and this report came back empty.
    orders = order_repo.find_many(
        {
            **({"store_id": active_store} if active_store else {}),
            "created_at": {"$gte": from_dt, "$lte": to_dt},
            "status": {"$nin": EXCLUDED_ORDER_STATUSES},
        },
        limit=0,
    )

    # Lines without a cost_at_sale snapshot (older / online orders) fall back
    # to the product's catalogue cost, exactly as the P&L does.
    cost_map = cost_by_product(get_db())
    profit_by_cat = {}
    for order in orders:
        for item in order.get("items", []):
            category = item.get("category", "Other")
            if category not in profit_by_cat:
                profit_by_cat[category] = {
                    "category": category,
                    "revenue": 0,
                    "cost": 0,
                    "profit": 0,
                    "margin_percent": 0,
                }
            # Both sides ex-GST (services/margin_basis): the line's taxable
            # value against its unit cost. (item_total is GST-inclusive, and
            # a line never carries cost_price -- cost read 0, margin 100%.)
            selling_price = line_revenue_ex_gst(item)
            cost_price = (line_unit_cost(item, cost_map) or 0.0) * (
                item.get("quantity") or 1
            )
            profit = selling_price - cost_price

            profit_by_cat[category]["revenue"] += selling_price
            profit_by_cat[category]["cost"] += cost_price
            profit_by_cat[category]["profit"] += profit

    # Pieces sold before their supplier bill (owner 2026-11-01 (a)), and
    # written-off stock at cost as its own row (D162) -- as /pnl/by-category.
    # This door does not net customer returns, so a returned piece written
    # off as damaged stays on its sale category: the part its loss row
    # repeats comes off the loss row (finance returned_loss_cost).
    from ..finance._shared import returned_loss_cost

    scope = dict(store_ids=[active_store] if active_store else None,
                 from_day=from_date, to_day=to_date)
    extra = product_cost.variance_by(get_db(), "category", **scope)
    loss = round(product_cost.stock_loss_by(get_db(), **scope).get(None, 0.0) - sum(
        returned_loss_cost(get_db(), cost_map, scope["store_ids"], from_date, to_date).values()), 2)
    if loss:
        extra[product_cost.STOCK_LOSS_CATEGORY] = extra.get(product_cost.STOCK_LOSS_CATEGORY, 0.0) + loss
    for category, v in extra.items():
        row = profit_by_cat.setdefault(category or "Other", {
            "category": category or "Other", "revenue": 0, "cost": 0, "profit": 0, "margin_percent": 0})
        row["cost"] += v
        row["profit"] -= v

    # Calculate margin percentages
    for cat in profit_by_cat.values():
        if cat["revenue"] > 0:
            cat["margin_percent"] = round((cat["profit"] / cat["revenue"] * 100), 2)

    total_profit = sum(c["profit"] for c in profit_by_cat.values())

    return mask_cost(
        {"data": list(profit_by_cat.values()), "total_profit": round(total_profit, 2)},
        current_user,
        "product",
        extra=_PROFIT_KEYS,
    )


@router.get("/profit/by-store")
async def profit_by_store(
    from_date: date = Query(...),
    to_date: date = Query(...),
    current_user: dict = Depends(require_roles(*_REPORT_FINANCE_ROLES)),
):
    """Profit by store (if multi-store)"""
    order_repo = get_order_repository()

    if order_repo is None:
        return mask_cost(
            {"data": [], "total_profit": 0}, current_user, "product", extra=_PROFIT_KEYS
        )

    # BUG-104, BOUND rule: found in the round-3 closing sweep -- same
    # typed-IST-range defect as /sales/by-salesperson (see the comment there).
    from_dt = ist_day_start_utc(from_date)
    to_dt = ist_day_start_utc(to_date + timedelta(days=1)) - timedelta(
        microseconds=1
    )

    # Datetime objects, NOT .isoformat() strings -- created_at is a BSON Date
    # so a string filter never matched and this report came back empty.
    orders = order_repo.find_many(
        {
            "created_at": {"$gte": from_dt, "$lte": to_dt},
            "status": {"$nin": EXCLUDED_ORDER_STATUSES},
        },
        limit=0,
    )

    # Store-scope: _REPORT_FINANCE_ROLES includes the single-store STORE_MANAGER,
    # so without this a store manager saw EVERY store's revenue/cost/profit.
    # Cross-store roles (ADMIN/AREA_MANAGER/SUPERADMIN) keep the all-store view.
    from ...dependencies import user_store_scope

    is_cross, allowed_stores = user_store_scope(current_user)

    cost_map = cost_by_product(get_db())  # P&L's no-snapshot fallback
    profit_by_st = {}
    for order in orders:
        store = order.get("store_id", "Unknown")
        if not is_cross and store not in allowed_stores:
            continue
        if store not in profit_by_st:
            profit_by_st[store] = {
                "store_id": store,
                "revenue": 0,
                "cost": 0,
                "profit": 0,
                "orders": 0,
            }
        profit_by_st[store]["orders"] += 1
        # Both sides ex-GST (services/margin_basis): the bill's taxable value
        # against its lines' unit cost.
        order_amount = order_revenue_ex_gst(order)
        profit_by_st[store]["revenue"] += order_amount

        cost = sum(
            (line_unit_cost(item, cost_map) or 0.0) * (item.get("quantity") or 1)
            for item in order.get("items", [])
        )
        profit_by_st[store]["cost"] += cost
        profit_by_st[store]["profit"] += order_amount - cost

    # Pieces sold before their supplier bill (owner 2026-11-01 (a)), and
    # written-off stock at cost on its shop and day (D162) -- as on /pnl.
    # This door does not net customer returns, so a returned piece written
    # off as damaged keeps its sale cost above: the part its loss row
    # repeats comes off its shop (finance returned_loss_cost).
    from ..finance._shared import returned_loss_cost

    scope = dict(store_ids=None if is_cross else list(allowed_stores),
                 from_day=from_date, to_day=to_date)
    twice = returned_loss_cost(get_db(), cost_map, scope["store_ids"], from_date, to_date)
    for by_store in (product_cost.variance_by(get_db(), "store_id", **scope),
                     product_cost.stock_loss_by(get_db(), "store_id", **scope),
                     {store: -v for store, v in twice.items()}):
        for store, v in by_store.items():
            row = profit_by_st.setdefault(store, {"store_id": store, "revenue": 0, "cost": 0, "profit": 0, "orders": 0})
            row["cost"] += v
            row["profit"] -= v

    total_profit = sum(s["profit"] for s in profit_by_st.values())

    return mask_cost(
        {"data": list(profit_by_st.values()), "total_profit": round(total_profit, 2)},
        current_user,
        "product",
        extra=_PROFIT_KEYS,
    )


@router.get("/discount/analysis")
async def discount_analysis(
    store_id: Optional[str] = Query(None),
    from_date: date = Query(...),
    to_date: date = Query(...),
    current_user: dict = Depends(require_roles(*_REPORT_FINANCE_ROLES)),
):
    """Discount average by category and store"""
    active_store = store_in_view(store_id, current_user)
    order_repo = get_order_repository()

    if order_repo is None:
        return {"by_category": [], "by_store": [], "summary": {}}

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

    # Aggregate per-category: sum item-level discount_amount + line
    # revenue. The avg_discount_percent is per-category (line-discount
    # / pre-discount line revenue), not the previous tortured formula
    # which divided by (total_discount + per-category-share-of-revenue).
    by_category: dict = {}
    total_discount = 0.0
    total_revenue = 0.0

    for order in orders:
        # Cart-level discount is split proportionally across items by
        # taxable value when the order was created. Reading per-item
        # `discount_amount` already reflects the item-level discount
        # only; the order's `total_discount` includes cart-level too.
        for item in order.get("items", []):
            category = item.get("category") or item.get("item_type") or "Other"
            if category not in by_category:
                by_category[category] = {
                    "category": category,
                    "total_discount": 0.0,
                    "total_revenue": 0.0,
                    "total_items": 0,
                    "avg_discount_percent": 0.0,
                }
            item_discount = float(
                item.get("discount_amount") or item.get("discount") or 0
            )
            line_revenue = _item_revenue(item)
            by_category[category]["total_discount"] += item_discount
            by_category[category]["total_revenue"] += line_revenue
            by_category[category]["total_items"] += int(item.get("quantity") or 1)
            total_discount += item_discount
            total_revenue += line_revenue

    for cat in by_category.values():
        # Pre-discount line revenue = post-discount + discount itself
        gross = cat["total_revenue"] + cat["total_discount"]
        cat["avg_discount_percent"] = (
            round(cat["total_discount"] / gross * 100, 2) if gross > 0 else 0.0
        )
        cat["total_discount"] = round(cat["total_discount"], 2)
        cat["total_revenue"] = round(cat["total_revenue"], 2)

    gross_total = total_revenue + total_discount
    return {
        "by_category": sorted(by_category.values(), key=lambda c: -c["total_discount"]),
        "summary": {
            "total_discount": round(total_discount, 2),
            "total_revenue": round(total_revenue, 2),
            "discount_percent": (
                round(total_discount / gross_total * 100, 2) if gross_total > 0 else 0.0
            ),
        },
    }


