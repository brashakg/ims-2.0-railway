"""Order list, pending-delivery, unpaid, overdue, search, sales summary and
status counts.

Moved verbatim out of the 6,649-line api/routers/orders.py (Wave 5 package
split): no path, method, dependency, status code, response_model, default,
rounding or validation was changed.
"""

from datetime import date
from fastapi import Depends, HTTPException, Query
from typing import Optional
from ..auth import get_current_user
from ...dependencies import (
    get_customer_repository,
    get_order_repository,
    no_shop_scope_for,
    validate_store_access,
)
from ._shared import (
    VALID_TRANSITIONS,
    OrderStatus,
    _stamp_status_actor_names,
    order_to_frontend,
    router,
)

# ONE definition of "awaiting the counter's handover": every status the
# transition table lets the counter deliver -- READY, and SHIPPED (a
# click-and-collect order Shopify marked fulfilled; owner 2026-10-08: the
# counter may Mark Delivered a SHIPPED order). The queue and its search
# both filter on it, so they never drift from each other or the deliver door.
DELIVERABLE_STATUSES = sorted(s for s, to in VALID_TRANSITIONS.items() if "DELIVERED" in to)

ORDERS_UNAVAILABLE = "Orders could not be loaded right now. Try again."


def _order_shop(store_id: Optional[str], current_user: dict) -> Optional[str]:
    """The shop an order list reads: the one named (403 outside the caller's
    shops), else the active shop. A non-admin login with NO shop reads no
    shop (owner-approved 2026-10-18, R4): the reserved no-shop id, which no
    order carries -- it used to fall through to every shop's orders."""
    return validate_store_access(store_id, current_user) or no_shop_scope_for(
        store_id, current_user
    )


# ============================================================================
# ENDPOINTS
# ============================================================================


@router.get("")
async def list_orders(
    store_id: Optional[str] = Query(None),
    status: Optional[OrderStatus] = Query(None),
    customer_id: Optional[str] = Query(None),
    from_date: Optional[date] = Query(None),
    to_date: Optional[date] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    current_user: dict = Depends(get_current_user),
):
    """List orders with filters"""
    repo = get_order_repository()
    active_store = _order_shop(store_id, current_user)

    # 30-DAY BROWSE HORIZON (owner ruling 2026-09-01). Everyone except ADMIN /
    # SUPERADMIN sees only the last 30 days when BROWSING. Asking for ONE
    # customer is a named lookup, not browsing, so `?customer_id=` lifts the
    # window entirely - staff need the whole history of the person they are
    # serving, and none of the business's.
    #
    # The clamp raises `from_date`; it never lowers it. Without that,
    # `?from_date=2020-01-01` walks straight past the window and the rule is
    # decorative.
    from ...services.data_horizon import horizon_start

    _horizon = horizon_start(current_user, customer_scoped=bool(customer_id))
    if _horizon is not None:
        _floor = _horizon.date()
        from_date = max(from_date, _floor) if from_date else _floor

    if repo is not None:
        # ONE query for every branch (audit R30): scope, filters, sort, count
        # and skip/limit all run on the same filter, so the total is the true
        # eligible count and page N is rows N*limit.. -- not the same capped
        # 500 every time.
        filt = repo.list_filter(
            None if customer_id else active_store,
            from_date=from_date,
            to_date=to_date,
            status=status.value if status else None,
        )
        clauses = [filt]
        if customer_id:
            clauses.append({"customer_id": customer_id})
            # Store-scope: a store-level role must not enumerate a customer's
            # orders from OTHER stores via ?customer_id (cross-store IDOR).
            # Cross-store roles (ADMIN/AREA_MANAGER/SUPERADMIN) are unaffected.
            from ...dependencies import user_store_scope

            is_cross, stores = user_store_scope(current_user)
            if not is_cross:
                clauses.append({"store_id": {"$in": sorted(stores or [])}})
        if _horizon is not None:
            # The exact instant, on both field shapes (the from_date clamp
            # above is whole IST days; this keeps the window to the second).
            clauses.append(
                {"$or": [{"created_at": {"$gte": _horizon}}, {"createdAt": {"$gte": _horizon}}]}
            )
        query = {"$and": clauses}
        # strict reads: a failed read is a 503, never an empty list / total 0.
        try:
            total = repo.count(query, strict=True)
            orders = repo.find_many(
                query, sort=repo.LIST_SORT, skip=skip, limit=limit, strict=True
            )
        except Exception as exc:  # noqa: BLE001 -- any read fault
            raise HTTPException(status_code=503, detail=ORDERS_UNAVAILABLE) from exc

        # Convert to frontend format (camelCase)
        from ...utils.pagination import paginate

        _stamp_status_actor_names(orders)
        orders_formatted = [order_to_frontend(o, current_user) for o in orders]
        page = (skip // limit) + 1 if limit > 0 else 1
        result = paginate(orders_formatted, page=page, page_size=limit, total=total)
        result["orders"] = result["data"]  # backward compat
        return result

    # R16: no database connection is a failed read (503), never "no orders".
    raise HTTPException(status_code=503, detail=ORDERS_UNAVAILABLE)


# NOTE: Specific routes MUST come before /{order_id} to avoid being matched as order_id
@router.get("/pending/delivery")
async def get_pending_deliveries(
    store_id: Optional[str] = Query(None),
    q: Optional[str] = Query(None, description="Order number, customer name, phone, or an exact workshop job number"),
    current_user: dict = Depends(get_current_user),
):
    """The delivery counter's queue: orders waiting to be collected.

    SEARCH (owner 2026-09-02: "let users search through customer name and phone
    number too"). The counter could previously only find a job by its number.
    ``?q=`` searches the SAME queue through ``_search_orders_in_horizon`` --
    the one search GET /orders/search also uses: ``repo.search_orders`` over
    order_number / customer_name / customer_phone, plus an EXACT workshop job
    number resolved to its order (``_order_of_job_number``) -- and keeps only
    the rows still awaiting collection. No second matcher, and the "awaiting
    collection" predicate is DELIVERABLE_STATUSES rather than a re-typed
    "READY".

    30-DAY BROWSE HORIZON (owner ruling 2026-09-01; owner 2026-09-02: "let
    users search through 30 days pending delivery data, except admin and
    superadmin"). Clamped on ``created_at``, which is a real BSON date -- it is
    written by BaseRepository._add_timestamps (datetime.now()), reached from
    this door's own writer OrderRepository.create_unique. That matters: the
    sibling field ``expected_delivery`` is stored as an ISO *string*
    (orders.py, order create: ``expected_delivery.isoformat()``), so a datetime
    bound against it would match nothing -- which is exactly why the clamp is
    NOT on the promised date.

    Why clamping the queue does not strand work in hand: a pair uncollected for
    40 days is the row staff most need, and both ways of reaching it stay open.
    Scanning the job card (its barcode is the WS- job number) misses the
    counter's direct GET /orders/{order_id} read and lands HERE: an exact job
    number is resolved to its one order by ``_order_of_job_number`` with NO
    browse window (a single-record lookup, same store rule and same
    awaiting-collection statuses). For a non-admin, that and the one-customer
    lift are the only searches that reach past the window: typing the
    customer's name or number here resolves to ONE customer and lifts the
    window for THAT customer's own orders (D152), in the same
    ``_search_orders_in_horizon``. (A direct order-id read, GET
    /orders/{order_id}, is a single-record lookup with no window.) What the
    horizon removes is the unbounded BROWSE -- scrolling the whole shelf's
    history -- which is the exfiltration surface the rule exists for. ADMIN and
    SUPERADMIN keep the full queue (is_unrestricted).
    """
    repo = get_order_repository()
    active_store = _order_shop(store_id, current_user)

    if repo is not None:
        from ...services.data_horizon import drop_rows_before_horizon

        needle = (q or "").strip()
        try:  # every read is strict: an unreadable queue is never an empty one
            if needle:
                # The same search, horizon and named-customer exemption as
                # GET /orders/search (_search_orders_in_horizon), on the queue.
                orders = _search_orders_in_horizon(
                    repo, needle, active_store, current_user, statuses=DELIVERABLE_STATUSES
                )
            else:
                orders = drop_rows_before_horizon(
                    repo.find_ready_for_delivery(DELIVERABLE_STATUSES, active_store),
                    current_user,
                )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=503, detail="Could not read the delivery queue - try again.") from exc

        _stamp_status_actor_names(orders)
        orders_formatted = [order_to_frontend(o, current_user) for o in orders]
        return {"orders": orders_formatted}

    return {"orders": []}


@router.get("/unpaid/list")
async def get_unpaid_orders(
    store_id: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
):
    """Get unpaid/partially paid orders"""
    repo = get_order_repository()
    active_store = _order_shop(store_id, current_user)

    if repo is not None:
        orders = repo.find_unpaid(active_store)
        _stamp_status_actor_names(orders)
        orders_formatted = [order_to_frontend(o, current_user) for o in orders]
        return {"orders": orders_formatted}

    return {"orders": []}


@router.get("/overdue/list")
async def get_overdue_orders(
    store_id: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
):
    """Get overdue orders (past expected delivery)"""
    repo = get_order_repository()
    active_store = _order_shop(store_id, current_user)

    if repo is not None:
        orders = repo.find_overdue(active_store)
        _stamp_status_actor_names(orders)
        orders_formatted = [order_to_frontend(o, current_user) for o in orders]
        return {"orders": orders_formatted}

    return {"orders": []}


def _named_customer_id(q: str, store_id: Optional[str]) -> Optional[str]:
    """The customer_id of the ONE customer this search string names, else
    None -- the owner's named-lookup exemption to the 30-day browse horizon.

    Two conditions, both required:
      1. the customer search resolves to exactly ONE record, and
      2. the query really is that customer's name or number.

    (2) is not redundant. "Resolved to one" is also true of a store with one
    customer in it, or a matcher looser than we assume -- and then ANY string,
    "ORD" included, is a named lookup and the window is gone. Verifying the
    match against the returned record makes the exemption depend on the query
    naming a person rather than on the size of the customer book.

    The customer read is STRICT and a missing repository raises too (PR #1448
    review X1): a read that FAILED is not "this names nobody", which would
    quietly clamp the person at the counter to 30 days and answer 200 [].
    The caller turns the raise into the same 503 its order read gives. No
    match, an ambiguous match, or a record without a customer_id is None
    (fail-CLOSED: no exemption).
    """
    needle = (q or "").strip().lower()
    if len(needle) < 2:
        return None
    repo = get_customer_repository()
    if repo is None:
        raise RuntimeError("customer repository unavailable")
    # Two rows are enough to tell "exactly one" from "more than one".
    hits = repo.search_customers(q, store_id, limit=2, strict=True)
    if len(hits) != 1:
        return None
    c = hits[0]
    cid = c.get("customer_id")
    if not cid:
        return None
    digits = "".join(ch for ch in needle if ch.isdigit())
    for key in ("name", "mobile", "phone", "email"):
        v = str(c.get(key) or "").lower()
        if not v:
            continue
        if needle in v:
            return cid
        if (
            digits
            and len(digits) >= 6
            and digits in "".join(ch for ch in v if ch.isdigit())
        ):
            return cid
    # A family member (patients[].name / .mobile) names the account too.
    for p in c.get("patients") or []:
        if not isinstance(p, dict):
            continue
        for key in ("name", "mobile"):
            v = str(p.get(key) or "").lower()
            if v and needle in v:
                return cid
    return None


def _search_orders_in_horizon(repo, q, store_id, current_user, statuses=None):
    """THE order search under the 30-day browse horizon (owner ruling
    2026-09-01), for GET /orders/search and the delivery counter's ?q=.

    Searching "ORD" or a two-letter fragment is BROWSING and is clamped. A
    query that resolves to exactly ONE customer (_named_customer_id) lifts the
    window for THAT customer's own orders only (lead decision D152): the word
    matcher also finds other people's orders ("kumar" -> "Ravi Kumar" when it
    names "Kumar Opticals"), and those stay inside the window. ADMIN and
    SUPERADMIN have no window, so their search never reads the customer book.
    The horizon is IN the query (newest first, before the 100-row page); the
    row filter after it is the same rule again, kept as the guard. Every read
    raises on failure; the caller answers 503.
    """
    from ...services.data_horizon import drop_rows_before_horizon, horizon_start

    since = horizon_start(current_user)
    own = _named_customer_id(q, store_id) if since is not None else None
    rows = repo.search_orders(
        q, store_id, since=since, statuses=statuses, own_customer_id=own
    ) or []
    rows = [
        r for r in rows
        if (own and r.get("customer_id") == own) or drop_rows_before_horizon([r], current_user)
    ]
    by_job = _order_of_job_number(repo, q, store_id, statuses)
    if by_job is not None and not any(r.get("order_id") == by_job.get("order_id") for r in rows):
        rows.insert(0, by_job)
    return rows


def _order_of_job_number(repo, q, store_id, statuses):
    """The order whose workshop JOB NUMBER is exactly ``q``, else None
    (DEC05-WORKSHOP-02). The printed job card's barcode is the job number, and
    the counter is told to scan it, but an order stores no searchable job
    number of every job it owns -- so the job names its order. Same store rule
    and same ``statuses`` as the search it joins; no browse window, because an
    exact job number is a single-record lookup (as GET /orders/{id} is).
    Every read raises on failure."""
    from ..workshop.gates import order_id_of_job_number

    order_id = order_id_of_job_number(q)
    order = repo.read_or_raise(order_id) if order_id else None
    if (
        order is None
        or (store_id and order.get("store_id") != store_id)
        or (statuses is not None and order.get("status") not in statuses)
    ):
        return None
    return order


@router.get("/search")
async def search_orders(
    q: str = Query(..., min_length=2),
    store_id: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
):
    """Search orders by number, customer name, phone, or an exact workshop job
    number. Shares ``_search_orders_in_horizon`` with the counter queue: the
    30-day browse window applies, except an exact job number (no window, any
    status here) and a query naming one customer (D152)."""
    repo = get_order_repository()
    active_store = _order_shop(store_id, current_user)

    if repo is not None:
        try:
            orders = _search_orders_in_horizon(repo, q, active_store, current_user)
        except Exception as exc:  # noqa: BLE001 -- a failed read is not "no match"
            raise HTTPException(status_code=503, detail="Could not search orders - try again.") from exc
        _stamp_status_actor_names(orders)
        orders_formatted = [order_to_frontend(o, current_user) for o in orders]
        return {"orders": orders_formatted}

    raise HTTPException(status_code=503, detail=ORDERS_UNAVAILABLE)


@router.get("/sales/summary")
async def get_sales_summary(
    store_id: Optional[str] = Query(None),
    from_date: date = Query(...),
    to_date: date = Query(...),
    current_user: dict = Depends(get_current_user),
):
    """Get sales summary for a date range"""
    repo = get_order_repository()
    active_store = validate_store_access(store_id, current_user)

    if repo and active_store:
        summary = repo.get_sales_summary(active_store, from_date, to_date)
        return summary

    return {
        "totalOrders": 0,
        "totalRevenue": 0,
        "totalPaid": 0,
        "avgOrderValue": 0,
        "totalItems": 0,
    }


@router.get("/status/counts")
async def get_status_counts(
    store_id: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
):
    """Get order counts by status"""
    repo = get_order_repository()
    active_store = _order_shop(store_id, current_user)

    if repo is not None:
        counts = repo.get_status_counts(active_store)
        return {"statusCounts": counts}

    return {"statusCounts": {}}
