"""P&L by store / by category and the period status read.

Moved verbatim out of the 6,604-line api/routers/finance.py (Wave 5
package split): no path, method, dependency, status code, response_model
or default was changed.
"""

from typing import Optional
from fastapi import Depends, HTTPException
from ..auth import get_current_user
from ...dependencies import resolve_store_scope
from ...services import product_cost
from ...utils.expense_status import COMMITTED_EXPENSE_STATUS_MATCH
from ...services.cost_mask import mask_cost
from ...services.salary_visibility import SALARY_RESTRICTED_MESSAGE, is_salary_admin
from ._shared import (
    real_sale_match,
    _ORDER_REVENUE_PROJECTION,
    _apply_created_at_range,
    _cost_by_product,
    _get_db,
    _payroll_by_store,
    _report_db,
    _company_shop_ids,
    _store_maps,
    _store_name_map,
    compute_cogs_with_flag,
    customer_return_adjustments,
    is_period_locked,
    pnl_by_category,
    router,
    services_bill_costs,
)
from .pnl import COST_ONLY_PNL_FIELDS
from ...services.margin_basis import order_revenue_ex_gst

# === P&L breakdowns + period status ===


@router.get("/pnl/by-store")
async def get_pnl_by_store(
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    entity_id: Optional[str] = None,
    current_user: dict = Depends(get_current_user),
):
    """P&L (revenue - COGS - approved expenses - payroll) per store.

    ADMIN / SUPERADMIN only (OWNER DECISION 2026-08-13). Every row carries that
    store's monthly wage bill in `payroll`, and the business runs 4 stores of
    1-5 people: a per-store payroll total IS an individual's pay packet at that
    size, and a two-person store gives up the second person to one subtraction
    against the reader's own payslip. `net_profit` re-exposes the same figure
    (revenue - cogs - expenses - payroll) even if `payroll` were dropped, so
    there is no version of this table that is safe to widen -- the owner was
    offered a payroll-free variant and chose to close the whole screen instead.

    THE COST, STATED PLAINLY: store managers and area managers lose sight of
    their own store's performance ON THIS SCREEN. Their store-level trading
    figures (revenue, cost, profit -- no payroll term anywhere) remain open, and
    keep a working UI, on GET /api/v1/reports/finance/expense-vs-revenue, which
    is store-scoped via validate_store_access and is what ReportsPage's Forecast
    tab renders. GET /api/v1/reports/profit/by-store is likewise clean and
    likewise left open (verified: store-scoped via user_store_scope, and
    profit == revenue - cost exactly), but no frontend screen calls it.
    """
    if not is_salary_admin(current_user):
        raise HTTPException(status_code=403, detail=SALARY_RESTRICTED_MESSAGE)
    db = _report_db(_get_db())  # no handle: 503, as on GET /pnl
    # The company filter is THE strict reader's (_company_shop_ids: a shop
    # list that cannot be read answers 503, never "this company has no shop").
    # Without the filter the shop list only labels the rows.
    store_ids = _company_shop_ids(db, entity_id) if entity_id else None
    s2e, _ = _store_maps(db)

    # Exclude DRAFT/CANCELLED and compare the date range as datetimes
    # (created_at is a BSON datetime). THE real-sale rule (api/utils/real_sale)
    # -- the GST returns' too, so the P&L and GSTR-1 count the same orders.
    match: dict = {**real_sale_match(db)}
    if store_ids is not None:
        match["store_id"] = {"$in": store_ids}
    _apply_created_at_range(match, from_date, to_date)

    # Revenue is each bill's taxable value (GST is owed to the government, and
    # COGS is ex-GST), read off the same order fetch as COGS.
    cost_map = _cost_by_product(db)
    rev_by_store: dict = {}
    cogs_by_store: dict = {}
    cogs_estimated_by_store: dict = {}  # store_id -> bool (any line estimated)
    for o in db.get_collection("orders").find(match, _ORDER_REVENUE_PROJECTION):
        sid = o.get("store_id")
        rev_by_store[sid] = rev_by_store.get(sid, 0) + order_revenue_ex_gst(o)
        _c, _est, _tot = compute_cogs_with_flag([o], cost_map, fallback_rate=0.6)
        cogs_by_store[sid] = cogs_by_store.get(sid, 0) + _c
        if _est > 0:
            cogs_estimated_by_store[sid] = True
    # Pieces sold before their supplier bill (owner 2026-11-01 (a)).
    for sid, v in product_cost.variance_by(
        db, "store_id", store_ids=store_ids, from_day=from_date, to_day=to_date
    ).items():
        cogs_by_store[sid] = cogs_by_store.get(sid, 0) + v
    # Written-off stock at cost, on its shop and approval day (D162): the
    # same reader /pnl uses.
    for sid, v in product_cost.stock_loss_by(
        db, "store_id", store_ids=store_ids, from_day=from_date, to_day=to_date
    ).items():
        cogs_by_store[sid] = cogs_by_store.get(sid, 0) + v
    # Completed customer returns, dated by the return (RUN-04): the same
    # reader /pnl uses, so the store rows add up to the statement.
    for sid, r in customer_return_adjustments(db, cost_map, store_ids, from_date, to_date).items():
        rev_by_store[sid] = rev_by_store.get(sid, 0) - r["taxable"]
        cogs_by_store[sid] = cogs_by_store.get(sid, 0) - r["cogs_reversal"]

    # Expenses are dated on `expense_date` (ISO 'YYYY-MM-DD' string), not
    # `date`; the old field name silently dropped every expense for any
    # date-ranged P&L. from_date / to_date are 'YYYY-MM-DD' strings -> the
    # string comparison is consistent.
    exp_match: dict = {"status": {"$in": COMMITTED_EXPENSE_STATUS_MATCH}}
    if store_ids is not None:
        exp_match["store_id"] = {"$in": store_ids}
    if from_date:
        exp_match.setdefault("expense_date", {})["$gte"] = from_date
    if to_date:
        exp_match.setdefault("expense_date", {})["$lte"] = to_date
    exp = list(
        db.get_collection("expenses").aggregate(
            [
                {"$match": exp_match},
                {"$group": {"_id": "$store_id", "amt": {"$sum": "$amount"}}},
            ]
        )
    )
    exp_by_store = {e["_id"]: e["amt"] for e in exp}
    # Supplier SERVICES bills (L3-04), the reader /pnl uses.
    for row in services_bill_costs(db, store_ids, from_date, to_date):
        exp_by_store[row["store_id"]] = exp_by_store.get(row["store_id"], 0) + row["amount"]

    # The company filter applies to payroll as to every other column; an
    # unreadable payroll answers 503 (never a table without it).
    pay_by_store = _payroll_by_store(db, from_date, to_date, store_ids)

    # backlog #4: show the store NAME, not the raw store id, on the P&L table.
    store_names = _store_name_map(db)

    rows = []
    for sid in (
        set(rev_by_store) | set(cogs_by_store) | set(exp_by_store) | set(pay_by_store)
    ):
        r = round(rev_by_store.get(sid, 0), 2)
        c = round(cogs_by_store.get(sid, 0), 2)
        e = round(exp_by_store.get(sid, 0), 2)
        p = round(pay_by_store.get(sid, 0), 2)
        net = round(r - c - e - p, 2)
        rows.append(
            {
                "store_id": sid,
                "store_name": store_names.get(sid, sid),
                "entity_id": s2e.get(sid),
                "revenue": r,
                "cogs": c,
                # True when any order line used the 60%-fallback (no cost_price).
                # Gross margin for this store should be treated as approximate.
                "cogs_is_estimated": bool(cogs_estimated_by_store.get(sid)),
                "expenses": e,
                "payroll": p,
                "net_profit": net,
                "net_margin": round(net / r * 100, 1) if r > 0 else 0,
            }
        )
    return {
        "stores": sorted(rows, key=lambda x: -x["revenue"]),
        "total_net": round(sum(x["net_profit"] for x in rows), 2),
    }


# The by-category row that carries written-off stock (D162).
STOCK_LOSS_CATEGORY = product_cost.STOCK_LOSS_CATEGORY


@router.get("/pnl/by-category")
async def get_pnl_by_category(
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    store_id: Optional[str] = None,
    entity_id: Optional[str] = None,
    current_user: dict = Depends(get_current_user),
):
    """Revenue + COGS + gross profit per product category.

    Shop scope as on GET /pnl (audit FU-16): a login reads its own shops only
    and a login with no shop reads none (resolve_store_scope); only an admin,
    who reads every shop, can narrow by entity_id."""
    store_id = resolve_store_scope(store_id, current_user)
    db = _report_db(_get_db())
    # Exclude DRAFT/CANCELLED; compare the date range as datetimes
    # (created_at is a BSON datetime, so a string bound matched nothing).
    match: dict = {**real_sale_match(db)}
    store_ids = None
    if store_id:
        store_ids = [store_id]
    elif entity_id:
        store_ids = _company_shop_ids(db, entity_id)
    if store_ids is not None:
        match["store_id"] = {"$in": store_ids}
    _apply_created_at_range(match, from_date, to_date)

    orders = list(db.get_collection("orders").find(match, {"_id": 0, "items": 1}))
    cost_map = _cost_by_product(db)
    # Completed customer returns (RUN-04): the reader GET /pnl uses, keyed by
    # the sale line's category, so the categories add up to the statement.
    # Written-off stock at cost (D162) is its own 'Stock loss / shrinkage'
    # row, from the reader /pnl uses.
    cogs_extra = product_cost.variance_by(
        db, "item_type", store_ids=store_ids, from_day=from_date, to_day=to_date)
    loss = product_cost.stock_loss_by(
        db, store_ids=store_ids, from_day=from_date, to_day=to_date).get(None, 0.0)
    if loss:
        cogs_extra[STOCK_LOSS_CATEGORY] = cogs_extra.get(STOCK_LOSS_CATEGORY, 0.0) + loss
    cats = pnl_by_category(orders, cost_map, cogs_extra,
        customer_return_adjustments(db, cost_map, store_ids, from_date, to_date, by="category"))
    # COGS and gross profit are worked out from product cost: the accounts
    # roles' only, as on GET /pnl and /reports/profit/by-category (owner ruling
    # 2026-10-12). The managers keep the revenue.
    return mask_cost(
        {
            "categories": cats,
            "total_revenue": round(sum(c["revenue"] for c in cats), 2),
            "total_gross_profit": round(sum(c["gross_profit"] for c in cats), 2),
        },
        current_user,
        "product",
        extra=(*COST_ONLY_PNL_FIELDS, "total_gross_profit"),
    )


@router.get("/period-status")
async def get_period_status(
    month: int,
    year: int,
    current_user: dict = Depends(get_current_user),
):
    """Whether an accounting period is locked (for the UI to disable edits)."""
    db = _get_db()
    return {"month": month, "year": year, "locked": is_period_locked(db, month, year)}
