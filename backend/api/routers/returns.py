"""
IMS 2.0 - Customer Returns / Exchange / Credit-Note Router
==========================================================
Records customer-side returns, exchanges and store-credit notes against an
original sale. This is REVENUE-ADJACENT but it only RECORDS money movement -
no payment gateway is ever called. Refunds and collections are recorded as
amounts + a method; the actual settlement happens out-of-band at the till.

What each return_type does:
  - RETURN      -> record refund_amount = returned_value (to source / chosen method).
  - CREDIT_NOTE -> issue store credit for returned_value to the customer (ledger).
  - EXCHANGE    -> settle returned_value against replacement_items; record the
                   COLLECT / REFUND difference (REFUND may be issued as credit).

For every type, returned units in GOOD condition are put BACK into sellable
serialized stock (the `stock_units` collection - re-activate the original unit
or mint a fresh AVAILABLE one), idempotently + fail-soft. See restock_engine
for the resellable-vs-hold decision logic.

Conventions mirrored from the rest of the codebase:
  - get_current_user / require_roles for auth + RBAC.
  - Repository accessors from ..dependencies; fail-soft when DB is absent.
  - Store-credit reuses services.store_credit_ledger.make_entry + the same
    `credit_note_ledger` collection the customers router writes.
"""

from __future__ import annotations

from api.utils.event_time import utc_now_iso

import contextvars
import logging
import re
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from api.utils.event_time import utc_now_naive
from typing import Any, Dict, List, Literal, Optional, Tuple

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Path, Query
from pydantic import BaseModel, Field

try:
    from pymongo import ReturnDocument
except ImportError:  # pragma: no cover - test stubs may not have pymongo

    class ReturnDocument:  # type: ignore[no-redef]
        AFTER = "after"
        BEFORE = "before"


from .auth import get_current_user, require_roles
from ..dependencies import (
    can_access_store_scoped,
    get_customer_repository,
    get_order_repository,
    get_product_repository,
    get_stock_repository,
    in_reach_or_404,
    resolve_store_scope,
    user_store_scope,
    validate_store_access,
)
from ..services import barcode as barcode_svc
from ..services import cash_denominations as cash_denom
from ..services import restock_engine
from ..services import returns_engine as engine
from ..services import store_credit_ledger as scl
from ..services.tender_routing import canonicalize_tender

# F9 (returns half): the ONE backend detector for "is this store ONLINE?"
# (store_type == ONLINE, e.g. BV-ONLINE-01 / WO-ONLINE-01). Same detector the
# POS / PO / GRN / till / add-stock guards use -- do NOT add a second one here.
from ..services.stores_util import is_online_store
from database.repositories.order_repository import (
    InvoiceNumberError,
    next_document_number,
)

logger = logging.getLogger(__name__)
router = APIRouter()

# Roles allowed to CREATE a return - mirrors the Returns nav item guard in
# frontend/src/components/shell/Rail.tsx. SUPERADMIN auto-passes.
# SALES_CASHIER was merged into SALES_STAFF (backlog #12); this list previously
# granted SALES_CASHIER but NOT SALES_STAFF, so the access moves to the survivor
# SALES_STAFF to preserve it under the merged role.
_RETURN_ROLES = (
    "ADMIN",
    "STORE_MANAGER",
    "CASHIER",
    "SALES_STAFF",
)

ReturnType = Literal["RETURN", "EXCHANGE", "CREDIT_NOTE"]
ItemCondition = Literal["GOOD", "OPENED", "DAMAGED"]


# ============================================================================
# SCHEMAS
# ============================================================================


class ReturnLine(BaseModel):
    order_item_id: Optional[str] = None
    product_id: Optional[str] = None
    product_name: str = ""
    sku: str = ""
    return_qty: float = Field(..., ge=0)
    # NET (pre-GST) unit price as billed on the original order line. The refund
    # is the GST-INCLUSIVE gross, so this is grossed up by `gst_rate` (resolved
    # authoritatively from the original order when available - see
    # _priced_return_lines). Do NOT pass an already-gross price here.
    unit_price: float = Field(..., ge=0)
    # GST rate (%) the line was billed at. Optional hint from the till; the
    # server prefers the rate stamped on the original order line. 0 / None ->
    # treat unit_price as already gross (no gross-up).
    gst_rate: Optional[float] = Field(default=None, ge=0)
    reason: Optional[str] = None
    condition: ItemCondition = "GOOD"
    # Whether this returned unit should go back into sellable stock. Defaults
    # True; only GOOD-condition units are ever restocked (see restock_engine).
    # The till can set this False to hold a GOOD-looking unit off the shelf.
    restock: bool = True
    notes: Optional[str] = None
    # E3w (E3 acceptance #8, return half): the physical serial scanned at the
    # till for THIS returned unit. When BOTH this and the matched stock unit's
    # `stock_units.serial` are present and they DIFFER, the return is hard-
    # blocked (409 SERIAL_MISMATCH) unless a manager override is consumed.
    # Permissive: if EITHER serial is absent (legacy / dirty data) the check is
    # skipped -- never block a legitimate return on missing serial data.
    serial: Optional[str] = None


class ReplacementLine(BaseModel):
    product_id: Optional[str] = None
    name: str = ""
    sku: str = ""
    quantity: float = Field(..., ge=0)
    unit_price: float = Field(..., ge=0)
    # GST rate (%) for the replacement line so its gross matches what the
    # customer will be billed. 0 / None -> unit_price treated as already gross.
    gst_rate: Optional[float] = Field(default=None, ge=0)


class RefundTenderLine(BaseModel):
    """One leg of HOW a money refund is physically handed back (drawer-truth).

    The money panel proved that GUESSING the refund tender from the original
    sale regresses split-tender days (a UPI+CASH sale whose cash-back keeps a
    false shortage; a CASH+CARD sale whose whole refund is cut from CASH ->
    negative drawer). So the Returns screen now CAPTURES the actual refund
    tender(s), and the Day-End readers net off THIS breakdown only -- never off
    the inferred ``refund_method``. Codes: CASH / UPI / CARD / BANK."""

    method: str = Field(..., description="CASH / UPI / CARD / BANK")
    amount: float = Field(..., ge=0)
    # Which notes and coins physically left the drawer on THIS leg. Optional,
    # CASH-only, and purely an attached record: the 400 gate below compares
    # `amount` against the net refund and a denomination sum never enters that
    # comparison. A leg with no breakdown is stored NOT_CAPTURED, never zero.
    cash_count: Optional[cash_denom.CashCountInput] = None


class ReturnCreate(BaseModel):
    order_id: Optional[str] = None
    order_number: Optional[str] = None
    customer_id: Optional[str] = None
    store_id: Optional[str] = None
    return_type: ReturnType = "RETURN"
    items: List[ReturnLine] = Field(default_factory=list)
    replacement_items: List[ReplacementLine] = Field(default_factory=list)
    approval_note: Optional[str] = None
    # Legacy metadata / Tally hint (the ORIGINAL sale's tender). NOT used by the
    # Day-End drawer readers anymore -- they consume refund_tenders (RETURN) /
    # collect_method (EXCHANGE COLLECT). Kept for display + backward-compat.
    refund_method: Optional[str] = None
    # RETURN only: the explicit per-tender breakdown of the cash actually
    # returned. Sum MUST equal the net refund. When present + valid the return
    # is stamped drawer_auto_netted=True and the CASH legs feed the drawer;
    # ABSENT -> the refund is UNKNOWN to the drawer and netted NOWHERE (staff
    # keep the manual "cash paid out" workaround -- never fabricated).
    refund_tenders: Optional[List[RefundTenderLine]] = None
    # EXCHANGE COLLECT only: the tender the price DIFFERENCE was collected in at
    # the till (a NEW cash-in, not a reversal of the original sale). ABSENT ->
    # the collect is UNKNOWN and added to no drawer/gateway figure.
    collect_method: Optional[str] = None
    # Optional absolute Rs deduction for damaged / opened goods. 0 = full
    # refund. Must be >= 0 and <= the GST-inclusive gross refund (enforced in
    # the handler -> 422). Net refund = gross - restocking_fee.
    restocking_fee: float = Field(default=0.0, ge=0)
    # E3w (E3 acceptance #8): a manager-approved override token for a
    # SERIAL_MISMATCH hard-block. When a return line's scanned serial differs
    # from the matched stock unit's serial, the return is 409'd UNLESS this
    # token resolves to a valid, single-use, not-expired E4 approval of
    # action_type RETURN_SERIAL_OVERRIDE (atomically consumed by create_return).
    # If the E4 approval engine is unreachable, the override is DENIED (safe
    # default = block) -- the till must clear the mismatch the normal way.
    serial_mismatch_override_token: Optional[str] = None
    serial_mismatch_override_request_id: Optional[str] = None
    # F27 refund approval matrix. When the matrix is ENABLED for this scope and
    # the resolved tier for this refund is > 0, the return is blocked UNLESS one
    # of these resolves to a valid, single-use, not-expired E4 approval of
    # action_type REFUND_APPROVAL_MATRIX bound to THIS order + store (the maker
    # mints it via POST /approvals/requests + a manager PIN-approves it; the
    # requester cannot approve their own -- it is a maker-checker action). ON by
    # default (owner 2026-10-23: above Rs 2,000 needs a manager); only when the
    # matrix is switched off are these ignored. The token is consumed atomically
    # by create_return; a missing / mismatched / expired token -> 403.
    refund_approval_token: Optional[str] = None
    refund_approval_request_id: Optional[str] = None
    # Overall refund reason driving the matrix (DEFECTIVE / CHANGE_OF_MIND /
    # PRICE_MATCH / GOODWILL / ...). Optional; falls back to the first per-line
    # reason. Only consulted when the matrix is enabled.
    refund_reason: Optional[str] = None


# ============================================================================
# DB HELPERS (fail-soft - no DB must never 500)
# ============================================================================


def _get_db():
    """Raw MongoDB handle, or None when unavailable (mock / no-DB mode)."""
    try:
        from ..dependencies import get_db

        conn = get_db()
        if conn is not None and getattr(conn, "is_connected", False):
            return conn.db
    except Exception:  # noqa: BLE001
        pass
    return None


def _returns_coll():
    db = _get_db()
    if db is None:
        return None
    try:
        return db.get_collection("returns")
    except Exception:  # noqa: BLE001
        return None


def _ledger_coll():
    """Same collection the customers router uses for the credit-note ledger."""
    db = _get_db()
    if db is None:
        return None
    try:
        return db.get_collection("credit_note_ledger")
    except Exception:  # noqa: BLE001
        return None


def generate_return_id() -> str:
    """Short, human-friendly return id, e.g. RET-250523-AB12CD."""
    stamp = datetime.now().strftime("%y%m%d")
    return f"RET-{stamp}-{uuid.uuid4().hex[:6].upper()}"


def _resolve_user_name(user_id: Optional[str]) -> Optional[str]:
    """Best-effort display name (full_name -> username -> id) for a user id, so
    the return doc records the approver in NAMES not UUIDs. Fail-soft -> the id
    itself (or None when no id)."""
    if not user_id:
        return None
    db = _get_db()
    if db is None:
        return user_id
    try:
        u = db.get_collection("users").find_one(
            {"user_id": user_id}, {"_id": 0, "full_name": 1, "username": 1}
        )
    except Exception:  # noqa: BLE001
        return user_id
    if not u:
        return user_id
    return u.get("full_name") or u.get("username") or user_id


def _resolve_order(create: ReturnCreate) -> Optional[Dict[str, Any]]:
    """Look up the original order by id or number. Fail-soft -> None."""
    repo = get_order_repository()
    if repo is None:
        return None
    try:
        if create.order_id:
            found = repo.find_by_id(create.order_id)
            if found:
                return found
        if create.order_number:
            return repo.find_by_order_number(create.order_number)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[RETURNS] order lookup failed: %s", exc)
    return None


def _order_line_index(
    order: Optional[Dict[str, Any]], with_removed: bool = False
) -> Dict[str, Dict[str, Any]]:
    """Index the original order's items by item_id and by product_id.

    Returns {"by_item": {item_id: line}, "by_product": {product_id: line}} so a
    return line can recover the rate it was billed at. by_product keeps the
    FIRST line per product (good enough to recover a GST rate, which is the
    same for every unit of a product). Fail-soft -> empty maps.

    `with_removed` (the counter return door): goods an edit took off a bill that
    had already left the shop (`removed_lines`) are found too, after every billed
    line, so a piece of the same product still billed always resolves to its
    line. Nothing else prices them: they are no longer billed.
    """
    by_item: Dict[str, Dict[str, Any]] = {}
    by_product: Dict[str, Dict[str, Any]] = {}
    if not order:
        return {"by_item": by_item, "by_product": by_product}
    lines = [*(order.get("items") or []), *((order.get("removed_lines") or []) if with_removed else [])]
    for line in lines:
        if not isinstance(line, dict):
            continue
        iid = line.get("item_id") or line.get("id")
        if iid and iid not in by_item:
            by_item[str(iid)] = line
        pid = line.get("product_id")
        if pid and pid not in by_product:
            by_product[str(pid)] = line
    return {"by_item": by_item, "by_product": by_product}


def _line_purchased_qty(line: Dict[str, Any]) -> float:
    """Purchased quantity on an original order line. Defensive -> 0 on bad input."""
    try:
        return float(line.get("quantity") or line.get("qty") or 0)
    except (TypeError, ValueError):
        return 0.0


def _resolve_original_line(
    ret_line: ReturnLine, idx: Dict[str, Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """Resolve the ORIGINAL order line a return line refers to.

    Match order (most-specific first): by `order_item_id` against the order
    line's `item_id`, else by `product_id`. Returns the matched original line
    dict, or None when it cannot be resolved -- the caller rejects with 400 so
    we never refund against a line that wasn't actually sold.
    """
    by_item = idx["by_item"]
    by_product = idx["by_product"]
    if ret_line.order_item_id and str(ret_line.order_item_id) in by_item:
        return by_item[str(ret_line.order_item_id)]
    if ret_line.product_id and str(ret_line.product_id) in by_product:
        return by_product[str(ret_line.product_id)]
    return None


def _counts_as_refunded(doc: Dict[str, Any], own_refund: Optional[str] = None) -> bool:
    """THE test every refund reader of a bill uses: a COMPLETED return, or an
    online refund that is unfinished (shopify_refund.is_unfinished) -- counted
    exactly as if it were finished (D38: its credit may be booked, its points
    given back). ``own_refund``: a retry of that online refund pricing itself."""
    from ..services.shopify_refund import is_unfinished

    if own_refund and doc.get("shopify_refund_id") == own_refund:
        return False
    return doc.get("status") == "COMPLETED" or is_unfinished(doc)


def _doc_amount(doc: Dict[str, Any], field: str = "net_refund") -> float:
    """What one counted returns doc adds to a bill's ``field`` total. An online
    refund's doc counts at least the money that left on it -- what Shopify
    sent back plus its store credit and points share, the online door's rule
    (shopify_refund._given_back_elsewhere): its note may file fewer lines than
    Shopify paid for (D62(2), a line the counter already took back), but every
    rupee Shopify sent back stays counted by the counter's cap (D62(1))."""
    try:
        val = float(doc.get(field) or 0)
    except (TypeError, ValueError):
        val = 0.0
    if field == "net_refund" and doc.get("shopify_refund_id") and doc.get("money_back") is not None:
        try:
            out = (float(doc.get("money_back") or 0) + float((doc.get("credit_entry") or {}).get("delta") or 0)
                   + float(doc.get("points_paid_share") or 0))
        except (TypeError, ValueError):
            out = 0.0
        val = max(val, out)
    return val


def _sum_prior_refunds(
    order_id: Optional[str], field: str = "net_refund", *, strict: bool = False
) -> float:
    """Total ``field`` (net_refund by default) already issued for an order across
    COMPLETED returns and unfinished online refunds (_counts_as_refunded;
    BUG-096 cumulative monetary cap). Fail-soft -> 0.0 when unavailable.

    ``strict`` (the refund door: the Rs 2,000 approval rule and the over-refund
    cap, owner ruling 2026-10-23 -- FAIL CLOSED): a READ ERROR raises 503
    instead of reading as "nothing refunded yet", which would let a split
    refund skip the manager and the cap. No returns collection at all (DB-less
    mode, where no earlier return can exist) still reads 0."""
    if not order_id:
        return 0.0
    coll = _returns_coll()
    if coll is None:
        return 0.0
    total = 0.0
    try:
        for doc in coll.find({"order_id": order_id}, {"_id": 0}):
            if not _counts_as_refunded(doc):
                continue
            total += _doc_amount(doc, field)
    except Exception as exc:  # noqa: BLE001
        if strict:
            logger.error("[RETURNS] earlier refunds unreadable for %s: %s", order_id, exc)
            raise HTTPException(
                status_code=503,
                detail="Could not check earlier refunds on this bill - try again. Nothing was recorded.",
            )
        logger.debug("[RETURNS] _sum_prior_refunds lookup failed: %s", exc)
    if field == "net_refund":
        total += _shopify_money_off_returns(order_id, strict=strict)
    return round(total, 2)


def _shopify_money_off_returns(order_id: Optional[str], *, strict: bool = False) -> float:
    """Money Shopify already sent back on this bill for an online refund IMS
    booked no return for: its review row is its only record (queued, rejected,
    money-only, or one whose items another door already took back -- D62).
    Counted at what the row says Shopify sent back (the online door's rule,
    shopify_refund._given_back_elsewhere); a refund whose returns doc counts
    (_counts_as_refunded) is counted by that doc, never twice. Unreadable:
    503 when ``strict`` (fail CLOSED), else 0."""
    db = _get_db()
    if db is None or not order_id:
        return 0.0
    total = 0.0
    try:
        booked = {d.get("shopify_refund_id") for d in db.get_collection("returns").find(
            {"order_id": order_id, "shopify_refund_id": {"$nin": [None, ""]}}, {"_id": 0})
            if _counts_as_refunded(d)}
        for row in db.get_collection("shopify_refund_review").find({"order_id": order_id}, {"_id": 0}):
            if not row.get("shopify_refund_id") or row.get("shopify_refund_id") in booked:
                continue
            cn = row.get("credit_note") or {}
            back = cn.get("shopify_refunded_amount") if cn.get("money_back") is None else cn.get("money_back")
            total += float(back or 0)
    except Exception as exc:  # noqa: BLE001
        if strict:
            logger.error("[RETURNS] online refunds unreadable for %s: %s", order_id, exc)
            raise HTTPException(
                status_code=503,
                detail="Could not check earlier refunds on this bill - try again. Nothing was recorded.",
            )
        return 0.0
    return round(total, 2)


def _order_billed_total(order: Optional[Dict[str, Any]]) -> float:
    """Best-effort billed value of an order -- the refund ceiling FALLBACK for a
    legacy order that predates amount_paid tracking (a current order always carries
    amount_paid, set at create and incremented on payment). Prefers grand_total /
    total, else sums the line totals (item_total, or unit_price*quantity)."""
    if not order:
        return 0.0
    for k in ("grand_total", "total", "total_amount", "grandTotal"):
        v = order.get(k)
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                pass
    total = 0.0
    for li in order.get("items") or []:
        line = None
        for k in ("item_total", "item_subtotal", "subtotal", "line_total"):
            if li.get(k) is not None:
                line = li.get(k)
                break
        if line is None:
            up = li.get("unit_price")
            qty = li.get("quantity", 1)
            if up is not None:
                try:
                    line = float(up) * float(qty or 1)
                except (TypeError, ValueError):
                    line = None
        if line is not None:
            try:
                total += float(line)
            except (TypeError, ValueError):
                pass
    return round(total, 2)


def _already_returned_qty(
    order_id: Optional[str],
    item_id: Optional[str],
    product_id: Optional[str],
    own_shopify_refund_id: Optional[str] = None,
) -> Optional[Tuple[float, Dict[str, float]]]:
    """The quantities the `returns` docs say were ALREADY returned for one
    (order, line): (the counter's, {Shopify refund id: that refund's}).
    `own_shopify_refund_id`: that Shopify refund's own doc (the refund handler
    asks while it holds its claim doc) counts only the units its restock put
    back on THIS line before the order-line marks existed
    (_own_restock_share), never the lines it claims -- such a row has nothing
    else to say it restocked.

    A line is identified by its original order `item_id` when known, otherwise
    by `product_id`. We scan the return docs for the same order and add up
    the `return_qty` of every prior return line that targets the same line.
    Nothing when no returns collection is configured (the atomic order-line
    claim is the second guard). None when the docs cannot be read: an
    unreadable answer is NO answer, never nothing back -- a refund confirmed
    before the marks has only its doc to say it restocked, and reading it as
    nothing restocks its unit a second time.
    """
    counter: float = 0.0
    refunds: Dict[str, float] = {}
    if not order_id:
        return counter, refunds
    coll = _returns_coll()
    if coll is None:
        return counter, refunds
    try:
        for doc in coll.find({"order_id": order_id}, {"_id": 0}):
            rid = str(doc.get("shopify_refund_id") or "")
            if own_shopify_refund_id and rid == own_shopify_refund_id:
                refunds[rid] = refunds.get(rid, 0.0) + _own_restock_share(doc, item_id, product_id)
                continue
            # An imported note (RET-HIST) has no items: its goods_lines are
            # the goods it gave back, the cost the P&L gives back (D45 b).
            for prior in doc.get("items") or doc.get("goods_lines") or []:
                if not isinstance(prior, dict) or not _same_line(prior, item_id, product_id):
                    continue
                try:
                    qty = float(prior.get("return_qty") or 0)
                except (TypeError, ValueError):
                    continue
                if rid:
                    refunds[rid] = refunds.get(rid, 0.0) + qty
                else:
                    counter += qty
    except Exception as exc:  # noqa: BLE001
        logger.warning("[RETURNS] already-returned scan failed: %s", exc)
        return None
    return counter, refunds


def _same_line(prior: Dict[str, Any], item_id: Optional[str], product_id: Optional[str]) -> bool:
    """Does a return doc's row target this order line? Item-level identity
    first; product identity so a legacy return recorded without
    order_item_id still counts."""
    p_item = prior.get("order_item_id")
    p_prod = prior.get("product_id")
    if item_id and p_item:
        return str(p_item) == str(item_id)
    if product_id and p_prod:
        return str(p_prod) == str(product_id)
    return False


def _own_restock_share(
    doc: Dict[str, Any], item_id: Optional[str], product_id: Optional[str]
) -> float:
    """The units a Shopify refund's own doc says its restock put back on ONE
    order line WITHOUT booking them on it: its `restocked` rows written before
    the line marks. A row a booked restock wrote (shopify_refund._restock_booked
    tags it `booked`) is already in the refund's mark on the line, so it is
    never counted twice. The rows count landed units per PRODUCT; they are
    shared out over the doc's own restock lines of that product, in order, so
    a second line of the same product (a no_restock one, or one whose unit
    did not land) is never counted for a unit another line took."""
    pool = _landed_units([row for row in doc.get("restocked") or []
                          if isinstance(row, dict) and not row.get("booked")])
    share = 0.0
    for prior in doc.get("items") or []:
        if not isinstance(prior, dict) or not prior.get("restock"):
            continue
        pid = str(prior.get("product_id"))
        got = min(float(prior.get("return_qty") or 0), pool.get(pid, 0.0))
        pool[pid] = pool.get(pid, 0.0) - got
        if _same_line(prior, item_id, product_id):
            share += got
    return share


def _landed_units(rows: Any) -> Dict[str, float]:
    """The units a return doc's `restocked` rows say landed (reactivated or
    minted), per product."""
    pool: Dict[str, float] = {}
    for row in rows or []:
        if isinstance(row, dict):
            pid = str(row.get("product_id"))
            pool[pid] = pool.get(pid, 0.0) + float(row.get("reactivated") or 0) + float(
                row.get("minted") or 0)
    return pool


def _units_already_back(
    order_id: Optional[str],
    orig_line: Dict[str, Any],
    own_shopify_refund_id: Optional[str] = None,
) -> Optional[Tuple[float, float]]:
    """ONE count of an order line's units no longer out with the buyer, read
    from its two books, each unit once. The return docs
    (_already_returned_qty): the counter's, and each Shopify refund's. The
    line itself: returned_qty, the atomic claim's count, of which
    restocked_refunds {refund id: units} is what each Shopify refund's restock
    booked -- Goods back books it before the refund has any doc. The counter's
    units are the larger of its docs and its share of returned_qty (a counter
    return books both, a legacy one only the doc); each other refund's the
    larger of its doc and its booking (a money-only one has only the doc);
    `own_shopify_refund_id`'s its booking PLUS what its doc put back before
    the marks (_own_restock_share): those units were never booked, so the
    larger of the two counted one door's units for both. The counter return
    door and every Shopify restock cap read it. A line is matched to the docs' rows by its IMS
    product id: an online order line keeps Shopify's product_id beside its
    ims_product_id, and every return row carries the IMS one. Returns (every
    unit back, the part of it that is `own_shopify_refund_id`'s restock); None
    when the docs cannot be read (_already_returned_qty)."""
    docs = _already_returned_qty(
        order_id,
        orig_line.get("item_id") or orig_line.get("id"),
        restock_engine.line_product_id(orig_line),
        own_shopify_refund_id=own_shopify_refund_id,
    )
    if docs is None:
        return None
    counter, refunds = docs
    booked = {str(r): float(q or 0) for r, q in (orig_line.get("restocked_refunds") or {}).items()}
    counter = max(counter, float(orig_line.get("returned_qty") or 0) - sum(booked.values()))
    own = str(own_shopify_refund_id or "")
    each = {r: (refunds.get(r, 0.0) + booked.get(r, 0.0)) if r == own
            else max(refunds.get(r, 0.0), booked.get(r, 0.0)) for r in {*refunds, *booked}}
    return (round(counter + sum(each.values()), 4), round(each.get(own, 0.0), 4))


def _refuse_over_return(order_id: Optional[str], ret_line: Any, orig_line: Dict[str, Any]) -> None:
    """400 when this return line asks back more units than the order line
    still has out with the buyer (_units_already_back); 503 when the earlier
    returns cannot be read."""
    purchased = _line_purchased_qty(orig_line)
    back = _units_already_back(order_id, orig_line)
    if back is None:
        raise HTTPException(
            status_code=503,
            detail=("Could not read this order's earlier returns just now - "
                    "nothing was recorded. Try again."),
        )
    already = back[0]
    remaining = round(purchased - already, 4)
    if ret_line.return_qty > remaining + 1e-9:
        name = ret_line.product_name or orig_line.get("product_name") or orig_line.get("product_id")
        raise HTTPException(
            status_code=400,
            detail=(
                f"Return quantity {ret_line.return_qty:g} exceeds the "
                f"returnable quantity {remaining:g} for '{name}' "
                f"(purchased {purchased:g}, already returned {already:g})."
            ),
        )


def _orders_coll():
    """Raw `orders` collection for the atomic per-line returnable-qty claim.

    Prefers the order repository's bound collection (so tests that patch the
    repo share the same fake), falling back to the DB handle. None when neither
    is available -> the caller relies on the pre-validation scan only.
    """
    repo = get_order_repository()
    coll = getattr(repo, "collection", None) if repo is not None else None
    if coll is not None:
        return coll
    db = _get_db()
    if db is None:
        return None
    try:
        return db.get_collection("orders")
    except Exception:  # noqa: BLE001
        return None


def _is_mongo_collection(coll: Any) -> bool:
    from pymongo.collection import Collection

    return isinstance(coll, Collection)


def _line_array(orig_line: Dict[str, Any]) -> str:
    """Which array of the order holds this line."""
    return "removed_lines" if orig_line.get("removed_from_bill") else "items"


def _claim_returnable_qty(
    order_id: Optional[str],
    orig_line: Dict[str, Any],
    return_qty: float,
    refund_id: Optional[str] = None,
    refund_qty: Optional[float] = None,
    token: Optional[str] = None,
    hold_key: Optional[str] = None,
    free_slots: Optional[List[str]] = None,
) -> bool:
    """Atomically reserve `return_qty` units against an order line's remaining
    returnable quantity -- the same guard-in-the-filter pattern as the voucher
    redeem.

    The filter matches the order doc only when the targeted array element still
    has enough un-returned units left: returned_qty(default 0) <= purchased -
    return_qty. The SAME write increments that element's `returned_qty` by
    `return_qty` via the positional `$`. Two concurrent returns of the same last
    unit cannot both match the filter, so neither can drive returned_qty past
    purchased -> no repeatable / double refund.

    Identity uses the line's `item_id` when present (exact element), else
    `product_id` (first line for that product). `$elemMatch` keeps the filter
    predicate and the positional `$inc` on the SAME element.

    `refund_id`: a Shopify refund's restock (shopify_refund._restock_booked)
    also counts the units it books on the element's mark for that refund
    (restocked_refunds {refund id: units}), in the SAME write, and matches
    only while the mark leaves room for them within `refund_qty` (the
    refund's units on this line) -- so a refund restocks each of its units
    on a line once, whichever door (Goods back, the confirm, the retry) runs
    first, and the rest later (a held unit that comes back, one that did not
    land).

    `hold_key`: the counter press's own refund hold (its return id). The
    claim then lands only while that hold is on the bill and not taken by
    "Nothing was paid" (NOTHING_PAID_MARK) -- in the SAME write, since the
    hold and the line are one bill document (D85). A takeover marks the hold
    before it releases the press's lines by token, so a claim either lands
    first (and is released by the takeover) or never lands at all: none is
    left on the line that no door owns.

    `free_slots` (a Shopify refund's booking, D129): the return slots its
    pieces were given. The claim lands only while NO booking on any line of
    the bill names one of them, in the SAME write -- two runs of a refund's
    stock step never book two different pieces on one slot (one of them
    credited on the other's unit and left SOLD).

    Returns True when the claim succeeded, False on no-match (already returned /
    over-cap / concurrent loser / this refund already restocked these units)
    or on a write that errored and did not land. Fail-soft: returns True when
    no orders collection is available, or the driver lacks
    find_one_and_update, so the pre-validation scan stays the guard rather
    than blocking a valid return. Never for a refund's restock: its mark is
    all that stops another door restocking the line again (a phantom unit),
    so a claim it cannot write raises and nothing is restocked. A write that
    errored is decided by the line read again: it landed when this attempt's
    own token is on it (a lost reply), else it did not; with no answer to the
    read either, it is taken back by its token.
    """
    if return_qty <= 0:
        return True
    coll = _orders_coll() if order_id else None
    if coll is None or not hasattr(coll, "find_one_and_update"):
        if refund_id:
            raise RuntimeError("the order line cannot be booked for this refund's restock")
        return True

    item_id = orig_line.get("item_id") or orig_line.get("id")
    product_id = orig_line.get("product_id")
    purchased = _line_purchased_qty(orig_line)
    # Remaining-returnable cap: an element is claimable only if the units already
    # returned leave room for this return_qty.
    cap = round(purchased - return_qty, 4)

    ident: Dict[str, Any] = {"item_id": item_id} if item_id else {"product_id": product_id}
    elem: Dict[str, Any] = dict(ident)
    lines = _line_array(orig_line)
    # returned_qty may be absent on legacy lines; treat missing as 0 by matching
    # either "<= cap" or "field absent" (only valid when cap >= 0).
    if cap >= 0:
        elem["$or"] = [
            {"returned_qty": {"$lte": cap}},
            {"returned_qty": {"$exists": False}},
            {"returned_qty": None},
        ]
    else:
        # cap < 0 means even a single unit over-returns -> never claimable.
        elem["returned_qty"] = {"$lt": -1}  # impossible: forces no-match

    # This attempt's own token, written in the SAME write as its units: the
    # one proof, read back after an ambiguous error, that THIS write landed
    # (a count cannot tell it from another door's booking in the meantime).
    # ponytail: tokens are never pulled but by a take-back or a release by
    # token; a line gets one per claim. `token`: the caller's, to release by.
    # A caller's token makes the claim IDEMPOTENT (money review 18): it never
    # matches a line already carrying that token, and a token already there
    # means these units are already held -- never counted twice.
    explicit = token is not None
    token = token or uuid.uuid4().hex
    if explicit:
        elem["claim_tokens"] = {"$ne": token}
    update: Dict[str, Any] = {"$inc": {f"{lines}.$.returned_qty": return_qty},
                              "$addToSet": {f"{lines}.$.claim_tokens": token}}
    if refund_id:
        mark = f"restocked_refunds.{refund_id}"
        room = round((return_qty if refund_qty is None else refund_qty) - return_qty, 4)
        elem[mark] = {"$not": {"$gt": room}}
        update["$inc"][f"items.$.{mark}"] = return_qty
    match = {"order_id": order_id, lines: {"$elemMatch": elem}}
    if free_slots and _is_mongo_collection(coll):
        # ponytail: a real pymongo collection only -- an in-memory double
        # (mongomock) resolves the positional `$` from this array clause and
        # matches nothing; it runs in one process, as _return_slot_index_ok.
        match["$nor"] = [{"items.claim_tokens": {"$regex": f"(^|[|,]){re.escape(slot)}(,|$)"}}
                         for slot in free_slots]
    if hold_key:
        match[f"refund_holds.{hold_key}"] = {"$exists": True}
        match[f"refund_holds.{hold_key}.{NOTHING_PAID_MARK}"] = {"$ne": True}
    try:
        updated = coll.find_one_and_update(
            match, update, return_document=ReturnDocument.AFTER
        )
    except Exception as exc:  # noqa: BLE001
        # An error does not say whether the write landed (a socket timeout
        # after the commit; a standalone mongod retries no write): its token
        # on the line, read again, does. Landed: booked. No answer to that
        # read either: the write is taken back by its token (it matches only
        # if the write landed; the $pull makes it once) -- a booking no door
        # owns strands the unit SOLD behind a line that reads returned. Not
        # landed, or taken back: a counter return is refused for a retry (it
        # would go ahead unreserved, and its release would take back another
        # door's units); a refund's restock raises (its mark is all that stops
        # another door restocking the line again).
        logger.warning("[RETURNS] returnable-qty claim errored: %s", exc)
        mine = {"order_id": order_id, lines: {"$elemMatch": {"claim_tokens": token}}}
        try:
            if coll.find_one(mine) is not None:
                return True
        except Exception:  # noqa: BLE001
            try:
                coll.find_one_and_update(mine, {
                    "$inc": {k: -v for k, v in update["$inc"].items()},
                    "$pull": {f"{lines}.$.claim_tokens": token},
                })
            except Exception:  # noqa: BLE001
                # ponytail: three misses in a row stay unknown (this ERROR); a
                # durable pending-claim record if one ever shows in the logs.
                logger.error("[RETURNS] claim %s on order %s: landed or not is unknown; "
                             "a line carrying it holds %s units no door owns",
                             token, order_id, return_qty)
        if refund_id:
            raise
        return False
    if updated is None and explicit:
        # No match: over the cap -- or this token's units are already on the
        # line (a re-assert after a release that never landed): held, once.
        try:
            return coll.find_one({"order_id": order_id, lines: {"$elemMatch": {"claim_tokens": token}}}) is not None
        except Exception:  # noqa: BLE001 -- unknown: not claimed by this call
            return False
    return updated is not None


def _release_returnable_qty(
    order_id: Optional[str],
    orig_line: Dict[str, Any],
    return_qty: float,
    refund_id: Optional[str] = None,
    token: Optional[str] = None,
) -> bool:
    """_release_qty, answered as it always was: False only when the write
    errored (the caller tells a person)."""
    return _release_qty(order_id, orig_line, return_qty, refund_id, token) is not None


def _release_qty(
    order_id: Optional[str],
    orig_line: Dict[str, Any],
    return_qty: float,
    refund_id: Optional[str] = None,
    token: Optional[str] = None,
) -> Optional[bool]:
    """Undo a successful _claim_returnable_qty (decrement the element's
    returned_qty, and `refund_id`'s restock mark when given, by the same
    units: an earlier restock of that refund keeps its booking) when a later
    step of the SAME request fails and we must not leave a phantom
    reservation. Never raises. FLOORED (money review 15): it matches only
    while the line still holds that many units, so returned_qty never goes
    below 0 -- a second release of the same units does nothing. Returns True
    when these units were taken off the line, False when there was nothing to
    take (already released: its token is gone, or the floor), None when the
    write errored and what it did is unknown.

    `token`: the claim's own (a refund's booking). The release then matches
    only while that token is on the line and pulls it in the same write, so
    it lands once; an error is decided as the claim's is -- the token read
    back gone means it landed, else (still there, or no answer) it is taken
    back by its token once more. A booking left on the line reads to every
    later door as this refund's units restocked: the unit stranded SOLD (a
    historical frame with no stock-in task) behind their success."""
    if not order_id or return_qty <= 0:
        return False
    coll = _orders_coll()
    if coll is None or not hasattr(coll, "find_one_and_update"):
        return False
    item_id = orig_line.get("item_id") or orig_line.get("id")
    product_id = orig_line.get("product_id")
    elem: Dict[str, Any] = (
        {"item_id": item_id} if item_id else {"product_id": product_id}
    )
    elem["returned_qty"] = {"$gte": return_qty}  # the floor: never below 0
    lines = _line_array(orig_line)
    update: Dict[str, Any] = {"$inc": {f"{lines}.$.returned_qty": -return_qty}}
    if refund_id:
        update["$inc"][f"items.$.restocked_refunds.{refund_id}"] = -return_qty
    if token:
        elem = {"claim_tokens": token}
        update["$pull"] = {f"{lines}.$.claim_tokens": token}
    match = {"order_id": order_id, lines: {"$elemMatch": elem}}
    try:
        return coll.find_one_and_update(match, update, return_document=ReturnDocument.AFTER) is not None
    except Exception as exc:  # noqa: BLE001
        logger.warning("[RETURNS] returnable-qty release failed: %s", exc)
    if not token:
        return None
    try:
        if coll.find_one(match) is None:
            return True  # its token is gone: the write landed, its reply lost
    except Exception:  # noqa: BLE001
        pass
    try:
        return coll.find_one_and_update(match, update) is not None
    except Exception:  # noqa: BLE001
        # ponytail: three misses in a row stay unknown (this ERROR), as the
        # claim's do; a durable pending-release record if one ever shows.
        logger.error("[RETURNS] release of claim %s on order %s: landed or not is unknown; "
                     "a line carrying it holds %s units no door owns", token, order_id, return_qty)
        return None


def _billed_unit_gross(line: Dict[str, Any]) -> Optional[float]:
    """Per-unit GST-INCLUSIVE gross a customer was actually billed for a line.

    Uses the stored (taxable_value + tax_amount) / quantity -- the real billed
    gross. This is correct for BOTH inclusive orders (taxable = gross/(1+rate),
    tax = gross - taxable -> sum = gross) AND legacy exclusive orders (taxable =
    net, tax = net*rate -> sum = grossed-up amount the customer paid). Returns
    None when those fields / a positive qty are absent so the caller can fall
    back. Defensive: never raises.
    """
    tv = line.get("taxable_value")
    tx = line.get("tax_amount")
    if tv is None or tx is None:
        return None
    try:
        qty = float(line.get("quantity") or 0)
        gross_line = float(tv) + float(tx)
    except (TypeError, ValueError):
        return None
    if qty <= 0:
        return None
    return round(gross_line / qty, 2)


def _refuse_shipping_line(orig_line: Optional[Dict[str, Any]]) -> None:
    """THE counter rule for a shipping line, for the quote and the create
    alike (owner default, pending his ruling): shipping is refunded only
    through the Shopify refund, which IMS mirrors -- never at the counter
    (that also keeps its tax from being reversed twice)."""
    o = orig_line or {}
    if "SHIPPING" in (str(o.get("item_type") or "").upper(), str(o.get("category") or "").upper()):
        raise HTTPException(
            status_code=400,
            detail=("Shipping charges are not returned at the counter. A shipping refund is "
                    "made on Shopify, and IMS records it from there. Nothing was recorded."),
        )


def _returnable_lines(
    lines: List[ReturnLine], order: Optional[Dict[str, Any]], order_id: Optional[str],
    with_removed: bool = False,
) -> List[Dict[str, Any]]:
    """THE counter's eligibility rule for a return's lines, for the quote and
    the create alike, so the quote never prices what the create refuses: every
    line must be a line of the original sale (400), never a shipping line
    (400), and its quantity never more than is still returnable -- purchased
    less every unit already back (400, naming what is left; 503 when the
    earlier returns cannot be read). Reads only: the create's atomic claim on
    the order line still caps two presses racing each other.

    Each line then takes its IDENTITY from the sale, never from the client:
    the bill line's own id and STOCK product (the Returns screen sends no
    product, so a GOOD piece was credited and left SOLD; a client-sent one
    could put another product back in stock), and a blank sku / name is
    filled from the line. A line whose sale took no stock unit (a lens, a
    service, a virtual till item: restock_engine.line_stock_product_id) names
    no product, so nothing is put back, set aside or minted for it. Every
    later step -- pricing, the saved record, restock, quarantine, the restock
    retry -- reads these lines, and matches them by the line id.

    `with_removed` (the create only, never the quote): a piece an edit took off
    the bill resolves to its removed line (_order_line_index).

    Returns ``[{"ret_line", "orig_line"}]`` in the lines' order."""
    idx = _order_line_index(order, with_removed=with_removed)
    resolved: List[Dict[str, Any]] = []
    for ret_line in lines:
        orig_line = _resolve_original_line(ret_line, idx)
        if orig_line is None:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Return line does not match any line on the original order "
                    f"(order_item_id={ret_line.order_item_id!r}, "
                    f"product_id={ret_line.product_id!r}). Cannot refund an "
                    "item that was not on this sale."
                ),
            )
        _refuse_shipping_line(orig_line)
        _refuse_over_return(order_id, ret_line, orig_line)
        item_id = orig_line.get("item_id") or orig_line.get("id")
        stock_product = restock_engine.line_stock_product_id(orig_line)
        if item_id:
            ret_line.order_item_id = str(item_id)
            ret_line.product_id = stock_product
        elif not stock_product:
            # A legacy line with no id was matched BY its product and keeps it
            # (the returnable-quantity book reads it); it still moves no stock.
            ret_line.restock = False
        ret_line.sku = ret_line.sku or str(orig_line.get("sku") or "")
        ret_line.product_name = ret_line.product_name or str(
            orig_line.get("product_name") or orig_line.get("name") or "")
        resolved.append({"ret_line": ret_line, "orig_line": orig_line})
    return resolved


def _priced_return_lines(
    lines: List[ReturnLine], order: Optional[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Build engine-ready dicts carrying the GST-INCLUSIVE gross `unit_price`
    the customer was billed for each line plus the `gst_rate` it was billed at.

    `unit_price` resolution (most authoritative first):
      1. the matching ORIGINAL order line's stored billed gross,
         (taxable_value + tax_amount) / quantity -- correct for inclusive AND
         legacy exclusive orders, so the refund always matches what was paid;
      2. legacy fallback (older orders with no stored taxable/tax): the till's
         NET unit_price grossed up by the resolved rate (preserves the #140
         under-refund fix);
      3. the till's unit_price unchanged (no order line / no rate).

    `gst_rate` resolution: original order line's rate, else the till's rate,
    else 0. It is used ONLY to back the tax OUT of the gross for the credit
    note -- `returns_engine` no longer grosses unit_price up (it is inclusive).

    Returns one dict per line carrying unit_price, gst_rate, return_qty, plus
    the identity/restock fields the rest of the flow needs.
    """
    idx = _order_line_index(order)
    by_item = idx["by_item"]
    by_product = idx["by_product"]
    out: List[Dict[str, Any]] = []
    for ln in lines:
        d = ln.model_dump()
        rate: Optional[float] = None
        orig = None
        if ln.order_item_id and str(ln.order_item_id) in by_item:
            orig = by_item[str(ln.order_item_id)]
        elif ln.product_id and str(ln.product_id) in by_product:
            orig = by_product[str(ln.product_id)]
        billed_unit: Optional[float] = None
        if orig is not None:
            orig_rate = orig.get("gst_rate")
            if orig_rate is not None:
                rate = float(orig_rate)
            billed_unit = _billed_unit_gross(orig)
        if rate is None and ln.gst_rate is not None:
            rate = float(ln.gst_rate)
        if billed_unit is not None:
            # Authoritative: the gross actually billed for this unit.
            d["unit_price"] = billed_unit
        elif rate:
            # Legacy order with no stored taxable/tax -> gross the till's NET
            # unit_price up by the rate so we still refund the full amount.
            try:
                d["unit_price"] = round(
                    float(d.get("unit_price") or 0.0) * (1.0 + rate / 100.0), 2
                )
            except (TypeError, ValueError):
                pass
        d["gst_rate"] = rate if rate is not None else 0.0
        out.append(d)
    return out


def _return_round_off(
    order: Optional[Dict[str, Any]],
    order_id: Optional[str],
    lines: List[ReturnLine],
    lines_gross: float,
) -> float:
    """The share of the bill's round off this return gives back (signed).

    Owner ruling 2026-10-08: a FULL return refunds what was paid (the rounded
    bill); a PARTIAL return refunds its lines at their real value and never
    re-rounds the original. Both are measured against what is LEFT of the bill
    (its rounded grand_total less every earlier return's gross):
      * the return that brings back the LAST unit -- one return of everything,
        or the final piece of several -- refunds exactly what is left, so the
        returns of one bill always add up to what the customer paid for it;
      * any other return refunds its lines, but never more than is left. On a
        rounded-DOWN bill whose kept lines are worth less than the round off,
        the lines alone would refund more than was paid (and the amount-paid
        cap would refuse the refund), so the round off comes off this one.
    Returns ``refund - lines_gross``. 0 for a bill made before the ruling (no
    ``round_off``), whose returns keep the old pricing exactly.
    """
    round_off = float((order or {}).get("round_off") or 0.0)
    if not round_off or not order_id:
        return 0.0
    left = max(
        round(
            float((order or {}).get("grand_total") or 0.0)
            - _sum_prior_refunds(order_id, "gross_refund"),
            2,
        ),
        0.0,
    )
    idx = _order_line_index(order)
    returning = [
        (_resolve_original_line(ln, idx), float(ln.return_qty or 0)) for ln in lines
    ]
    completes = True
    for line in (order or {}).get("items") or []:
        if not isinstance(line, dict):
            continue
        back_now = sum(q for orig, q in returning if orig is line)
        # THE count of a line's units already back (the return door's own).
        # Unreadable -> never settle the round off on a guess (the POST then
        # refuses at its own count).
        back = _units_already_back(order_id, line)
        if back is None or back[0] + back_now < _line_purchased_qty(line) - 1e-9:
            completes = False
            break
    refund = left if completes else min(lines_gross, left)
    return round(refund - lines_gross, 2)


def _price_return(
    lines: List[ReturnLine],
    order: Optional[Dict[str, Any]],
    order_id: Optional[str],
) -> tuple:
    """THE refund pricing for a return, shared by the quote and the POST so the
    two can never disagree: ``(priced_lines, gross_refund, round_off)``.
    ``gross_refund`` is what the customer paid for the returned units -- the
    lines' billed gross plus this return's share of the bill's round off (see
    _return_round_off). ``priced_lines`` stay the lines' own values (the GST
    reversal is backed out of those, never out of the round off). 400 on a bad
    line."""
    priced_lines = _priced_return_lines(lines, order)
    try:
        lines_gross = engine.returned_value(priced_lines)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    round_off = _return_round_off(order, order_id, lines, lines_gross)
    return priced_lines, round(lines_gross + round_off, 2), round_off


def _order_payment_method(order: Optional[Dict[str, Any]]) -> str:
    """Best-effort original payment method for defaulting a refund method."""
    if not order:
        return "SOURCE"
    for key in ("payment_method", "payment_mode", "paymentMode"):
        val = order.get(key)
        if val:
            return str(val)
    payments = order.get("payments") or []
    if isinstance(payments, list) and payments:
        first = payments[0] or {}
        val = first.get("method") or first.get("mode") or first.get("payment_method")
        if val:
            return str(val)
    return "SOURCE"


# Cash-in tenders a refund/collect leg may be recorded against (canonical form).
# ONLY these ever move a drawer or a gateway, so ONLY these are netted by the
# Day-End readers.
_REFUND_CASH_IN = ("CASH", "UPI", "CARD", "BANK_TRANSFER")

# Instruments a customer can PAY with that cannot be refunded back to
# themselves as drawer/gateway money (a gift voucher cannot be un-spent, loyalty
# points and EMI/credit settle elsewhere). A sale part-paid with one of these
# used to be UN-REFUNDABLE: the cash-in legs could never sum to the net refund,
# every payload 400'd or 422'd, and the only way out was a second same-tender
# CASH row -- which (before the aggregation fix) silently over-netted the
# drawer. The refundable substitute is STORE_CREDIT, which is RECORDED on the
# breakdown but NEVER netted into a drawer.
_ORDER_NON_REFUNDABLE = ("GIFT_VOUCHER", "EMI", "CREDIT")

# LOYALTY is NOT in that pool (owner ruling 2026-11-08): the part of a sale paid
# with points comes back AS POINTS -- the loyalty reversal restores them -- so it
# is never also paid as money or store credit. _points_paid_share takes it out
# of what a return pays; no refund leg may name it.
_POINTS_TENDER = "LOYALTY"

# Non-drawer tenders: never netted into a drawer. LOYALTY stays here so a leg
# saved before the 2026-11-08 ruling is still read as not-drawer money.
_REFUND_NON_DRAWER = ("STORE_CREDIT",) + _ORDER_NON_REFUNDABLE + (_POINTS_TENDER,)

# Every tender a NEW refund leg may name. STORE_CREDIT is the standard
# substitute for a non-refundable instrument; the instrument itself is accepted
# too (a voucher reissued as a voucher).
_REFUND_ALLOWED = _REFUND_CASH_IN + ("STORE_CREDIT",) + _ORDER_NON_REFUNDABLE

# Ceilings on an EXCHANGE replacement. The exchange difference feeds the cash
# drawer, so every client-supplied factor of it is a drawer input.
#
# _MAX_REPLACEMENT_QTY bounds ONE line; _MAX_REPLACEMENT_UNITS bounds the WHOLE
# order. The per-line bound alone was bypassable by splitting: 50 lines x qty 1
# each passed the line check and produced a Rs 344,100 COLLECT (the FE's
# add-replacement button had no dedupe, so two clicks on one frame already made
# two lines). _MAX_EXCHANGE_COLLECT is the belt-and-braces on the OUTPUT, so no
# future factor of the difference can move the drawer without tripping it.
# A genuine bulk swap is a separate sale, not a counter exchange.
_MAX_REPLACEMENT_QTY = 20
_MAX_REPLACEMENT_UNITS = 20
_MAX_EXCHANGE_COLLECT = 100000.0

# Floor on a negotiated replacement price, as a percentage OFF the catalog
# price. The catalog is a ceiling (an above-catalog price is refused); without a
# floor a dropped digit turned a Rs 1,100 COLLECT into Rs 5,899.99 of
# POS-redeemable store credit while the customer kept the frame -- and because
# the settlement flipped to REFUND the drawer never moved, so Day-End could not
# flag it. A discount deeper than this belongs on a fresh sale, not an exchange.
_MAX_EXCHANGE_DISCOUNT_PCT = 50.0


def _normalize_refund_tenders(
    raw: Optional[List["RefundTenderLine"]], net_amount: float
):
    """Validate + canonicalize an explicit refund-tender breakdown against the
    net refund. Returns (list_or_None, drawer_auto_netted).

    The Day-End drawer readers net off THIS breakdown only (never the inferred
    refund_method). ABSENT/empty -> (None, False): the refund is UNKNOWN to the
    drawer and netted nowhere (staff keep the manual workaround). A recognized,
    balanced breakdown -> (normalized_rows, True). Raises 400 on an unrecognized
    tender or a split whose sum does not equal the net refund (drawer integrity:
    a fabricated or unbalanced breakdown must never reach a money reader)."""
    if not raw:
        return None, False
    # FOLD same-method legs into ONE canonical row. Two {CASH, 2950} legs are
    # the same Rs 5,900 of cash as one {CASH, 5900} leg, and must be capped as
    # such: a per-leg cap gave EACH leg the full allowance, so splitting a
    # refund across rows bought a fresh allowance every time and let a cashier
    # over-net the drawer by the difference (a cash skim that reconciles clean).
    # Folding here also makes the PERSISTED breakdown canonical for the readers.
    folded: Dict[str, float] = {}
    order_seen: List[str] = []
    # The notes fold with the legs they belong to. Two CASH legs that fold into
    # one canonical Rs 5,900 row must carry the SUM of their two count sheets,
    # or the folded row would report half the money as notes.
    counted_rows: Dict[str, List[Dict[str, Any]]] = {}
    counted_state: Dict[str, str] = {}
    for t in raw:
        method = str(getattr(t, "method", "") or "").strip().upper()
        canon = canonicalize_tender(method)
        if canon not in _REFUND_ALLOWED:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Unrecognized refund tender '{method}'. Use CASH / UPI / "
                    "CARD / BANK, or STORE_CREDIT for the part of the sale paid "
                    "with a gift voucher / EMI / credit. Points paid on the sale "
                    "go back as points by themselves."
                ),
            )
        try:
            amt = round(float(getattr(t, "amount", 0) or 0), 2)
        except (TypeError, ValueError):
            amt = 0.0
        if amt <= 0:
            continue
        if canon not in folded:
            order_seen.append(canon)
        folded[canon] = round(folded.get(canon, 0.0) + amt, 2)
        leg_count = getattr(t, "cash_count", None)
        if leg_count is not None:
            # Raw off the wire -- merge_rows runs them through the ONE
            # normaliser, which is also the only thing that copes with a
            # sheet a caller sent as junk.
            counted_rows.setdefault(canon, []).append(leg_count.rows)
            # SUGGESTED is only kept when EVERY folded leg was suggested; one
            # human-counted leg makes the folded row a counted row.
            state = str(leg_count.state or cash_denom.STATE_COUNTED).upper()
            prior = counted_state.get(canon)
            counted_state[canon] = (
                state if prior is None or prior == state else cash_denom.STATE_COUNTED
            )
    out: List[Dict[str, Any]] = []
    for m in order_seen:
        row: Dict[str, Any] = {"method": m, "amount": folded[m]}
        # CASH-only: a UPI or store-credit refund has no notes to count. The
        # block is attached to the row and NEVER consulted by the balance gate
        # below -- the amount is what must equal the net refund.
        if m == "CASH":
            amount_paisa = cash_denom.rupees_to_paisa(folded[m])
            if m in counted_rows:
                merged = cash_denom.merge_rows(*counted_rows[m])
                row["cash_count"] = cash_denom.build_block(
                    merged,
                    amount_paisa,
                    state=counted_state.get(m) or cash_denom.STATE_COUNTED,
                )
            else:
                row["cash_count"] = cash_denom.not_captured_block(amount_paisa)
        out.append(row)
    total = round(sum(folded.values()), 2)
    if not out:
        return None, False
    # Paise-exact, with a float-noise guard so a legitimate 1-paisa rounding
    # (5899.99 vs 5900.00) is not rejected by binary-float representation error.
    # The FE uses the SAME 0.01 constant, so a split the till shows as balanced
    # is never 400'd here.
    if abs(round(total, 2) - round(float(net_amount or 0), 2)) > 0.01 + 1e-9:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Refund tender split (Rs {round(total, 2)}) must equal the net "
                f"refund (Rs {round(float(net_amount or 0), 2)})."
            ),
        )
    return out, True


def _normalize_collect_method(raw: Optional[str]) -> Optional[str]:
    """Canonicalize the EXCHANGE-COLLECT tender (the tender the price difference
    was taken in). ABSENT -> None (the collect is UNKNOWN to every money reader,
    never fabricated). Raises 400 on an unrecognized tender."""
    if not raw:
        return None
    canon = canonicalize_tender(str(raw).strip().upper())
    if canon not in _REFUND_CASH_IN:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unrecognized collect tender '{raw}'. "
                "Use CASH / UPI / CARD / BANK."
            ),
        )
    return canon


def _order_captured_tenders(order: Optional[Dict[str, Any]]) -> Dict[str, float]:
    """What each CASH-IN tender ACTUALLY collected on the source order.

    Sums ``order.payments[]`` by canonical tender (a negative row -- a legacy
    captured reversal -- reduces that tender). Only cash-in tenders are kept:
    they are the only ones that can be refunded back as drawer/gateway money.
    An order with NO payments[] (legacy / imported) yields {} -- the caller then
    treats the refund tender as UNVERIFIABLE."""
    out: Dict[str, float] = {}
    for p in (order or {}).get("payments") or []:
        if not isinstance(p, dict):
            continue
        canon = canonicalize_tender(p.get("method"), p.get("mode"))
        if canon not in _REFUND_CASH_IN:
            continue
        try:
            amt = float(p.get("amount", 0) or 0)
        except (TypeError, ValueError):
            amt = 0.0
        out[canon] = round(out.get(canon, 0.0) + amt, 2)
    return {k: v for k, v in out.items() if v > 0}


def _order_non_refundable_tenders(
    order: Optional[Dict[str, Any]], kinds: Tuple[str, ...] = _ORDER_NON_REFUNDABLE,
) -> Dict[str, float]:
    """What the order collected on instruments that CANNOT be refunded back to
    themselves as drawer/gateway money (gift voucher / EMI / credit), or on
    ``kinds``.

    This portion is legitimately refundable only as STORE_CREDIT (or a reissued
    instrument), and it is what makes an otherwise-DOA refund completable on a
    part-voucher sale."""
    out: Dict[str, float] = {}
    for p in (order or {}).get("payments") or []:
        if not isinstance(p, dict):
            continue
        canon = canonicalize_tender(p.get("method"), p.get("mode"))
        if canon not in kinds:
            continue
        try:
            amt = float(p.get("amount", 0) or 0)
        except (TypeError, ValueError):
            amt = 0.0
        out[canon] = round(out.get(canon, 0.0) + amt, 2)
    return {k: v for k, v in out.items() if v > 0}


def _points_paid(order: Optional[Dict[str, Any]]) -> float:
    """Rupees the bill took as a LOYALTY tender (0 when its points paid nothing)."""
    return _order_non_refundable_tenders(order, (_POINTS_TENDER,)).get(_POINTS_TENDER, 0.0)


# D28: what every door says about the points-paid part of a return on a bill
# whose points exception an admin closed (loyalty.points_waived). The share is
# still held back from the money; nothing promises that points go back.
POINTS_WAIVED_NOTE = "points for this bill are settled by head office and are not returned automatically"


def points_restore_share(order: Optional[Dict[str, Any]], share: Optional[float]) -> Optional[float]:
    """What a return hands loyalty.reverse_for_return: its points-paid share on
    a bill whose points paid a LOYALTY tender, else None (the engine then gives
    the whole redemption back, as before the ruling). The counter and the
    reconciliation sweep both pass it this way."""
    return round(float(share or 0), 2) if _points_paid(order) > 0 else None


def _points_paid_share(
    order: Optional[Dict[str, Any]], order_id: Optional[str], net_amount: float, *, strict: bool,
    own_refund: Optional[str] = None,
) -> float:
    """THE rule (owner 2026-11-08 / 2026-11-09): the part of this return the
    customer paid with loyalty points. It comes back as points -- exactly this
    share, through loyalty.reverse_for_return -- so it is never ALSO paid out as
    cash or store credit. A partial return gives back points IN PROPORTION
    (Rs 1,000 bill, Rs 900 cash + 100 points: a Rs 50 item gives back 5 points
    and Rs 45), cumulative per bill, never more than were spent.

    Counted in whole points at the bill's own redemption rate
    (loyalty.points_for_rupees), so the rupees held back here and the points
    given back there are the same amount: the bill's points through this return
    (its points x the bill's value returned so far, this return included, over
    the bill's value) less the points earlier returns of the bill held back,
    capped at this return's net. The share is a slice of the return's value
    after any restocking fee. The return that reaches the whole redemption
    takes the exact remainder. Cash caps and the partial-return rules are
    untouched; only the money a return pays shrinks by this. Every return door
    prices through here (quote, POST, Needs completing keeps it on the hold).

    "Earlier returns" are the COMPLETED docs (and unfinished online refunds,
    _counts_as_refunded; never ``own_refund``'s own claim) AND the live or kept refund holds
    of returns still being written or kept for Needs completing
    (_live_refund_holds). A hold carries its return's share from the moment it
    is reserved (_reserve_order_refund prices through here inside its
    compare-and-set). ``order`` must carry the bill's refund_holds as stored now."""
    from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal

    from .loyalty import bill_redemption, points_for_rupees

    paid = _points_paid(order)
    if paid <= 0 or not order_id:
        return 0.0
    holds = (order or {}).get("refund_holds") or {}
    try:
        live, held = _live_refund_holds(order_id, holds, field="points_paid_share", own_refund=own_refund)
        live_net, returned = _live_refund_holds(order_id, holds, own_refund=own_refund)
        points, value = bill_redemption(order_id)
    except HTTPException:
        if strict:
            raise
        live, held, live_net, returned, points, value = {}, 0.0, {}, 0.0, 0, 0.0  # a preview only
    except Exception as exc:  # noqa: BLE001 -- unknown is not none
        if strict:
            logger.error("[RETURNS] loyalty points of %s unreadable: %s", order_id, exc)
            raise HTTPException(status_code=503, detail=(
                "Could not check the loyalty points paid on this bill - try again. Nothing was recorded."))
        live, held, live_net, returned, points, value = {}, 0.0, {}, 0.0, 0, 0.0
    held += sum(float((h or {}).get("points_paid_share") or 0) for h in live.values())
    returned += sum(float((h or {}).get("amount") or 0) for h in live_net.values())
    if points <= 0 or value <= 0:
        points, value = 1, 1.0  # no rupee value on the redemption: a point is a rupee
    whole = points_for_rupees(paid, points, value)
    billed = _order_billed_total(order)
    upto = whole
    if billed > 0:
        upto = min(whole, int((Decimal(whole) * Decimal(str(round(returned + float(net_amount), 2)))
                               / Decimal(str(billed))).quantize(Decimal(1), rounding=ROUND_HALF_UP)))
    room = int((Decimal(str(net_amount)) * points / Decimal(str(value))).quantize(Decimal(1), rounding=ROUND_FLOOR))
    held_points = points_for_rupees(held, points, value)
    take = max(0, min(upto - held_points, room))
    if take <= 0:
        return 0.0
    if held_points + take >= whole:
        return round(max(0.0, min(paid - held, float(net_amount))), 2)
    return round(take * value / points, 2)


def _prior_refund_tenders(order_id: Optional[str]) -> Dict[str, float]:
    """Per-tender refunds ALREADY issued against an order (COMPLETED returns
    carrying an explicit ``refund_tenders`` breakdown). Feeds the per-tender
    refund cap so two half refunds cannot together exceed what a tender
    collected. Fail-soft -> {}."""
    out: Dict[str, float] = {}
    if not order_id:
        return out
    coll = _returns_coll()
    if coll is None:
        return out
    try:
        for doc in coll.find({"order_id": order_id}, {"_id": 0}):
            if doc.get("status") != "COMPLETED":
                continue
            for leg in doc.get("refund_tenders") or []:
                if not isinstance(leg, dict):
                    continue
                canon = canonicalize_tender(leg.get("method"))
                try:
                    amt = float(leg.get("amount") or 0)
                except (TypeError, ValueError):
                    amt = 0.0
                if amt > 0:
                    out[canon] = round(out.get(canon, 0.0) + amt, 2)
    except Exception as exc:  # noqa: BLE001
        logger.debug("[RETURNS] _prior_refund_tenders lookup failed: %s", exc)
    return out


def _resolve_replacement_prices(
    replacement_dump: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Re-price EXCHANGE replacement lines from the PRODUCT MASTER.

    The exchange settlement (replacement total - returned value) now drives real
    money: a COLLECT feeds the expected drawer. A client-typed replacement price
    is therefore a drawer input, and a single fat-finger manufactures a phantom
    shortage against the closing cashier -- a Rs 59,000 replacement typed against
    a Rs 5,900 return produced a Rs 53,100 COLLECT and moved the drawer by it.
    So the server resolves the price exactly as it resolves the refund side:
    ``product_id`` -> catalog ``offer_price``/``price``/``mrp``.

    A line whose product cannot be resolved is REJECTED (400) rather than
    trusted: an exchange swaps for a real catalogued item, and the alternative
    is letting an unverifiable number reach a till figure. Returns a NEW list;
    the caller's input is not mutated."""
    if not replacement_dump:
        return replacement_dump
    repo = None
    try:
        repo = get_product_repository()
    except Exception:  # noqa: BLE001
        repo = None
    if repo is None:
        # No catalog available (mock / degraded): do NOT silently trust the
        # client price for a drawer figure.
        raise HTTPException(
            status_code=503,
            detail=(
                "Product catalog unavailable - an exchange cannot be priced "
                "right now. Try again shortly."
            ),
        )
    out: List[Dict[str, Any]] = []
    total_units = 0
    for line in replacement_dump:
        row = dict(line)
        pid = str(row.get("product_id") or "").strip()
        name = row.get("name") or pid or "replacement item"
        product = None
        if pid:
            try:
                product = repo.find_by_id(pid)
            except Exception:  # noqa: BLE001
                product = None
        if product is None and row.get("sku"):
            try:
                product = repo.find_by_sku(str(row.get("sku")).strip())
            except Exception:  # noqa: BLE001
                product = None
        if product is None:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Replacement item '{name}' is not in the catalog, so its "
                    "price cannot be verified. Pick the replacement from the "
                    "product search (a typed price cannot be used for an "
                    "exchange - it would move the cash drawer)."
                ),
            )
        catalog_price = None
        for key in ("offer_price", "price", "mrp"):
            val = product.get(key)
            if val not in (None, ""):
                try:
                    catalog_price = round(float(val), 2)
                except (TypeError, ValueError):
                    catalog_price = None
                if catalog_price is not None:
                    break
        if catalog_price is None or catalog_price <= 0:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Replacement item '{name}' has no price in the catalog, so "
                    "the exchange difference cannot be computed."
                ),
            )
        # ---- QUANTITY: the OTHER half of the drawer input -----------------
        # unit_price was made server-authoritative; quantity was not, and the
        # drawer figure is unit_price x quantity. Measured before this guard:
        # quantity 50 -> collect_amount 344100.00 (a Rs 343,000 phantom
        # shortage from one fat-finger on the adjacent input box), 1e6 ->
        # 6,999,994,100.00, and 2.5 was accepted.
        raw_qty = row.get("quantity", 1)
        try:
            qty = float(raw_qty)
        except (TypeError, ValueError):
            qty = -1.0
        if qty <= 0:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Replacement item '{name}' needs a quantity of at least 1."
                ),
            )
        if abs(qty - round(qty)) > 1e-9:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Replacement quantity for '{name}' must be a whole number "
                    f"(got {qty:g})."
                ),
            )
        qty = int(round(qty))
        if qty > _MAX_REPLACEMENT_QTY:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Replacement quantity {qty} for '{name}' exceeds the "
                    f"per-line limit of {_MAX_REPLACEMENT_QTY} for an exchange. "
                    "Raise a separate sale for a bulk swap - a quantity this "
                    "large moves the cash drawer by the difference."
                ),
            )
        row["quantity"] = qty

        # ---- PRICE: the catalog is a CEILING, not an override -------------
        # Optical retail discounts routinely. Forcing the catalog price made a
        # frame sold at 15% off and swapped for the SAME sku manufacture a
        # COLLECT the customer never owed, with no honest payload available. So
        # a client price AT OR BELOW the catalog is honoured (the real
        # negotiated number) and anything ABOVE it is refused -- the drawer can
        # never be moved upward by a typed figure.
        client_price = None
        raw_price = row.get("unit_price")
        if raw_price not in (None, ""):
            try:
                client_price = round(float(raw_price), 2)
            except (TypeError, ValueError):
                client_price = None
        if client_price is not None and client_price > catalog_price + 0.01:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Replacement price Rs {client_price:.2f} for '{name}' is "
                    f"above the catalog price Rs {catalog_price:.2f}. A price "
                    "above catalog cannot be charged on an exchange - it would "
                    "move the cash drawer by the difference."
                ),
            )
        # FLOOR. The ceiling above stops a price being typed UP; without this a
        # price typed DOWN was equally free, and a deep one flips the settlement
        # into REFUND and mints store credit invisibly.
        floor_price = round(catalog_price * (1 - _MAX_EXCHANGE_DISCOUNT_PCT / 100.0), 2)
        if client_price is not None and 0 < client_price < floor_price - 0.01:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Replacement price Rs {client_price:.2f} for '{name}' is more "
                    f"than {_MAX_EXCHANGE_DISCOUNT_PCT:.0f}% below the catalog "
                    f"price Rs {catalog_price:.2f} (floor Rs {floor_price:.2f}). "
                    "A discount that deep must go through a fresh sale, not an "
                    "exchange - here it would move the cash drawer."
                ),
            )
        if client_price is not None and client_price > 0:
            row["unit_price"] = client_price
            row["price_source"] = (
                "CATALOG" if abs(client_price - catalog_price) <= 0.01
                else "NEGOTIATED"
            )
            row["catalog_price"] = catalog_price
            row["discount_from_catalog"] = round(catalog_price - client_price, 2)
        else:
            row["unit_price"] = catalog_price
            row["price_source"] = "CATALOG"
            row["catalog_price"] = catalog_price
            row["discount_from_catalog"] = 0.0
        total_units += qty
        out.append(row)

    # PER-ORDER unit cap. The per-line cap above is bypassable by splitting the
    # same units across rows, which is exactly what the FE's un-deduped
    # add-replacement button produces.
    if total_units > _MAX_REPLACEMENT_UNITS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"This exchange replaces {total_units} units, above the limit of "
                f"{_MAX_REPLACEMENT_UNITS} for a counter exchange. Raise a "
                "separate sale for a bulk swap - a swap this large moves the "
                "cash drawer by the difference."
            ),
        )
    return out


def _gate_exchange_settlement(
    settlement: Optional[Dict[str, Any]],
    replacement_priced: List[Dict[str, Any]],
    gross_refund: float,
) -> None:
    """Guard the OUTPUT of the exchange settlement, not just its inputs.

    Two failures the input guards cannot see:

    * DIRECTION FLIP -- a negotiated (discounted) replacement price may reduce
      what the customer owes, but it must never turn a COLLECT into a REFUND.
      That flip is how a typed Rs 0.01 minted Rs 5,899.99 of POS-redeemable
      store credit while the customer kept a Rs 7,000 frame, and because the
      drawer does not move on a REFUND, Day-End could never flag it.
    * ABSURD COLLECT -- the difference is a drawer input, so it carries its own
      ceiling regardless of which factor (price, quantity, line count) inflated
      it. This is the backstop that makes a future new factor safe by default.
    """
    if not settlement:
        return
    direction = settlement.get("direction")
    difference = float(settlement.get("difference") or 0)

    if direction == engine.REFUND:
        # What WOULD the direction have been at catalog prices?
        catalog_total = round(
            sum(
                float(r.get("quantity") or 0) * float(r.get("catalog_price") or 0)
                for r in replacement_priced
            ),
            2,
        )
        if catalog_total + 0.01 >= gross_refund:
            raise HTTPException(
                status_code=400,
                detail=(
                    "The replacement prices entered turn this exchange into a "
                    f"Rs {difference:.2f} REFUND, but at catalog prices "
                    f"(Rs {catalog_total:.2f}) the customer owes money. Check the "
                    "replacement price - a discount cannot create store credit "
                    "on an exchange."
                ),
            )

    if direction == engine.COLLECT and difference > _MAX_EXCHANGE_COLLECT:
        raise HTTPException(
            status_code=400,
            detail=(
                f"This exchange would collect Rs {difference:.2f}, above the "
                f"Rs {_MAX_EXCHANGE_COLLECT:.2f} limit for a counter exchange. "
                "Check the replacement items - a figure this large moves the "
                "cash drawer by the difference."
            ),
        )


def _gate_refund_tenders_against_order(
    refund_tenders: Optional[List[Dict[str, Any]]],
    *,
    order: Optional[Dict[str, Any]],
    order_id: Optional[str],
):
    """AUTHORITATIVE server-side cross-check of a declared refund breakdown.

    A UI rule is not a control: a direct POST of ``{refund_tenders:[{CASH, 8000}]}``
    against a 100%-CARD sale would otherwise be accepted, stamp
    ``drawer_auto_netted`` and lower the expected drawer by Rs 8,000 -- a
    cash-skim that reconciles clean. So a tender may only be refunded up to what
    THAT tender actually collected on the source order, net of prior per-tender
    refunds. A leg naming a tender the order never collected, or exceeding its
    remaining captured amount, is rejected 422 TENDER_MISMATCH (the same shape
    the F27 original-tender lock already uses).

    NON-DRAWER legs (STORE_CREDIT, or a reissued gift voucher / loyalty / EMI /
    credit) are capped against what the order took on those NON-REFUNDABLE
    instruments -- that is the portion which legitimately cannot come back as
    cash. They are recorded but never netted into a drawer by the readers.

    UNVERIFIABLE orders (no captured payments[] at all -- legacy / imported)
    are NOT blocked (that would break legitimate legacy refunds) but are
    DOWNGRADED to UNKNOWN: the breakdown is dropped so no drawer or gateway
    figure is moved by a claim the server could not verify.

    Returns ``(refund_tenders_or_None, drawer_auto_netted)``."""
    if not refund_tenders:
        return None, False
    captured = _order_captured_tenders(order)
    non_refundable = _order_non_refundable_tenders(order)
    if not captured and not non_refundable:
        # Cannot verify -> record the refund but never auto-net it.
        logger.info(
            "[RETURNS] refund tender unverifiable (order %s has no captured "
            "payments) -- recorded as UNKNOWN, not auto-netted",
            order_id,
        )
        return None, False
    prior = _prior_refund_tenders(order_id)
    # AGGREGATE THE WHOLE REQUEST PER TENDER BEFORE CAPPING. Capping per LEG
    # handed every leg the full allowance, so N legs of the same tender bought N
    # allowances: [{CASH,2950},{CASH,2950}] passed on an order that only ever
    # took Rs 3,000 in cash, dropping the expected drawer Rs 2,900 below what
    # the till received -- the cashier refunds the customer on UPI, lifts the
    # notes, and still closes BALANCED. Callers fold same-method legs upstream;
    # this re-aggregation is the belt-and-braces that makes the cap correct for
    # ANY caller, including a future one that skips the fold.
    requested: Dict[str, float] = {}
    for leg in refund_tenders:
        method = str(leg.get("method") or "")
        try:
            amount = float(leg.get("amount") or 0)
        except (TypeError, ValueError):
            amount = 0.0
        requested[method] = round(requested.get(method, 0.0) + amount, 2)

    # The non-drawer pool: the part of the sale paid with an instrument that
    # cannot come back as cash. STORE_CREDIT draws on the WHOLE pool (it is the
    # standard substitute); a reissued instrument draws on its own bucket.
    non_refundable_total = round(sum(non_refundable.values()), 2)

    def _allowance(method: str) -> float:
        if method == "STORE_CREDIT":
            return non_refundable_total
        if method in _ORDER_NON_REFUNDABLE:
            return non_refundable.get(method, 0.0)
        return captured.get(method, 0.0)

    for method, amount in requested.items():
        remaining = round(_allowance(method) - prior.get(method, 0.0), 2)
        if remaining <= 0 or amount > remaining + 0.01:
            raise HTTPException(
                status_code=422,
                detail={
                    "reason": "TENDER_MISMATCH",
                    "requested_method": method,
                    "requested_amount": round(amount, 2),
                    "captured_on_tender": round(_allowance(method), 2),
                    "already_refunded_on_tender": round(prior.get(method, 0.0), 2),
                    "refundable_on_tender": max(remaining, 0.0),
                    "message": (
                        f"Cannot refund Rs {amount:.2f} to {method}: this order "
                        f"allows Rs {_allowance(method):.2f} on that tender and "
                        f"Rs {prior.get(method, 0.0):.2f} has already been "
                        "refunded to it. A refund can only go back to a tender "
                        "the customer actually paid with."
                    ),
                },
            )
    return refund_tenders, True


class CreditNotConfirmed(Exception):
    """The store credit may already be on the customer's balance (the write
    landed but could not be confirmed): its ledger line stays ISSUING and the
    reconciler settles it. Never reported as 'nothing was recorded'."""

    def __init__(self, entry_id: str, moves_balance: bool = True):
        super().__init__(entry_id)
        self.entry_id = entry_id
        # False: a line that moves no balance (paid in points) -- the balance
        # never changes and a person finishes it (round 12 wording).
        self.moves_balance = moves_balance


CREDIT_UNCONFIRMED_MESSAGE = (
    "The store credit could not be confirmed just now - it may already be on the customer's "
    "balance. Do NOT redo this return: it settles by itself within 10 minutes. Check the "
    "customer's store-credit balance then; if the credit is not there, ask an admin."
)
# Round 12: a points-paid credit line (no balance moves) whose save could not
# be confirmed waits for a person; it never settles by itself.
LINE_UNCONFIRMED_MESSAGE = (
    "This return's credit note could not be confirmed as saved. Do NOT redo this return and give "
    "nothing at the counter: an admin or Accounts finish it in Returns > Needs completing."
)


def _scale_gst_view(view: Dict[str, Any], round_off: float, net: float) -> Tuple[Dict[str, Any], float]:
    """The return's tax breakup scaled to what is actually refunded (net of a
    restocking fee): (view, round off share). gross + round off == net."""
    whole = float(view.get("gross") or 0.0) + float(round_off or 0.0)
    if whole <= 0:
        return view, round_off
    f = float(net) / whole
    by_rate = {}
    for rate, b in (view.get("by_rate") or {}).items():
        tv, t = round(float(b.get("taxable") or 0) * f, 2), round(float(b.get("tax") or 0) * f, 2)
        by_rate[rate] = {**b, "taxable": tv, "tax": t, "gross": round(tv + t, 2)}
    ro = round(float(round_off or 0.0) * f, 2)
    tax = round(float(view.get("tax") or 0.0) * f, 2)
    taxable = round(float(net) - tax - ro, 2)
    return ({**view, "taxable": taxable, "tax": tax, "gross": round(taxable + tax, 2),
             "by_rate": by_rate or view.get("by_rate"), "scaled_for_fee": True}, ro)


def _gst_view_as_filed(view: Dict[str, Any], entry: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The return doc's tax breakup restated to the credit note actually filed
    (its taxable / tax stamps): each rate's share scaled, so the doc and the
    note never disagree (a restocking fee lowers both alike)."""
    if not entry or entry.get("taxable") is None or entry.get("tax") is None:
        return view
    taxable, tax = float(entry["taxable"]), float(entry["tax"])
    old_tax = float(view.get("tax") or 0.0)
    old_taxable = float(view.get("taxable") or 0.0)
    by_rate = {}
    for rate, b in (view.get("by_rate") or {}).items():
        t = round(float(b.get("tax") or 0) * (tax / old_tax), 2) if old_tax else 0.0
        tv = round(float(b.get("taxable") or 0) * (taxable / old_taxable), 2) if old_taxable else 0.0
        by_rate[rate] = {"taxable": tv, "tax": t, "gross": round(tv + t, 2)}
    return {**view, "taxable": round(taxable, 2), "tax": round(tax, 2),
            "gross": round(taxable + tax, 2), "by_rate": by_rate or view.get("by_rate")}


class CeilingUnreadable(Exception):
    """The bill's credit notes could not be read: its refundable ceiling is
    unknown (callers fail CLOSED)."""


def credit_notes_outside_returns(order_id: Optional[str]) -> float:
    """Store credit already given on this bill by credit notes that have no
    returns doc behind them (a superadmin credit note, a credit still in
    flight before its doc): applied and in-flight ISSUED / ISSUING rows tied
    to the order. A counter return's own unconfirmed line is counted by its
    refund hold instead. Raises CeilingUnreadable on a read error."""
    if not order_id:
        return 0.0
    ledger = _ledger_coll()
    if ledger is None:
        return 0.0
    try:
        rows = list(ledger.find({"order_id": order_id, "type": {"$in": [scl.ISSUED, "ISSUING"]}}))
        coll = _returns_coll()
        documented = ({d.get("return_id") for d in coll.find({"order_id": order_id}) if _counts_as_refunded(d)}
                      if coll is not None and rows else set())
    except Exception as exc:  # noqa: BLE001
        logger.error("[RETURNS] credit notes unreadable for %s: %s", order_id, exc)
        raise CeilingUnreadable(order_id) from exc
    total = 0.0
    for row in rows:
        if row.get("undo_on_void") or (row.get("ref") and row.get("ref") in documented):
            continue
        try:
            total += max(float(row.get("delta") or 0), 0.0)
        except (TypeError, ValueError):
            raise CeilingUnreadable(order_id)
    return round(total, 2)


def refundable_ceiling(order: Optional[Dict[str, Any]], *, include_credit_notes: bool = True) -> Optional[float]:
    """THE most a bill can refund: what was paid -- and, on an online order
    whose IMS bill differs from what Shopify charged (shopify_totals_check
    MISMATCH), never more than Shopify's own total (an unreadable Shopify
    total: 0, fail closed) -- less the store credit already given on it by
    credit notes with no returns doc (``include_credit_notes``; the Shopify
    door counts those in its own given-back total). None when the order
    tracks no payment (the caller's legacy fallback). Raises
    CeilingUnreadable when the credit notes cannot be read."""
    o = order or {}
    paid = o.get("amount_paid")
    if paid is None:
        return None
    try:
        ceiling = float(paid or 0.0)
    except (TypeError, ValueError):
        return 0.0
    check = o.get("shopify_totals_check") or {}
    if check.get("status") == "MISMATCH":
        try:
            ceiling = min(ceiling, float(check.get("shopify_total")))
        except (TypeError, ValueError):
            return 0.0
    if include_credit_notes:
        ceiling -= credit_notes_outside_returns(o.get("order_id"))
    return round(max(ceiling, 0.0), 2)


_RETURN_STILL_SETTLING = (
    "An earlier return on this bill is still being confirmed (its store credit could not be "
    "confirmed at the time). No new return can be taken on this bill until it settles - it "
    "settles by itself within 10 minutes; if a task about it is open, an admin must finish it "
    "first. Nothing was recorded."
)


def _refuse_while_a_return_settles(order: Dict[str, Any], order_id: Optional[str]) -> None:
    """A counter return whose credit was unconfirmed holds the bill: no NEW
    return (of any unit -- a multi-quantity line's other units too) while its
    credit line is still ISSUING, or while its kept refund hold has no
    COMPLETED return doc (the credit landed but the return was never
    recorded). Fails CLOSED (503)."""
    if not order_id:
        return
    try:
        ledger = _ledger_coll()
        if ledger is not None and ledger.find_one(
                {"order_id": order_id, "type": "ISSUING", "undo_on_void": {"$ne": None}}) is not None:
            raise HTTPException(status_code=409, detail=_RETURN_STILL_SETTLING)
        # A door's kept hold (fence_bill_hold) is not a counter return: the
        # reservation refuses it with its own answer (_reserve_order_refund).
        kept = [rid for rid, h in (order.get("refund_holds") or {}).items()
                if (h or {}).get("kept") and not (h or {}).get("door")]
        coll = _returns_coll()
        if kept and coll is not None:
            done = {d.get("return_id") for d in coll.find(
                {"order_id": order_id, "status": {"$in": list(_NO_MONEY_DOC_STATUSES)}})}
            for rid in [r for r in kept if r not in done]:
                line = ledger.find_one({"entry_id": f"{rid}:credit"}) if ledger is not None else None
                if line is not None and line.get("type") == "ISSUING":
                    raise HTTPException(status_code=409, detail=_RETURN_STILL_SETTLING)
                raise HTTPException(status_code=409, detail=_unfinished_return_message(
                    rid, line, (order.get("refund_holds") or {}).get(rid) or {}))
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("[RETURNS] settling state unreadable for %s: %s", order_id, exc)
        raise HTTPException(status_code=503, detail="Could not check this bill's earlier returns - try again.")


_NO_MONEY_DOC_STATUSES = ("COMPLETED", "NOTHING_PAID")

HOLD_STILL_RUNNING = "This return is still being processed - try again in a few minutes."


def _hold_actionable(hold: Optional[Dict[str, Any]], line: Optional[Dict[str, Any]]) -> bool:
    """THE rule for touching an unfinished return's hold (Needs completing,
    complete_return_record, the stuck-hold sweep): it is KEPT, older than the
    reconciler's timeout, and no credit line still settling owns it. Anything
    younger may be a press still running."""
    from datetime import timedelta

    from api.utils.event_time import parse_event_utc_naive

    from .customers import PENDING_TIMEOUT_SECONDS

    hold = hold or {}
    if not hold.get("kept") or (line is not None and line.get("type") == "ISSUING"):
        return False
    at = parse_event_utc_naive(hold.get("at"))
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=PENDING_TIMEOUT_SECONDS)
    return at is not None and at <= cutoff


def _unfinished_return_message(rid: str, line: Optional[Dict[str, Any]], hold: Dict[str, Any]) -> str:
    """THE refusal for a bill held by an unfinished return: "paid" is said
    only when a credit line is final (or a person confirmed it); otherwise
    what IMS knows -- never a claim that money went out when it did not."""
    if line is not None and line.get("type") in (scl.ISSUED, scl.ADJUSTED) and line.get("applied") is not False:
        what = "gave store credit but its record was never completed"
    elif hold.get("doc") or hold.get("money_out"):
        what = "was recorded at the counter but its record was not saved"
    else:
        what = "was never finished - IMS does not know whether anything was paid on it"
    return (f"An earlier return on this bill ({rid}) {what}. An admin or Accounts must finish it first: "
            f"Returns > Needs completing ({rid}). Nothing was recorded.")


def _reassert_return_claims(row: Dict[str, Any]) -> None:
    """A counter return's credit landed after the reconciler voided its line
    and gave its claims back: take the units and the hold again (the press
    records the return). A unit that cannot be taken again (returned since)
    puts a P1 task in front of Accounts."""
    spec = row.get("undo_on_void") or {}
    order_id = spec.get("order_id")
    lost = []
    for line in spec.get("lines") or []:
        orig = {"item_id": line.get("item_id"), "product_id": line.get("product_id"),
                "quantity": line.get("purchased") or line.get("qty"),
                "removed_from_bill": line.get("removed_from_bill")}
        try:
            if not _claim_returnable_qty(order_id, orig, float(line.get("qty") or 0), token=line.get("token")):
                lost.append(line)
        except Exception:  # noqa: BLE001
            lost.append(line)
    _keep_order_refund_hold(order_id, spec.get("return_id"), amount=spec.get("net_amount"),
                            extra=({"points_paid_share": spec["points_paid_share"]}
                                   if spec.get("points_paid_share") is not None else None))
    if lost:
        logger.error("[RETURNS] return %s: units could not be claimed again after a healed credit: %s",
                     spec.get("return_id"), lost)
        from .customers import _task_credit_settled_without_record

        _task_credit_settled_without_record(row)


def sweep_stuck_return_holds() -> int:
    """The reconciler's look at kept refund holds no one owns: older than the
    pending timeout, with no COMPLETED (or nothing-paid) doc, and no credit
    line -- or a VOID one -- and no unsaved doc (those carry their own task).
    Each raises ONE P1 task (return_hold_stuck:<return id>) for the store and
    Accounts. Never released here: a cash-only return may already have put
    its units back. A door's kept hold older than its ttl whose record does
    not count raises door_hold_stuck:<order>:<key> the same way (D79: it
    refuses every refund of the bill). Returns the number found. ponytail: one pass over orders
    holding refund holds; fine at shop scale."""
    orders, coll, ledger = _orders_coll(), _returns_coll(), _ledger_coll()
    if orders is None or coll is None:
        return 0
    found = 0
    try:
        bills = list(orders.find({"refund_holds_v": {"$ne": None}}))
    except Exception as exc:  # noqa: BLE001
        logger.error("[RETURNS] refund holds unreadable: %s", exc)
        return 0
    for order in bills:
        for rid, hold in (order.get("refund_holds") or {}).items():
            hold = hold or {}
            if hold.get("door"):
                # A door fenced (kept) and never released, older than its ttl,
                # whose record does not count: every refund of the bill is
                # refused. Never released here (the press may still be
                # writing) -- a person is told.
                try:
                    stuck = (hold.get("kept") and _hold_aged_out({**hold, "kept": False})
                             and _live_refund_holds(order.get("order_id"), {rid: hold})[0])
                except Exception as exc:  # noqa: BLE001
                    logger.error("[RETURNS] door hold %s unreadable: %s", rid, exc)
                    continue
                if stuck:
                    found += 1
                    _task_door_hold_stuck(order, rid, hold)
                continue
            try:
                if coll.find_one({"return_id": rid, "status": {"$in": list(_NO_MONEY_DOC_STATUSES)}}):
                    continue
                if hold.get("doc"):
                    # D95(3): its press could not confirm its record (503) and
                    # was never pressed again, and no record landed: its own task.
                    if _hold_actionable(hold, None):
                        found += 1
                        _task_return_doc_missing(hold["doc"])
                    continue
                line = _real_credit_line(ledger.find_one({"entry_id": f"{rid}:credit"})
                                         if ledger is not None else None)
            except Exception as exc:  # noqa: BLE001
                logger.error("[RETURNS] stuck hold %s unreadable: %s", rid, exc)
                continue
            if not _hold_actionable(hold, line):
                continue
            if line is not None and line.get("type") != "VOID":
                continue  # final: its own task
            found += 1
            _task_return_hold_stuck(order, rid, hold, line)
    # D122(3): first, the stock steps that stopped part way are finished here
    # (a Goods back press that stopped too).
    found += finish_stopped_stock_steps()
    try:
        from ..services.shopify_refund import finish_stopped_goods_back

        db = _get_db()
        found += finish_stopped_goods_back(db) if db is not None else 0
    except Exception as exc:  # noqa: BLE001
        logger.error("[RETURNS] stopped Goods back presses not finished: %s", exc)
    # D95(2)/(4): a record whose stock step is still open long after it was
    # written (its press stopped after the record landed): ONE task, naming
    # the button that places the units.
    try:
        unplaced = list(coll.find({"status": "COMPLETED", "stock_pending": True,
                                   "stock_task_raised": {"$ne": True}}))
    except Exception as exc:  # noqa: BLE001
        logger.error("[RETURNS] unplaced returns unreadable: %s", exc)
        unplaced = []
    for doc in unplaced:
        if _step_stale(doc.get("restock_started_at") or doc.get("created_at")) and _task_units_not_placed(doc):
            found += 1
    # D123: an owed return whose payout row is stored is settled as paid.
    return found + settle_paid_owed_returns()


def settle_paid_owed_returns() -> int:
    """D123, the sweep's read: every return still on the owed list whose
    payout row is stored is settled as paid (settle_owed_paid). Returns how
    many it settled."""
    coll = _returns_coll()
    if coll is None:
        return 0
    try:
        owed = list(coll.find({"status": "COMPLETED", "owed_amount": {"$gt": 0}, "owed_paid_at": None}))
    except Exception as exc:  # noqa: BLE001
        logger.error("[RETURNS] owed returns unreadable: %s", exc)
        return 0
    return sum(1 for doc in owed if settle_owed_paid(coll, doc, actor=SWEEP_ACTOR) is None)


SWEEP_ACTOR = {"user_id": "system:returns-sweep"}


def _stock_step_stopped(doc: Dict[str, Any]) -> bool:
    """Is this record's stock step one the hourly sweep runs now (D122(3) as
    amended by D130(1))?

    * A step a worker STARTED (a claim this code took: it carries a token)
      and that stopped part way: claimed, the claim older than a worker runs
      (S3); or given back / reopened (_reopen_by_booking) with no closing
      stamp since its start (S1 with nobody told).
    * A step NOBODY started, on a COUNTER record only (the goods were handed
      over at the counter: a press that died between its record and its
      claim, a record Needs completing wrote): STARTED here,
      _COUNTER_START_AFTER_SECONDS after the record was written.

    Never: a step that is running; a step stamped 'not everything placed'
    (its person was told: it keeps one open task, D130(2)); a Shopify-refund
    record's step nobody started (D130(1): those goods come back by post --
    only Goods back, or a confirm that says the goods are back, starts it);
    and a claim with no token, left 'in progress' by the code before this PR
    (D122(7), D130(4): its units moved without a return slot -- listed for a
    person, never re-run blind; a person's 'Update stock' still takes it
    over)."""
    from api.utils.event_time import parse_event_utc_naive

    if doc.get("restock_applied") or doc.get("status") == "NOTHING_PAID":
        return False
    if doc.get("restock_claim"):
        started = doc.get("restock_started_at")
        if not doc.get("restock_in_progress"):
            done = doc.get("restock_completed_at")
            try:
                if done and started and parse_event_utc_naive(done) >= parse_event_utc_naive(started):
                    return False  # stamped: not everything could be placed, its task says why
            except Exception:  # noqa: BLE001 -- an unreadable stamp is no stamp
                pass
        return _step_stale(started, _STOCK_CLAIM_STALE_SECONDS)
    if doc.get("shopify_refund_id") or doc.get("restock_in_progress"):
        return False
    return (doc.get("status") == "COMPLETED" and bool(doc.get("stock_pending"))
            and _step_stale(doc.get("created_at"), _COUNTER_START_AFTER_SECONDS))


# A counter record's stock step nobody started is started by the hourly sweep
# this long after its record was written (D130(1)): longer than any press runs.
_COUNTER_START_AFTER_SECONDS = 15 * 60


def finish_stopped_stock_steps() -> int:
    """D122(3) / D130: every stock step _stock_step_stopped names is run here,
    by the same code on the same return slots as 'Update stock'
    (_run_stock_step): what already moved is read from the stock rows and
    credited, nothing is placed twice. Never a task asking a person to check
    or add a unit. A run that cannot place everything (the order unreadable,
    no physical shop, a unit write that failed) keeps ONE open
    blocked-restock task for its record, under a fixed id -- also on a
    Shopify-refund record (D130(2): never a step left with nobody told).
    Returns the number of steps it ran."""
    coll = _returns_coll()
    if coll is None:
        return 0
    try:
        stopped = list(coll.find(
            {"restock_applied": {"$ne": True}, "status": {"$ne": "NOTHING_PAID"},
             "$or": [{"restock_claim": {"$exists": True}},
                     {"stock_pending": True, "shopify_refund_id": {"$in": [None, ""]}}]},
            {"_id": 0, "return_id": 1, "restock_started_at": 1, "restock_completed_at": 1,
             "restock_in_progress": 1, "restock_claim": 1, "restock_applied": 1, "status": 1,
             "restock_store_id": 1, "store_id": 1, "shopify_refund_id": 1, "created_at": 1,
             "stock_pending": 1, "order_id": 1, "items": 1, "recovered": 1, "historical": 1,
             "order_number": 1, "processing_store_id": 1}))
    except Exception as exc:  # noqa: BLE001
        logger.error("[RETURNS] stopped stock steps unreadable: %s", exc)
        return 0
    found = 0
    for doc in stopped:
        if not doc.get("return_id") or not _stock_step_stopped(doc):
            continue  # running, stamped, or not the sweep's to start
        found += 1
        try:
            # An online order's units go back to the shop the record names
            # (the press's counter, or where an earlier run landed them).
            step = _run_stock_step(coll, doc["return_id"], SWEEP_ACTOR, doc.get("restock_store_id"))
            logger.info("[RETURNS] sweep ran the stock step of %s: %s", doc["return_id"], step.get("message"))
        except Exception as exc:  # noqa: BLE001 -- stays S1 / S3: tried again next tick
            logger.error("[RETURNS] sweep could not finish the stock step of %s: %s", doc["return_id"],
                         getattr(exc, "detail", exc))
            continue
        if "stock_pending" in step and not step.get("restock_applied"):
            # This run ended 'not everything placed': its person is told.
            _keep_stock_task_open(coll, doc, step)
        try:
            import asyncio

            # This runs in the scheduler's worker thread (no event loop here).
            asyncio.run(_announce_set_aside(step.get("set_aside_units"), doc.get("store_id"), SWEEP_ACTOR))
        except Exception as exc:  # noqa: BLE001
            logger.warning("[RETURNS] set-aside follow-up of %s not raised: %s", doc["return_id"], exc)
    return found


def stock_task_id(return_id: str) -> str:
    """The FIXED id of the blocked-restock task the sweep keeps open for a
    record (D130(2)): two sweeps raising it at one moment leave one row."""
    import hashlib

    return "TSK-RSB-" + hashlib.sha256(str(return_id).encode()).hexdigest()[:16].upper()


def _keep_stock_task_open(coll: Any, doc: Dict[str, Any], step: Dict[str, Any]) -> bool:
    """D130(2): a sweep run that could not place everything leaves its record
    with ONE open blocked-restock task. An open one stays as it is (its own
    cause and action, D129(3)); none open: the record's task is raised under
    the fixed id -- or, when that task exists closed (a manager closed it
    after the one refused close, D122(5)), it is OPENED again with a line
    saying why. Its text names the real cause: a standing block (no physical
    shop resolved, the order unreadable) its own action; a counter record
    the button that finishes it; a Shopify-refund record the re-run. Never
    raises; True when an open task stands."""
    rid = str(doc.get("return_id"))
    ref = f"return_restock_blocked:{rid}"
    try:
        from ..dependencies import get_task_repository
        from ..services.task_triggers import _ACTIVE, active_tasks

        repo = get_task_repository()
        if repo is None:
            return False
        if active_tasks(repo, ref):
            raised = True
        else:
            standing = step.get("restock_store_reason") == _RESTOCK_ROUTE_UNRESOLVED
            refund_id = doc.get("shopify_refund_id")
            raised = _raise_restock_blocked_task(
                rid, doc.get("order_id"), doc.get("store_id"), _stock_lines(doc.get("items")),
                doc.get("store_id"),
                unread=None if standing or not refund_id else "or write this order's stock records",
                historical=doc.get("historical") if isinstance(doc.get("historical"), bool) else None,
                order_number=doc.get("order_number"), refund_id=refund_id,
                counter_stopped=not standing and not refund_id, in_panel=bool(doc.get("recovered")),
                task_id=stock_task_id(rid))
            tasks = getattr(repo, "collection", None)
            if not raised and tasks is not None:
                now = utc_now_naive()
                tasks.update_one(
                    {"task_id": stock_task_id(rid), "status": {"$nin": sorted(_ACTIVE)}},
                    {"$set": {"status": "OPEN", "updated_at": now},
                     "$push": {"history": {"status": "OPEN", "timestamp": now, "by": "system",
                                           "notes": "Opened again: the hourly stock step still could not "
                                                    "put these units back."}}})
                raised = bool(active_tasks(repo, ref))
        if raised and "stock_pending" in doc:
            coll.update_one({"return_id": rid}, {"$set": {"stock_task_raised": True}})
        return raised
    except Exception as exc:  # noqa: BLE001
        logger.warning("[RETURNS] blocked-restock task of %s not kept open: %s", rid, exc)
        return False


def _task_return_hold_stuck(order: Dict[str, Any], rid: str, hold: Dict[str, Any],
                            line: Optional[Dict[str, Any]]) -> None:
    try:
        from ..dependencies import get_task_repository
        from ..services.task_triggers import create_system_task

        create_system_task(
            get_task_repository(),
            title=f"Return {rid} on bill {order.get('order_number') or order.get('order_id')} never finished",
            description=(
                f"Return {rid} (Rs {float(hold.get('amount') or 0):.2f}) stopped part way: "
                + ("its store credit never landed (void). " if line is not None else "no store credit was written. ")
                + "The bill takes no new return until it is finished. Do this: Returns > Needs completing "
                f"({rid}) - say whether anything was paid. Nothing is released by itself (its units may "
                "already be back on the shelf)."
            ),
            priority="P1",
            category="Accounts",
            store_id=hold.get("store_id") or order.get("store_id"),
            dedupe_ref=f"return_hold_stuck:{rid}",
            extra={"link": f"/returns?panel=needs-completing&return={rid}",
                   "payload": {"order_id": order.get("order_id"), "return_id": rid}},
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("[RETURNS] stuck-hold task not raised for %s: %s", rid, exc)


def _task_door_hold_stuck(order: Dict[str, Any], key: str, hold: Dict[str, Any]) -> None:
    try:
        from ..dependencies import get_task_repository
        from ..services.task_triggers import create_system_task

        bill = order.get("order_number") or order.get("order_id")
        # A finished door never gets here (its record counts it, D85): this one
        # stopped part way before its record was written.
        if key.startswith(CREDIT_NOTE_HOLD_PREFIX):
            todo = ("a SUPERADMIN presses the SAME correction again (Orders > this bill > Edit order): it finishes the "
                    "credit note, or clears the lock if nothing was written. Never issue it in another way.")
        else:
            todo = ("press Refund advance on this order again: it finishes the refund, or frees the bill if "
                    "nothing was written. Never refund the advance in another way.")
        create_system_task(
            get_task_repository(),
            title=f"Bill {bill}: a refund or credit note stopped part way - the bill takes no refund",
            description=(
                f"A {hold.get('door')} refund or credit note on bill {bill} (Rs {float(hold.get('amount') or 0):.2f}, "
                f"{key}) stopped after it started to write, before its record was saved. Until it is cleared, "
                f"every return, online refund and credit note of this bill is refused. Do this: {todo} "
                "Nothing is released by itself."
            ),
            priority="P1",
            category="Accounts",
            store_id=order.get("store_id"),
            dedupe_ref=f"door_hold_stuck:{order.get('order_id')}:{key}",
            extra={"payload": {"order_id": order.get("order_id"), "hold": key}},
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("[RETURNS] stuck door-hold task not raised for %s: %s", key, exc)


def _task_return_doc_missing(doc: Dict[str, Any]) -> None:
    """A counter return whose press could not confirm its record (503), was
    never pressed again, and whose record never landed (the stuck-hold sweep
    finds it): a P1 task carrying the doc, deduped per return. Fail-soft."""
    try:
        from ..dependencies import get_task_repository
        from ..services.task_triggers import create_system_task

        rid = doc.get("return_id")
        create_system_task(
            get_task_repository(),
            title=f"Return {rid}: record not saved",
            description=(
f"Return {rid} on order {doc.get('order_id')} for Rs {float(doc.get('net_refund') or 0):.2f} "
                f"(tenders: {doc.get('refund_tenders') or doc.get('refund_method') or '-'}; credit note "
                f"{doc.get('credit_note_number') or '-'}) reached its money step, but its record could not be "
                "saved and the counter was told not to pay. The bill takes no new return until it is finished. "
                f"Do this: Returns > Needs completing ({rid}) and confirm whether the cash leg was paid. "
                "Never redo the return."
            ),
            priority="P1",
            category="Accounts",
            store_id=doc.get("store_id"),
            dedupe_ref=f"return_doc_missing:{rid}",
            extra={"link": f"/returns?panel=needs-completing&return={rid}",
                   "payload": {"order_id": doc.get("order_id"), "return_id": rid,
                               "doc": {k: v for k, v in doc.items() if k != "_id"}}},
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("[RETURNS] doc-missing task not raised for %s: %s", doc.get("return_id"), exc)


def _undo_return_claims(spec: Dict[str, Any], *, note_number: Optional[str] = None, undo: bool = True,
                        store_id: Optional[str] = None, why: str = "", ref: str = "") -> bool:
    """The reconciler's give-backs for a voided counter-return credit line:
    its credit-note number written off and (``undo``: it was unconfirmed, so
    the press kept them) the units and the refund hold given back -- each
    through THE one set of marks (_give_back), so the counter, the reconciler
    and "Nothing was paid" never repeat one. True when every step is done
    (the VOID may settle)."""
    order_id, rid = spec.get("order_id"), spec.get("return_id")
    acts: Dict[str, Any] = {}
    if note_number:
        acts["number_written_off"] = lambda: _record_unused_credit_note(
            note_number, {"order_id": order_id, "store_id": store_id}, ref or rid or "", {"user_id": "system"},
            why or "credit line voided")
    if undo:
        acts["claims_released"] = lambda: _release_lines(order_id, spec.get("lines") or [])
    done = _give_back(order_id, rid, store_id, acts, finisher=False, sole_owner=False)
    if not done or not undo or not rid:
        return done
    return _give_back(order_id, rid, store_id, {"hold_released": lambda: _release_order_refund(order_id, rid)},
                      finisher=False, sole_owner=False)


def _release_lines(order_id: Optional[str], lines: List[Dict[str, Any]]) -> bool:
    """Give back every claimed line; True only when each release landed. A
    line carrying its claim's token releases BY that token (exactly once: a
    re-run of a release that landed matches nothing), on the array it was
    claimed on. No lines: the facts are missing, so nothing is known to give
    back -- never "done" (money review 17)."""
    if not lines:
        return False
    results = [_release_returnable_qty(order_id, {"item_id": ln.get("item_id"), "product_id": ln.get("product_id"),
                                                  "removed_from_bill": ln.get("removed_from_bill")},
                                       float(ln.get("qty") or 0), token=ln.get("token")) for ln in lines]
    return all(results)


# --------------------------------------------------------------------------- #
# THE one set of give-back marks for a return (money review 16). A return's
# give-backs -- its units, its credit-note number, its refund hold -- are
# done by whoever owns its failure: the counter (nothing moved), the
# reconciler (its credit line voided) or "Nothing was paid". All three claim
# each step in ONE place: the return's credit line when one exists, else its
# refund hold on the bill. A step is claimed (with its time), acted, then
# stamped done. A step claimed but never stamped is lost: its owner raises
# one P1 task (stamped <step>_tasked), the hold is kept so the return stays in
# Needs completing, and "Nothing was paid" finishes it once.
# --------------------------------------------------------------------------- #
STEP_ERROR = "error"


def _step_store(order_id: Optional[str], return_id: Optional[str]):
    """(collection, filter, field prefix, extra update) of the return's mark
    store, None when nothing can carry a mark, STEP_ERROR when unreadable."""
    if not return_id:
        return None
    ledger = _ledger_coll()
    line = {"entry_id": f"{return_id}:credit"}
    try:
        row = ledger.find_one(line) if ledger is not None else None
    except Exception as exc:  # noqa: BLE001
        logger.error("[RETURNS] credit line of %s unreadable: %s", return_id, exc)
        return STEP_ERROR
    if row is not None and row.get("type") != scl.FENCED:
        return ledger, line, "", {}
    coll = _orders_coll()
    hold = None
    if coll is not None and order_id:
        path = f"refund_holds.{return_id}"
        flt = {"order_id": order_id, path: {"$exists": True}}
        if ledger is not None:
            # Once "Nothing was paid" took the hold (D85) its marks live on its
            # fence (copied there first, _take_from_the_press): a claim here no
            # longer matches and re-resolves to the fence (_give_back).
            flt[f"{path}.{NOTHING_PAID_MARK}"] = {"$ne": True}
        hold = (coll, flt, f"{path}.", {"$inc": {"refund_holds_v": 1}})
    if row is None:
        return hold
    try:
        if hold is not None and coll.find_one(hold[1]) is not None:
            return hold
    except Exception as exc:  # noqa: BLE001
        logger.error("[RETURNS] refund hold of %s unreadable: %s", return_id, exc)
        return STEP_ERROR
    return ledger, line, "", {}


def _step_claim(store, step: str):
    """True: this call claimed the step (act). False: claimed before. None:
    no mark store. STEP_ERROR: the write's outcome is unknown."""
    if store is None or store == STEP_ERROR:
        return store
    coll, flt, pre, extra = store
    try:
        res = coll.update_one({**flt, f"{pre}{step}": {"$ne": True}},
                              {"$set": {f"{pre}{step}": True, f"{pre}{step}_at": utc_now_iso()}, **extra})
        if int(getattr(res, "modified_count", 0) or 0) == 1:
            return True
        return False if coll.find_one(flt) is not None else None
    except Exception as exc:  # noqa: BLE001
        logger.error("[RETURNS] give-back step %s not claimed: %s", step, exc)
        return STEP_ERROR


def _step_marks(store) -> Optional[Dict[str, Any]]:
    if store is None or store == STEP_ERROR:
        return None
    coll, flt, pre, _ = store
    try:
        doc = coll.find_one(flt)
    except Exception:  # noqa: BLE001
        return None
    if doc is None:
        return None
    if pre:
        return ((doc.get("refund_holds") or {}).get(pre.split(".")[1]) or {})
    return dict(doc)


def _step_done(store, step: str) -> None:
    coll, flt, pre, extra = store
    try:
        coll.update_one(flt, {"$set": {f"{pre}{step}_done": True}, **extra})
    except Exception as exc:  # noqa: BLE001 -- left claimed-not-done: a person finishes it
        logger.error("[RETURNS] give-back step %s not stamped done: %s", step, exc)


def _step_stale(at: Any, seconds: Optional[int] = None) -> bool:
    """A claim older than the reconciler's timeout (or ``seconds``): its act
    is lost, not running (an unstamped legacy claim counts as old)."""
    from datetime import timedelta

    from api.utils.event_time import parse_event_utc_naive

    from .customers import PENDING_TIMEOUT_SECONDS

    when = parse_event_utc_naive(at) if at else None
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
        seconds=PENDING_TIMEOUT_SECONDS if seconds is None else seconds)
    return when is None or when <= cutoff


def _step_lost(store, return_id, step: str, detail: Dict[str, Any], store_id: Optional[str]) -> None:
    """ONE P1 task per return and step (stamped <step>_tasked), never every
    reconciler pass."""
    if _step_claim(store, f"{step}_tasked") is False:
        return
    _task_step_lost(return_id, step, detail, store_id)


def _give_back(order_id, return_id, store_id, acts: Dict[str, Any], *, finisher: bool, sole_owner: bool) -> bool:
    """Run each give-back step (name -> act returning True on success) ONCE
    across every owner, on THE one set of marks. ``finisher`` ("Nothing was
    paid"): a step claimed but lost is finished once. ``sole_owner``: with no
    mark store at all (no credit line, no hold) the caller still acts. True
    when every step is done."""
    store = _step_store(order_id, return_id)
    all_done = True
    for step, act in acts.items():
        got = _step_claim(store, step)
        if got is None and store not in (None, STEP_ERROR):
            # The hold went (or "Nothing was paid" took it) since the store was
            # read: its marks are on the fence now, if there is one (D85).
            store = _step_store(order_id, return_id)
            got = _step_claim(store, step)
        if got is None:
            if not sole_owner:
                continue  # no line and no hold: whoever released the hold finished it
            if not act():
                _task_step_lost(return_id, step, {"order_id": order_id}, store_id)
                all_done = False
            continue
        if got is False:
            marks = _step_marks(store)
            if marks is None:
                all_done = False  # unreadable: unknown -- never acted on a guess; the next pass retries
                continue
            if marks.get(f"{step}_done"):
                continue
            if not _step_stale(marks.get(f"{step}_at")):
                all_done = False  # another pass is still acting
                continue
            if not (finisher and _step_claim(store, f"{step}_finish") is True):
                _step_lost(store, return_id, step, {"order_id": order_id}, store_id)
                all_done = False
                continue
            got = True
        if got is True and act():
            _step_done(store, step)
            continue
        # The act failed after its claim, or the claim's outcome is unknown.
        _step_lost(store, return_id, step, {"order_id": order_id}, store_id)
        all_done = False
    return all_done


def _issue_store_credit(
    customer_id: str,
    amount: float,
    reason: str,
    ref: str,
    current_user: dict,
    gross: Optional[float] = None,
    restocking_fee: Optional[float] = None,
    taxable: Optional[float] = None,
    tax: Optional[float] = None,
    gst_rate: Optional[float] = None,
    by_rate: Optional[Dict[str, Any]] = None,
    bump_balance: bool = True,
    interstate: Optional[bool] = None,
    store_id: Optional[str] = None,
    order_id: Optional[str] = None,
    note_number: Optional[str] = None,
    balance_delta: Optional[float] = None,
    settlement: Optional[str] = None,
    entry_id: Optional[str] = None,
    undo_on_void: Optional[Dict[str, Any]] = None,
    credit_note: bool = True,
    outcome: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Append an ISSUED credit-note ledger entry (the GSTR-1 CDNR source) and,
    by default, bump the customer's running store-credit balance.

    ``note_number``: the credit note's Rule 53 number (owner 2026-10-18), the
    one GSTR-1 files -- the caller's when it already numbered the note (a
    return numbers itself once, whatever the refund tender), else the next in
    the booked store's credit-note series (next_document_number "C", e.g.
    BOK02/C2627/0001). A refused number is a refused note (None): never one
    filed without a legal number.

    ``order_id``: the order the note reverses, stamped on the row by every
    door that knows it. A door whose note has no returns doc (no RET- ref)
    relies on it: the GST returns find its parent there
    (reports.gst_itc._ledger_row_return_doc; a RET- ref's doc still wins). The
    Shopify refund rule ties a credit whose return doc is not written yet to
    its order by it (shopify_refund._given_back_elsewhere).

    Store attribution (`store_id`): the credit note must be booked under the
    SAME store -- hence the same GSTIN -- the parent invoice was filed under,
    so pass the ORDER's store. Defaulting to the cashier's active store booked
    an online-order refund taken at a counter (and any HQ-processed return)
    under the WRONG GSTIN, and because the return doc carries the order's
    store while the ledger row carried the cashier's, the two GST report legs
    could not dedup them: one refund reversed output tax under TWO GSTINs.

    Reuses services.store_credit_ledger.make_entry and the same persistence
    shape as customers.py. `amount` is the NET credit issued; when a credit
    note carries a restocking fee, `gross` + `restocking_fee` are stamped on
    the persisted ledger row so the GST-inclusive gross, the fee, and the net
    are all auditable from the ledger alone.

    GST stamp (`taxable` / `tax` / `gst_rate`): the REAL output-tax reversal
    backed out of the gross. A fee-less credit note has gross == net, so the
    legacy reports.py gross-minus-net derivation would report tax 0; stamping
    the explicit split lets the GSTR-1 CDNR report the true reversal.

    Settlement mode (`bump_balance`): a Shopify CARD/gateway refund already put
    the money back on the customer's card, so IMS must NOT also mint POS-
    redeemable store credit (a double benefit). `bump_balance=False` writes the
    CDNR ledger row (type ISSUED, so the GST reversal still flows into GSTR-1)
    but with a ZERO delta and leaves customer.store_credit untouched.
    ``balance_delta``: the redeemable part when it is LESS than the note (a
    Shopify refund on an order only partly paid, or never paid: 0) -- the row
    still reverses the whole `amount` for GST, the balance moves by this only.
    ``settlement`` labels why (EXTERNAL / NOT_COLLECTED / ALREADY_RETURNED /
    PARTIAL); default EXTERNAL at zero, PARTIAL above.

    ``entry_id``: a fixed id for the line (a counter return's
    '<return id>:credit'), so a re-press resumes it. ``undo_on_void``: the
    return's unit claims and hold, given back if the reconciler voids an
    unconfirmed line. ``credit_note=False`` (a credit past the section 34
    window): money given back as ADJUSTED store credit, no credit note, no
    number. Raises CreditNotConfirmed when the balance move is UNCLEAR.

    ``outcome`` (a dict the caller passes): ``not_written`` is set when the
    credit was refused before any ledger row carrying the note's number was
    written -- the caller then writes a number it took off, without reading
    the ledger again. A row another press wrote (two presses on one fixed
    id) comes back AS STORED, with ``resumed``; a number this press took that
    the row does not carry is written off here.

    Fail-LOUD on persistence: returns None (never raises) when the DB is absent
    OR the ledger insert fails, so `credit_note_issued` can never read True
    without a real credit_note_ledger row behind it (BUG: a swallowed insert
    used to leave the return marked COMPLETED with no ledger entry).
    """
    outcome = outcome if outcome is not None else {}
    outcome["not_written"] = True  # until a row is written
    if not customer_id or amount <= 0:
        return None

    repo = get_customer_repository()
    customer_doc = None
    if repo is not None:
        try:
            customer_doc = repo.find_by_id(customer_id)
        except Exception:  # noqa: BLE001
            customer_doc = None

    # THE balance rule (customers._current_credit_balance: the customer's
    # store_credit field is authoritative), not a second, ledger-first copy.
    from .customers import (
        NOT_WRITTEN,
        PENDING,
        POSTED,
        REFUSED,
        RESUMED,
        UNCLEAR,
        _current_credit_balance,
        post_ledger_credit,
        store_credit_balance_unready,
    )

    balance = _current_credit_balance(customer_id, customer_doc)
    try:
        entry = scl.make_entry(
            customer_id=customer_id,
            entry_type=scl.ISSUED if credit_note else scl.ADJUSTED,
            amount=amount,
            current_balance=balance,
            reason=reason,
            ref=ref,
            store_id=store_id or current_user.get("active_store_id"),
            user_id=current_user.get("user_id"),
        )
    except ValueError as exc:
        logger.warning("[RETURNS] credit entry rejected: %s", exc)
        return None
    if entry_id:
        entry["entry_id"] = entry_id
    if undo_on_void:
        entry["undo_on_void"] = undo_on_void

    # Stamp the gross / fee / net trail onto the ledger row for the credit note.
    if gross is not None:
        entry["gross_refund"] = round(float(gross), 2)
    if restocking_fee is not None:
        entry["restocking_fee"] = round(float(restocking_fee), 2)
    entry["net_refund"] = round(float(amount), 2)
    # Explicit GST split (real output-tax reversal) so GSTR-1 CDNR reports the
    # true tax instead of deriving 0 from a fee-less gross==net row.
    if taxable is not None:
        entry["taxable"] = round(float(taxable), 2)
    if tax is not None:
        entry["tax"] = round(float(tax), 2)
    if gst_rate is not None:
        entry["gst_rate"] = round(float(gst_rate), 2)
    # A note with no returns doc behind it (the SUPERADMIN correction): its
    # own per-rate split, {"5": {taxable, tax}}, which GSTR-1 files it by.
    if by_rate:
        entry["by_rate"] = by_rate
    # GSTR-1 CDNR head consistency: the credit note must reverse under the SAME
    # CGST/SGST-vs-IGST head its parent invoice filed under. Online parent
    # orders persist an `interstate` flag (stamped at ingest from the delivery
    # address); stamping it here lets the CDNR builder prefer it over the
    # customers.state heuristic. Bool-gated: POS parents don't carry the flag
    # and keep the legacy state-compare fallback.
    if isinstance(interstate, bool):
        entry["interstate"] = interstate
    if order_id:
        entry["order_id"] = order_id

    # Externally-settled (card/gateway refund): record the CDNR row but do NOT
    # add redeemable balance -> zero the delta, hold the balance, mark it.
    if not bump_balance:
        balance_delta = 0.0
    if balance_delta is not None and round(max(0.0, float(balance_delta)), 2) < entry["delta"]:
        entry["delta"] = round(max(0.0, float(balance_delta)), 2)
        entry["balance_after"] = round(float(balance) + entry["delta"], 2)
        entry["settlement"] = settlement or ("EXTERNAL" if entry["delta"] == 0 else "PARTIAL")

    coll = _ledger_coll()
    if coll is None:
        # No ledger to persist to -> we cannot honestly claim a credit note was
        # issued. Fail loud (return None) rather than hand back a phantom entry.
        logger.warning("[RETURNS] credit ledger unavailable; credit note not issued")
        return None
    moves = entry["delta"] > 0 and repo is not None
    # Refusals come BEFORE a number is taken: a walk-in / unknown customer has
    # no balance to carry the credit, and an un-backfilled one is the script's.
    if moves and customer_doc is None:
        logger.error("[RETURNS] %s has no customer record; credit note not issued", customer_id)
        return None
    if moves and store_credit_balance_unready(repo, customer_id):
        logger.error("[RETURNS] %s: store-credit balance not set up (backfill not run); credit note not issued",
                     customer_id)
        return None
    # The same credit pressed again (the Shopify re-drive of one return keeps
    # its ref): finish the row an earlier attempt wrote, never a second one.
    if ref:
        try:
            prior = coll.find_one({"ref": ref, "customer_id": customer_id,
                                   "type": {"$in": [PENDING, entry["type"]]}})
        except Exception as exc:  # noqa: BLE001 -- nothing written: a clean refusal
            logger.error("[RETURNS] earlier credit for %s unreadable: %s", ref, exc)
            return None
        if prior is not None:
            outcome["not_written"] = False
            prior = dict(prior)
            prior.pop("_id", None)
            if prior.get("type") == entry["type"]:
                return prior
            if not credit_note and prior.get("final_type") == scl.ISSUED:
                # Past the section 34 window now: it finishes as money given,
                # not a credit note -- its number is written off. Only when
                # THIS write converted it; else the row's real state decides.
                try:
                    res = coll.update_one({"entry_id": prior["entry_id"], "type": PENDING, "final_type": scl.ISSUED},
                                          {"$set": {"final_type": scl.ADJUSTED},
                                           "$unset": {"note_number": "", "taxable": "", "tax": "", "gst_rate": "", "by_rate": ""}})
                    converted = int(getattr(res, "matched_count", getattr(res, "modified_count", 0)) or 0) == 1
                except Exception as exc:  # noqa: BLE001
                    logger.error("[RETURNS] in-flight credit %s not converted: %s", prior["entry_id"], exc)
                    converted = False
                if converted:
                    if prior.get("note_number"):
                        _record_unused_credit_note(prior["note_number"], {"order_id": order_id, "store_id": store_id},
                                                   ref, current_user, "past the section 34 window")
                    prior.update(final_type=scl.ADJUSTED)
                    for k in ("note_number", "taxable", "tax", "gst_rate", "by_rate"):
                        prior.pop(k, None)
                else:
                    try:
                        now_row = coll.find_one({"entry_id": prior["entry_id"]})
                    except Exception:  # noqa: BLE001
                        raise CreditNotConfirmed(prior["entry_id"])
                    if now_row is None:
                        raise CreditNotConfirmed(prior["entry_id"])
                    prior = dict(now_row)
                    prior.pop("_id", None)
                    if prior.get("type") not in (PENDING, "VOID"):
                        return prior if prior.get("applied") is not False else None
            status = post_ledger_credit(repo, prior, ledger=coll)
            prior.pop(NOT_WRITTEN, None)
            prior.pop(RESUMED, None)
            if status == UNCLEAR:
                raise CreditNotConfirmed(prior["entry_id"])
            return {**prior, "type": entry["type"], "applied": True} if status == POSTED else None
    if not credit_note:
        note_number = None
        for k in ("taxable", "tax", "gst_rate", "by_rate", "interstate"):
            entry.pop(k, None)
    elif not note_number:
        try:
            note_number = next_document_number(_get_db(), entry.get("store_id"), "C")
        except InvoiceNumberError as exc:
            logger.warning("[RETURNS] credit note not numbered, not issued: %s", exc)
            return None
    if note_number:
        entry["note_number"] = note_number
    if moves:
        # THE posting door (customers.post_ledger_credit): ISSUING until the
        # balance carries it -- GSTR files only ISSUED -- then ISSUED; a refused
        # move VOIDs the row and writes its number off; an unclear one is left
        # for the reconciler. Fail LOUD: the caller refuses the return.
        status = post_ledger_credit(repo, entry, ledger=coll)
        outcome["not_written"] = bool(entry.pop(NOT_WRITTEN, False))
        resumed = bool(entry.pop(RESUMED, False))
        stored = None
        if resumed:
            # Another press wrote this line: it carries its OWN number, so the
            # one this press took is on no row -- written off here, whatever
            # the outcome (the caller must not write it off again).
            try:
                stored = coll.find_one({"entry_id": entry["entry_id"]})
            except Exception:  # noqa: BLE001
                stored = None
            if status == REFUSED and (stored or {}).get("type") == scl.FENCED:
                # "Nothing was paid" took this line (D85): nothing was written;
                # the caller refuses, and its number is given back through the
                # return's one set of give-back marks (never twice).
                outcome["fenced"] = True
                return None
            if note_number and (stored is None or stored.get("note_number") != note_number):
                _record_unused_credit_note(note_number, {"order_id": order_id, "store_id": entry.get("store_id")},
                                           ref, current_user, "another press issued this credit note")
                outcome["not_written"] = False
        if status == UNCLEAR:
            raise CreditNotConfirmed(entry["entry_id"])
        if status != POSTED:
            logger.error("[RETURNS] credit row %s: the balance did not move; not issued", entry.get("entry_id"))
            return None
        entry["applied"] = True
        if resumed:
            if stored is None:
                # It posted, but the row cannot be read back: no number is
                # claimed (this press's own was written off above).
                return {**entry, "note_number": None, "resumed": True}
            stored = dict(stored)
            stored.pop("_id", None)
            return {**stored, "applied": True, "resumed": True}
    else:
        # A line that moves no balance (all paid in points, settled outside)
        # is written on its own id too -- the key "Nothing was paid" fences
        # (_take_from_the_press, D85): only one of the two can ever land.
        try:
            coll.insert_one({**entry, "_id": entry["entry_id"]})
        except Exception as exc:  # noqa: BLE001 -- the fence, another press's line, a lost ack, or a failure
            try:
                stored = coll.find_one({"entry_id": entry["entry_id"]})
            except Exception as read_exc:  # noqa: BLE001 -- D92(3): UNKNOWN, never "not written"
                # The insert may have landed: the caller keeps its claims and
                # the number (the line may carry it) and answers 503.
                logger.error("[RETURNS] credit line %s: insert failed (%s) and its read-back failed (%s)",
                             entry["entry_id"], exc, read_exc)
                outcome["not_written"] = False
                raise CreditNotConfirmed(entry["entry_id"], moves_balance=False) from read_exc
            kind = (stored or {}).get("type")
            if kind == scl.FENCED:
                outcome["fenced"] = True
                return None
            if kind != entry["type"]:
                logger.warning("[RETURNS] credit ledger insert failed: %s", exc)
                return None
            # The line is there (this press's, its acknowledgement lost, or
            # another press's): never "not issued" -- the caller keeps its
            # claims and the line settles as a stalled press's would.
            outcome["not_written"] = False
            if note_number and stored.get("note_number") != note_number:
                _record_unused_credit_note(note_number, {"order_id": order_id, "store_id": entry.get("store_id")},
                                           ref, current_user, "another press issued this credit note")
            raise CreditNotConfirmed(entry["entry_id"], moves_balance=False)
        outcome["not_written"] = False
    entry.pop("_id", None)
    return entry


def _order_line_units(
    order: Optional[Dict[str, Any]],
) -> Tuple[Dict[str, str], set]:
    """({item_id: stock_id}, every stock_id) for the order lines that name a
    unit -- the till records the scanned unit on its line."""
    by_item: Dict[str, str] = {}
    named: set = set()
    for line in (order or {}).get("items") or []:
        if isinstance(line, dict) and line.get("stock_id"):
            named.add(str(line["stock_id"]))
            iid = line.get("item_id") or line.get("id")
            if iid:
                by_item[str(iid)] = str(line["stock_id"])
    return by_item, named


def _line_unit_first(
    candidates: List[Dict[str, Any]], own_stock_id: Optional[str], named_ids: set
) -> List[Dict[str, Any]]:
    """The SOLD units a returned line may match, best first: the unit the line
    itself names, then units no line names, then units ANOTHER line names (that
    frame is still with the customer). Stable, so the old order breaks ties --
    the same rule orders/release.py keeps when a line is removed."""

    def rank(unit: Dict[str, Any]) -> int:
        sid = str(unit.get("stock_id") or unit.get("_id") or "")
        if own_stock_id and sid == str(own_stock_id):
            return 0
        return 2 if sid in named_ids else 1

    return sorted(candidates, key=rank)


def _with_removed_lines(order: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The order with the goods an edit took off the bill (`removed_lines`)
    after its billed lines, so a removed line's own unit and product are
    found too (decision D43; the counter return door reads them the same way)."""
    if not order or not order.get("removed_lines"):
        return order
    return {**order, "items": [*(order.get("items") or []), *(order.get("removed_lines") or [])]}


class _SlotTaken(Exception):
    """The return slot a write carried is already held (decision D45a): a
    concurrent attempt of this return moved this piece. `holder` is its unit."""

    def __init__(self, holder: Dict[str, Any]):
        super().__init__(str(holder.get("stock_id") or holder.get("_id")))
        self.holder = holder


class _ClaimLost(Exception):
    """D79: this Retry stock step's claim expired and another retry took the
    return over. It writes no further unit (_check_restock_fence)."""


# D79 (#1413 round 1, P1-A): the Retry stock step's claim renewal, set by
# _retry_claimed for as long as it moves stock; unset everywhere else (the
# press and the Shopify doors hold no restock claim). A context variable so
# the one rule reaches every unit write of the retry -- the put-back, the
# mint, the set-aside -- without a parameter through each helper.
_RESTOCK_FENCE: contextvars.ContextVar = contextvars.ContextVar("restock_fence", default=None)


def _check_restock_fence() -> None:
    """Right before a claimed retry writes a unit: its claim must still be its
    own, and is renewed (no taker can start for another full claim period).
    Raises _ClaimLost when it was taken over: the stale retry stops."""
    fence = _RESTOCK_FENCE.get()
    if fence is not None:
        fence()


def _credit_landed(row: Dict[str, Any], result: Dict[str, Any], landed_stores: List[str],
                   holder: Dict[str, Any], return_id: str) -> None:
    """A piece whose slot another attempt already filled (_SlotTaken): it is
    back, on the holder's record -- counted, never moved again, its audit row
    the other attempt's."""
    store = holder.get("store_id")
    for stores in (landed_stores, row["store_ids"]):
        if store and store not in stores:
            stores.append(store)
    minted = holder.get("source_type") == "RETURN" and holder.get("source_id") == return_id
    row["minted" if minted else "reactivated"] += 1
    row["quantity"] += 1
    result["restock_stock_ids"].append(str(holder.get("stock_id") or holder.get("_id")))


def _slot_holder(stock_repo: Any, slot: Optional[str]) -> Optional[Dict[str, Any]]:
    """The unit holding return slot `slot`, or None: the one it is on now, or
    the one that keeps it in its history (`return_slots`) after a later return
    of that unit wrote its own."""
    coll = getattr(stock_repo, "collection", None)
    if not slot or coll is None:
        return None
    return coll.find_one({"$or": [{"return_slot": slot}, {"return_slots": slot}]})


def _slots_of(unit: Dict[str, Any], return_id: str, kind: Optional[str] = None) -> List[str]:
    """Every return slot of `return_id` (of `kind`: "back" / "aside") this
    unit carries or EVER carried: `return_slots` keeps them all, also after
    the unit was sold again and a later return wrote its own."""
    pre = f"{return_id}|{kind}|" if kind else f"{return_id}|"
    return [s for s in dict.fromkeys([unit.get("return_slot"), *(unit.get("return_slots") or [])])
            if isinstance(s, str) and s.startswith(pre)]


def _own_moved_units(stock_repo: Any, return_id: str, ids: Optional[set] = None) -> List[Dict[str, Any]]:
    """The units THIS return moved: stamped by its flip (`returned_by_return_id`)
    or its mint (`source_id`), or carrying one of its return slots in their
    history (`return_slots`) -- a unit it put back that was sold again and
    returned by ANOTHER return answers to that one now, and is still a unit
    this return moved (its slot stays used). `ids` keeps only those, by
    str(stock_id or _id): a legacy unit has only a BSON _id. RAISES when
    they cannot be read."""
    rows = [*_find_stock(stock_repo, {"returned_by_return_id": return_id}),
            *_find_stock(stock_repo, {"source_type": "RETURN", "source_id": return_id})]
    coll = getattr(stock_repo, "collection", None)
    if coll is not None:
        # An anchored prefix on the indexed slot history (uniq_stock_unit_return_slots).
        rows += [u for u in coll.find({"return_slots": {"$regex": "^" + re.escape(f"{return_id}|")}})
                 if _slots_of(u, return_id)]
    seen: Dict[str, Dict[str, Any]] = {}
    for u in rows:
        seen.setdefault(str(u.get("stock_id") or u.get("_id")), u)
    return [u for sid, u in seen.items() if ids is None or sid in ids]


def _return_slot_keys(stock_repo: Any, return_id: str, kind: str,
                      units: List[Dict[str, Any]], moved_ids: Optional[set],
                      forced: Optional[Dict[str, List[str]]] = None,
                      reserved: Optional[set] = None) -> List[str]:
    """One key per unit still to move: "<return>|<kind>|<product>|<n>", the
    lowest n the return's units do not hold yet (decision D45a). Every put-back
    or set-aside carries its key in `return_slot`, unique in the database
    (uniq_stock_unit_return_slot), so one piece can never become two stock
    records: two live retries of a return read the same pieces still out and
    pick the same keys, and the second write of a key fails instead of
    flipping a second unit or minting a second record.

    Pieces of one product in one return are interchangeable and credited per
    product (_units_still_out), so n counts per product, not per line. The
    keys held are every slot of this return its units carry or ever carried
    (_slots_of: a unit sold again and returned by another return keeps this
    return's key used), read from `moved_ids` -- the units the retry already
    counted as moved, the same snapshot its pieces-still-out came from (a
    unit that landed after it is not in it, and its key is the one this
    retry picks too). The press passes an empty snapshot: nothing of a fresh
    return moved before it, and a unit a concurrent Retry stock step of its
    rebuilt record put back is exactly the slot the press must collide on.
    With no snapshot (None, the Shopify doors, serialised per line by their
    booking) they are read from every unit this return moved.

    `forced` {product id: keys}: the keys a stock step that STOPPED had
    chosen for pieces it never landed (shopify_refund.settle_bookings). The
    pieces of that product take them first -- the SAME slots, so a write of
    the stopped worker that lands late hits a used slot -- and no other
    piece ever takes one. `reserved`: slots another run of a Shopify refund
    still names in its booking (it may be about to fill them): never taken
    here, so two different pieces of one product never share a slot (a
    piece credited on another's unit is a piece left SOLD). RAISES when the
    stock cannot be read."""
    held = {s for u in _own_moved_units(stock_repo, return_id, moved_ids) for s in _slots_of(u, return_id)}
    todo = {pid: list(keys) for pid, keys in (forced or {}).items()}
    reserved = {k for keys in todo.values() for k in keys} | set(reserved or ())
    keys: List[str] = []
    for u in units:
        mine = todo.get(str(u.get("product_id"))) or []
        if mine:
            key = mine.pop(0)
        else:
            n = 0
            while (key := f"{return_id}|{kind}|{u.get('product_id')}|{n}") in held or key in reserved:
                n += 1
        held.add(key)
        keys.append(key)
    return keys


def _reactivate_original_unit(
    stock_repo: Any,
    product_id: str,
    store_id: Optional[str],
    order_id: Optional[str],
    used_ids: set,
    own_stock_id: Optional[str] = None,
    named_ids: Optional[set] = None,
    set_aside: Optional[Dict[str, Any]] = None,
    return_id: Optional[str] = None,
    slot: Optional[str] = None,
) -> Optional[str]:
    """Find the original serialized unit sold for this product and flip it back
    to AVAILABLE. Returns its stock_id, or None when no candidate is found.
    ``set_aside`` (F21-3, a DAMAGED return) is merged over the flip instead:
    the unit comes back QUARANTINED, off sale, never left SOLD.

    ONLY a unit for (product_id, store_id) tied to THIS order_id with status
    SOLD -- the unit this bill sold. ``own_stock_id`` (the unit the returned
    order line names) comes first and units ``named_ids`` holds for other
    lines come last (_line_unit_first).

    Never "some SOLD unit of this product at this shop" (decision D5,
    2026-11-11; it was the counter's stand-in for a lost row, and already
    barred on an online order): that unit is another customer's -- a frame on
    somebody's face flipped to AVAILABLE, their sale lineage erased. With no
    unit of its own the caller mints, the honest record for goods whose
    original row is untraceable, and the return says a new label is needed
    (_new_label_note).

    IMPORTANT: only status=="SOLD" units are eligible. Earlier code used
    `$ne: AVAILABLE`, which would happily resurrect DAMAGED / SCRAPPED /
    TRANSFERRED / RETURNED units back onto the sellable shelf. Returns are
    strictly an "undo" of a sale - other statuses must stay where they are.

    A unit already reactivated earlier in this same return (`used_ids`) is
    skipped so two returned units never collapse onto one stock row.

    A stock read or a reactivate write that FAILED raises: None means "no
    unit to reactivate" and the caller mints, so a failure read as None
    minted a phantom AVAILABLE unit beside the one still SOLD. The write is
    itself filtered on SOLD and read back on an error (_flip_sold_unit).

    Decision D43 (the Retry stock step): a unit ANOTHER line of the bill
    names is never flipped -- that frame is still with the customer. The
    flip stamps `returned_by_return_id`, so a retry reads what THIS return
    already moved from the stock itself (_units_moved_by_return) and never
    asks for that piece again (_units_still_out). A line whose own unit an
    EARLIER return took back (a quantity-2 line naming one scanned unit)
    takes the bill's next SOLD unit, as before.

    `slot` (_return_slot_keys, decision D45a) is written with the flip; a
    flip refused because another unit already holds it raises _SlotTaken:
    a concurrent attempt of this return moved this piece, never a second unit.

    The flip is fenced on the unit's OWNERSHIP as it was read (#1413 round 1,
    P1-A, D79): it lands only while the unit is still SOLD on THIS bill. A
    retry that stalled after reading its candidate, while its taker put the
    piece back and a new customer bought and paid for it, must never unsell
    that new bill -- the unit is SOLD again, but on the new order. A claimed
    retry also checks its claim right before each write (_check_restock_fence).
    """
    if stock_repo is None or not product_id:
        return None

    candidates: List[Dict[str, Any]] = []
    base = {"product_id": product_id}
    if store_id:
        base["store_id"] = store_id
    sold_only = {"status": "SOLD"}

    if order_id:
        q = dict(base)
        q["order_id"] = order_id
        q.update(sold_only)
        candidates = _find_stock(stock_repo, q)

    own = str(own_stock_id) if own_stock_id else ""
    failed = False
    for unit in _line_unit_first(candidates, own_stock_id, named_ids or set()):
        sid = unit.get("stock_id") or unit.get("_id")
        if not sid or sid in used_ids:
            continue
        if str(sid) in (named_ids or set()) and str(sid) != own:
            continue  # another line's piece: still with the customer (D43)
        # P1-C CLEAN RESALE LINEAGE: the unit is going BACK on the sellable
        # shelf, so it must NOT keep the attribution of the sale it was returned
        # from. Strip the stale order_id / sold_at / sold_to_customer_id (else an
        # AVAILABLE unit still "answers to" the refunded order, and reconciliation
        # / warranty-by-serial / per-order unit counts read it as belonging to a
        # sale it no longer does). We stamp returned_from_order_id (a forward
        # audit link to the reversed sale) + prior_sold_order_id (the prior value)
        # so the history is preserved; a later sale (claim_one_available) then
        # stamps the NEW order_id onto a clean unit.
        prior_order_id = unit.get("order_id") or order_id
        _check_restock_fence()
        try:
            ok = _flip_sold_unit(
                stock_repo,
                sid,
                {
                    "status": "AVAILABLE",
                    "returned_at": utc_now_iso(),
                    "reserved_at": None,
                    # Clear the stale sale attribution.
                    "order_id": None,
                    "sold_at": None,
                    "sold_to_customer_id": None,
                    # Preserve the lineage for audit / reconciliation.
                    "returned_from_order_id": prior_order_id,
                    "prior_sold_order_id": prior_order_id,
                    # Which return moved it, written with the flip (D43).
                    **({"returned_by_return_id": return_id} if return_id else {}),
                    # An earlier return's set-aside reason (kept by the lift,
                    # the unit resold) never makes THIS put-back read as a
                    # set-aside (_units_moved_by_return); a set-aside writes its own.
                    "quarantine_reason": None,
                    **({"return_slot": slot} if slot else {}),
                    **(set_aside or {}),
                },
                id_field="stock_id" if unit.get("stock_id") else "_id",
                # Still sold on THIS bill (P1-A): never a resold unit.
                expect={"order_id": unit.get("order_id")},
            )
        except Exception as exc:  # noqa: BLE001
            holder = _slot_holder(stock_repo, slot) if type(exc).__name__ == "DuplicateKeyError" else None
            if holder:
                raise _SlotTaken(holder) from exc
            logger.warning("[RETURNS] stock reactivate failed: %s", exc)
            failed = True
            continue
        if ok:
            used_ids.add(sid)
            _unsell(stock_repo, sid)
            return str(sid)
        # No longer SOLD: another return flipped it first -- try the next one.
    if failed:
        raise RuntimeError("stock reactivate failed: the SOLD unit stays SOLD")
    # No SOLD unit left for it: if its slot is held, another attempt of this
    # return put this very piece back (its flip landed between this one's
    # read and its write) -- credited, never "never claimed" with its
    # booking taken back (a unit back that the order line reads as still out).
    holder = _slot_holder(stock_repo, slot) if slot else None
    if holder:
        raise _SlotTaken(holder)
    return None


def _unsell(stock_repo: Any, sid: Any) -> None:
    """S4: a returned piece a supplier bill trued up while it was sold comes
    back at what was paid, its variance reversed (product_cost.unsell, as the
    release door). Fail-soft: the restock stands; the log names what was not
    re-costed."""
    db = getattr(getattr(stock_repo, "collection", None), "database", None)
    if db is None:
        return
    try:
        from api.services import product_cost

        product_cost.unsell(db, [str(sid)], utc_now_iso())
    except Exception:  # noqa: BLE001
        logger.error("[RETURNS] %s restocked, its cost NOT re-averaged (product_cost.unsell)", sid, exc_info=True)


def _flip_sold_unit(
    stock_repo: Any, sid: Any, fields: Dict[str, Any], *, id_field: str = "stock_id",
    expect: Optional[Dict[str, Any]] = None,
) -> bool:
    """Flip unit `sid` back to AVAILABLE only while it is still SOLD (a write
    filtered on status SOLD): True flipped, False no longer SOLD (another
    return took it first). RAISES when the write failed. A write that raised
    is read back: committed with its reply lost, it is this flip -- counted
    as not landed, the retry found no SOLD unit and minted a second one. A
    fake repository without a collection keeps its update (False: failed).

    `expect`: the fields the unit must still carry (its order, P1-A), in the
    same filter, so a unit resold since it was read is never touched. A
    `return_slot` is also added to the unit's `return_slots`, which keeps it
    for good (uniq_stock_unit_return_slots): a later return of the unit that
    writes its own slot never frees this one for a second record."""
    coll = getattr(stock_repo, "collection", None)
    if coll is None:
        if not stock_repo.update(sid, fields):
            raise RuntimeError("stock reactivate failed: the SOLD unit stays SOLD")
        return True
    try:
        update: Dict[str, Any] = {"$set": {**fields, "updated_at": utc_now_naive()}}
        if fields.get("return_slot"):
            update["$addToSet"] = {"return_slots": fields["return_slot"]}
        return coll.update_one({**(expect or {}), id_field: sid, "status": "SOLD"},
                               update).matched_count > 0
    except Exception:  # noqa: BLE001
        # ponytail: a read-back that also fails leaves it open (a second unit
        # is possible only on two misses in a row).
        if (coll.find_one({id_field: sid}) or {}).get("returned_at") == fields["returned_at"]:
            return True
        raise


def _find_stock(stock_repo: Any, query: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Stock rows matching `query`; RAISES when they cannot be read. Through
    the repository's collection when it has one: the real repository's
    find_many swallows a read error into [] -- "no SOLD unit", so a restock
    minted a phantom beside the unit still SOLD (a fake repository without
    one keeps find_many)."""
    coll = getattr(stock_repo, "collection", None)
    if coll is None:
        return stock_repo.find_many(query) or []
    # These rows stay inside the restock engine. Preserve the exact BSON _id
    # for legacy units without stock_id; stringifying it makes the guarded
    # write miss the existing SOLD row and can mint a second unit.
    return list(coll.find(query))


def _audit_stock_transition(
    stock_id: str,
    prior_status: Optional[str],
    new_status: str,
    return_id: str,
    store_id: Optional[str],
    user_id: Optional[str],
) -> None:
    """Cheap insert into the stock_audit collection on every unit status flip
    driven by a return. Async-fail-soft: any error logged + swallowed so the
    restock flow can never break on the audit-row insert.

    The audit row is the only place we can answer "which unit moved when, and
    why" after the fact - the stock_units doc itself only holds the LATEST
    status. Three transitions are emitted from the returns flow:
      * status: SOLD     -> AVAILABLE   (reactivate original sold unit)
      * status: <absent> -> AVAILABLE   (mint a fresh unit from a return)
      * status: RESERVED -> AVAILABLE   (not currently driven from here, but
                                         the shape supports it).
    """
    if not stock_id:
        return
    try:
        from ..dependencies import get_db

        db = get_db()
        if db is None or not getattr(db, "is_connected", False):
            return
        coll = db.db.get_collection("stock_audit")
        if coll is None:
            return
        coll.insert_one(
            {
                "stock_id": str(stock_id),
                "prior_status": prior_status,
                "new_status": new_status,
                "source": "RETURN_RESTOCK",
                "return_id": return_id,
                "store_id": store_id,
                "by_user": user_id,
                "at": utc_now_iso(),
            }
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("[RETURNS] stock_audit insert skipped: %s", exc)


# ---------------------------------------------------------------------------
# F9 (returns half) -- a returned unit NEVER lands on a pooled, stockless
# ONLINE store.
# ---------------------------------------------------------------------------
# The refund's store is DERIVED FROM THE ORDER (see the IDOR guard in
# create_return). Since multi-location PR 5 a live online order's `store_id` IS
# its physical shipping shop, so it restocks there directly; but a LEGACY online
# order's `store_id` is the VIRTUAL online billing bucket --
# shopify_ingest._online_store_id() stamped BV-ONLINE-01 while the serialized
# units were claimed at a PHYSICAL fulfilment store. So for a return
# against an online order the restock below used to:
#   * look for the original SOLD unit AT the online store -> never finds one
#     (the online store owns no serialized stock at all), therefore
#   * ALWAYS mint a fresh AVAILABLE unit ON the online store.
# That is wrong three ways: the real returned unit stays SOLD at the shop
# forever (permanent on-hand loss there), the minted unit sits on a store with
# no shelf and no POS (PR #941 blocks POS on online stores) so nobody can ever
# sell it, and it still counts toward the POOLED on-hand that
# online_stock_writeback pushes to Shopify -- Shopify then offers a unit that no
# shop can pick. Worse, the (since deleted) claim-candidate reader did not
# exclude online stores, so the next online sale silently CLAIMS the phantom
# (claimed == expected -> no under-claim / oversell miss recorded).
#
# The fix is NOT to block the mint: a returned unit is real goods, and blocking
# would silently lose it. We REDIRECT it to a physical store and stamp where +
# why. If no physical store can be resolved we FAIL LOUD (nothing minted,
# restock_applied stays False so the existing retry surface picks it up) rather
# than minting on a stockless store or dropping the unit on the floor.

# Why a particular physical store was chosen (stamped on the return doc).
_RESTOCK_ROUTE_DIRECT = "PHYSICAL_STORE"
_RESTOCK_ROUTE_FULFILMENT = "ONLINE_ORDER_FULFILMENT_STORE"
_RESTOCK_ROUTE_PROCESSING = "ONLINE_ORDER_PROCESSING_STORE"
_RESTOCK_ROUTE_CONFIGURED = "ONLINE_ORDER_CONFIGURED_FULFILMENT_STORE"
_RESTOCK_ROUTE_UNRESOLVED = "ONLINE_ORDER_NO_PHYSICAL_STORE"


def _first_physical_store(db, candidates: List[Optional[str]]) -> Optional[str]:
    """First candidate that is a real, non-ONLINE store. Order is preference."""
    for cand in candidates:
        sid = str(cand or "").strip()
        if not sid:
            continue
        if is_online_store(db, sid):
            continue
        return sid
    return None


def _order_fulfilment_stores(
    order: Optional[Dict[str, Any]], product_id: Optional[str] = None
) -> List[str]:
    """Store ids that actually shipped this order's serialized units, best
    candidate first. Empty for an in-store sale / a historical import that never
    ran the decrement. Pure; never raises.

    A LEGACY online order can SPAN SHOPS (the pre-multi-location-PR-5 claim,
    _claim_units_multistore, fell back per line to whichever store held the
    units; a PR 5 order spans shops only when Shopify split it), so when a
    ``product_id`` is given the `fulfillment_breakdown` row for THAT product
    wins -- otherwise a two-shop order would book every returned unit back to
    one shop and leave the other shop's unit stranded SOLD."""
    for_product: List[str] = []
    other_breakdown: List[str] = []
    breakdown = (order or {}).get("fulfillment_breakdown")
    if isinstance(breakdown, list):
        for row in breakdown:
            if not isinstance(row, dict):
                continue
            sid = str(row.get("store_id") or "").strip()
            if not sid:
                continue
            matches = product_id is not None and str(
                row.get("product_id") or ""
            ) == str(product_id)
            bucket = for_product if matches else other_breakdown
            if sid not in bucket:
                bucket.append(sid)

    listed: List[str] = []
    stores = (order or {}).get("fulfillment_stores")
    if isinstance(stores, list):
        for s in stores:
            sid = str(s or "").strip()
            if sid and sid not in listed:
                listed.append(sid)

    out: List[str] = []
    for sid in for_product + listed + other_breakdown:
        if sid not in out:
            out.append(sid)
    return out


def _load_order_for_restock(order_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """Fetch the original sale for routing and historical-stock safeguards.
    An unreadable parent is unknown, never proof of an ordinary stock sale."""
    if not order_id:
        return None
    try:
        repo = get_order_repository()
        if repo is None:
            return None
        return repo.find_by_id(order_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[RETURNS] restock-store order lookup failed: %s", exc)
        return None


def _configured_online_fulfilment_store() -> Optional[str]:
    """ONLINE_FULFILLMENT_STORE_ID through its ONE reader
    (online_fulfillment_route.fallback_store_id; no import edge onto the
    ingest module). Only a LEGACY online order reaches it: since
    multi-location PR 5 a live online order is billed by its shipping shop,
    a physical store, so its return restocks there directly (the first
    branch of _resolve_restock_store)."""
    from ..services.online_fulfillment_route import fallback_store_id

    return fallback_store_id()


def _resolve_restock_store(
    store_id: Optional[str],
    order_id: Optional[str],
    processing_store_id: Optional[str] = None,
    order: Optional[Dict[str, Any]] = None,
    product_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Decide WHICH store a returned unit is put back on, and record why.

    Returns ``{"store_id", "redirected_from", "reason"}``. ``reason`` is
    _RESTOCK_ROUTE_UNRESOLVED (and store_id None) ONLY when the return is
    against an ONLINE store and no physical store could be resolved -- the
    caller must then fail loud instead of minting.

    Anything that is not an ONLINE store passes straight through UNCHANGED --
    including a blank/None store_id on a legacy order, which keeps its
    existing (store-agnostic) restock behaviour rather than being newly
    blocked by this guard. The ordinary counter return therefore short-circuits
    on the first line (one indexed `stores` lookup at most, fail-open like every
    other is_online_store guard).

    Preference order for an ONLINE order, most-evidenced first:
      1. the order's fulfilment store(s) -- where the sold units were CLAIMED,
         narrowed to THIS ``product_id``'s breakdown row when known (online
         fulfilment can span shops). Restocking here also lets
         _reactivate_original_unit find and flip the EXACT unit that left,
         instead of minting a duplicate.
      2. ``processing_store_id`` -- the caller-supplied physical fallback. On
         the counter door that is the operator's active store (where the goods
         were physically handed back); on the Shopify-refund door it is the
         store the stored review row proposed to the accountant. Either way it
         is only consulted when the order carries no usable fulfilment stamp,
         and it is still rejected if it is itself an ONLINE store.
      3. ONLINE_FULFILLMENT_STORE_ID -- the configured default physical shop.
    Any candidate that is itself an ONLINE store is skipped at every step.
    """
    db = _get_db()
    # A routed online order whose route named NO shop (multi-location PR 5:
    # dark, unread or unmapped with no fallback) claimed nothing: no unit left
    # any shop, so a restock anywhere -- its billing bucket included, which
    # may be a physical shop -- mints a phantom that is written back to
    # Shopify and sold at the till. Loud instead: a human says where the goods are.
    route = (order or {}).get("fulfillment_route")
    if isinstance(route, dict) and not route.get("store_id"):
        return {
            "store_id": None,
            "redirected_from": store_id,
            "reason": _RESTOCK_ROUTE_UNRESOLVED,
        }
    # A physical shop restocks its own return -- unless its units left from
    # ANOTHER shop (multi-location PR 5: Shopify split the order, and a leg
    # shop -- possibly the only one that claimed anything -- is not the
    # billing shop): each unit goes back to the shop it left from, exactly
    # like a legacy online order.
    if not is_online_store(db, store_id) and set(_order_fulfilment_stores(order)) <= {store_id}:
        return {
            "store_id": store_id,
            "redirected_from": None,
            "reason": _RESTOCK_ROUTE_DIRECT,
        }

    if order is None:
        order = _load_order_for_restock(order_id)

    target = _first_physical_store(db, _order_fulfilment_stores(order, product_id))
    reason = _RESTOCK_ROUTE_FULFILMENT
    if not target:
        target = _first_physical_store(db, [processing_store_id])
        reason = _RESTOCK_ROUTE_PROCESSING
    if not target:
        target = _first_physical_store(db, [_configured_online_fulfilment_store()])
        reason = _RESTOCK_ROUTE_CONFIGURED
    if not target:
        return {
            "store_id": None,
            "redirected_from": store_id,
            "reason": _RESTOCK_ROUTE_UNRESOLVED,
        }
    return {
        "store_id": target,
        "redirected_from": store_id,
        "reason": reason,
    }


def _fulfilment_unit_queue(
    db, order: Optional[Dict[str, Any]], product_id: Optional[str]
) -> List[str]:
    """ONE physical store id PER UNIT this product was actually shipped from,
    in breakdown order, honouring each row's ``qty``.

    The pre-PR-5 `_claim_units_multistore` split a SINGLE order line across
    shops whenever the preferred shop was short, stamping one
    `fulfillment_breakdown` row per (product, store) with its qty. Routing at
    product granularity would send BOTH returned units of a 2-way split back to
    one shop -- minting a phantom there while the other shop's real unit stayed
    SOLD forever. Expanding qty into a per-unit queue mirrors how the units were
    originally claimed, so each one goes home. Online stores are dropped.
    """
    out: List[str] = []
    breakdown = (order or {}).get("fulfillment_breakdown")
    if not isinstance(breakdown, list) or not product_id:
        return out
    for row in breakdown:
        if not isinstance(row, dict):
            continue
        if str(row.get("product_id") or "") != str(product_id):
            continue
        sid = str(row.get("store_id") or "").strip()
        if not sid or is_online_store(db, sid):
            continue
        # A breakdown row with no qty still means at least one unit was claimed
        # there; an explicit 0 means none were.
        raw_qty = row.get("qty", 1)
        try:
            qty = int(raw_qty)
        except (TypeError, ValueError):
            qty = 1
        out.extend([sid] * max(0, qty))
    return out


def _has_order_scoped_sold_unit(
    stock_repo: Any,
    product_id: Optional[str],
    store_id: Optional[str],
    order_id: Optional[str],
    used_ids: set,
) -> bool:
    """True when THIS order still has an un-reclaimed SOLD unit of this product
    at this shop. Strictly order-scoped -- it can never see another order's
    unit, so it adds no hijack risk. An unreadable answer raises: read as
    False, the unit went to the first shop and minted there while the real
    one stayed SOLD at the other."""
    if stock_repo is None or not product_id or not store_id or not order_id:
        return False
    rows = _find_stock(stock_repo, {"product_id": product_id, "store_id": store_id,
                                    "order_id": order_id, "status": "SOLD"})
    for unit in rows:
        sid = unit.get("stock_id") or unit.get("_id")
        if sid and sid not in used_ids:
            return True
    return False


def _take_fulfilment_slot(
    stock_repo: Any,
    queue: List[str],
    product_id: Optional[str],
    order_id: Optional[str],
    used_ids: set,
) -> str:
    """Consume the queue slot whose shop STILL holds an outstanding SOLD unit
    for this order, not blindly the first one.

    The queue is rebuilt from the (unchanged) order on every call, so it has no
    memory of earlier PARTIAL returns -- ordinary when a courier returns the two
    halves of a split line on different days. Popping blindly re-picked the same
    first shop on the second return: its unit was already back, the order-scoped
    lookup missed, and (correctly refusing the order-agnostic fallback) it MINTED
    a phantom there while the other shop's real unit stayed SOLD forever. Picking
    the slot that still has something outstanding makes the queue reflect what is
    still OWED rather than what originally shipped."""
    for idx, candidate in enumerate(queue):
        if _has_order_scoped_sold_unit(
            stock_repo, product_id, candidate, order_id, used_ids
        ):
            return queue.pop(idx)
    # Nothing outstanding anywhere (every shop's unit already came back, or the
    # units were never stamped): keep the original order for a stable, honest
    # fallback -- the caller mints there.
    return queue.pop(0)


def _restock_intent_rows(units: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Per-product summary rows for a restock that recorded INTENT but applied
    nothing (no stock repo, or no physical store to restock to).

    Carries the same keys as an APPLIED row (including ``store_id``, None here)
    so a consumer reading row["store_id"] does not blow up on exactly the
    failure path an operator is looking at."""
    per_line: Dict[str, Dict[str, Any]] = {}
    for u in units:
        pid = u.get("product_id")
        row = per_line.setdefault(
            pid,
            {
                "product_id": pid,
                "sku": u.get("sku", ""),
                "product_name": u.get("product_name", ""),
                "quantity": 0,
                "applied": False,
                "store_id": None,
                "store_ids": [],
            },
        )
        row["quantity"] += 1
    return list(per_line.values())


def _merge_restocked(prior: Any, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """A return doc's `restocked` after another restock of it: the rows of
    every unit an earlier attempt put back, then this attempt's rows. Written
    over, the earlier units left the doc that counts a refund's restock
    (_own_restock_share), and the next door restocked them again."""
    kept = [r for r in prior or []
            if isinstance(r, dict) and (r.get("reactivated") or r.get("minted"))]
    return kept + list(rows or [])


def _raise_restock_blocked_task(
    return_id: str,
    order_id: Optional[str],
    store_id: Optional[str],
    units: List[Dict[str, Any]],
    processing_store_id: Optional[str] = None,
    unread: Optional[str] = None,
    historical: Optional[bool] = False,
    order_number: Optional[str] = None,
    refund_id: Optional[str] = None,
    stock_in_failed: bool = False,
    counter_stopped: bool = False,
    in_panel: bool = False,
    close_refused: bool = False,
    task_id: Optional[str] = None,
) -> bool:
    """Put a BLOCKED restock in front of a human, with its real cause and ONE
    action, naming the order staff can look up (its number) and only the
    doors that exist: Goods back only for a Shopify refund whose review row
    takes it (none under SHOPIFY_REFUND_AUTO). `unread`: what IMS could not read just now (the order, its SOLD
    units, its earlier returns) -- a blip, so the action is to re-run the
    restock, which reads again; None: no physical shop could be resolved.
    Never "add them by hand and re-run": the re-run puts back a unit already
    added by hand (two stock rows for one frame). `historical`: the order is
    our Shopify order-history import (True), a live order (False), or could
    not be read (None) -- a historical order's re-run puts nothing back: it
    books the frames and raises the stock-in task, which closes this one
    (shopify_refund.raise_stock_in_task).

    `counter_stopped` (D95): the return's record exists but its stock step
    never finished (its press stopped, or Needs completing wrote the record):
    the action is the record's own button -- 'Update stock' (Returns >
    History), or for a record Needs completing wrote (`in_panel`, D7) 'Retry
    stock step' there. IMS then finishes the step itself, each unit once on
    its return slot (D122): no task ever asks anyone to check or add a unit
    by hand. `close_refused` (D122(5)): someone tried to close the task with
    the units still out -- an open task is rewritten to this text and
    carries payload.close_refused, so the close is refused once only.

    Without this the fail-loud branch is one Railway log line while real goods
    sit on the counter with no stock row -- developer-only recovery on a live
    system whose owner is not a developer. Deduped on the return id so a retry
    never files a second task. Fully fail-soft: the task is a side channel and
    must never break the return."""
    try:
        from ..dependencies import get_task_repository
        from ..services.task_triggers import _ACTIVE, active_tasks, create_system_task

        lines = ", ".join(
            sorted(
                {
                    f"{u.get('sku') or u.get('product_id')}"
                    for u in units
                    if u.get("sku") or u.get("product_id")
                }
            )
        )
        rerun = ("re-run the restock once IMS reads again - "
                 + ("press Goods back on its refund in Online Store > Refund reviews, or "
                    if refund_id and _refund_takes_goods_back(refund_id) else "")
                 + "ask the IMS admin to retry it")
        stock_in = ("adds no stock row: it books the return and raises one task "
                    "for the shop's store manager to add the frame(s) through "
                    "stock-in, and closes this task")
        never = "Never add these units by hand as well - IMS would count them twice."
        if counter_stopped:
            cause = "its stock step did not finish (the return is recorded, its units are not placed)"
            action = (("ask Accounts or the IMS admin to open Returns > Needs completing and press 'Retry stock "
                       "step' on this return" if in_panel else
                       "open Returns > History and press 'Update stock' on this return")
                      + "; IMS then puts each unit back once (a damaged or opened one is set aside) and "
                        "closes this task")
        elif stock_in_failed:
            cause = "IMS could not save the historical order's stock-in task"
            action = (f"{rerun}. This order predates IMS stock, so the re-run {stock_in}")
            never = "Add nothing by hand before that stock-in task."
        elif unread and historical:
            cause = (f"IMS could not read {unread} just now, so it booked nothing "
                     "rather than guess")
            action = (f"{rerun}. This order was imported from Shopify's order "
                      f"history, from before IMS kept its stock, so the re-run {stock_in}")
            never = "Add nothing by hand before that stock-in task."
        elif unread:
            cause = (f"IMS could not read {unread} just now, so it put nothing "
                     "back rather than guess")
            action = f"{rerun}; IMS then puts each unit back once"
            if historical is None:
                action += ("; on an order imported from Shopify's order history "
                           f"(older than IMS stock) the re-run {stock_in}")
                never = ("Never add these units by hand before the re-run - IMS "
                         "would count them twice.")
        else:
            cause = (f"the order bills to the online store {store_id}, which holds "
                     "no stock, and no physical shop could be resolved to receive them")
            action = ("ask the IMS admin to set the shop that receives online "
                      "returns (ONLINE_FULFILLMENT_STORE_ID) and retry the restock "
                      "of this return")
        ref = order_number or order_id
        repo, task_ref = get_task_repository(), f"return_restock_blocked:{return_id}"
        title = f"Return {return_id} (order {ref}): {len(units)} unit(s) NOT back in stock"
        description = (
            f"The refund for return {return_id} (order {ref}) is "
            f"recorded, but its returned goods were NOT put back in stock: "
            f"{cause}. Do this: {action}. {never} "
            f"Items: {lines or 'see the return'}."
        )
        payload: Dict[str, Any] = {"return_id": return_id, "order_id": order_id}
        if close_refused:
            payload["close_refused"] = True
            tasks = getattr(repo, "collection", None)
            if tasks is not None:
                # Only an open step's task is rewritten to name the button; a
                # standing block's task keeps its own cause and action.
                tasks.update_many(
                    {"source_ref": task_ref, "status": {"$in": sorted(_ACTIVE)},
                     "payload.close_refused": {"$ne": True}},
                    {"$set": {**({"title": title, "description": description} if counter_stopped else {}),
                              "payload.close_refused": True}})
        created = create_system_task(
            repo,
            title=title,
            description=description,
            priority="P1",
            category="Inventory",
            store_id=processing_store_id,
            dedupe_ref=task_ref,
            extra={
                "link": "/returns",
                "payload": payload,
            },
            # The sweep's own task (D130(2)): a fixed id, one row however
            # many raise it (_keep_stock_task_open).
            task_id=task_id,
        )
        # create_system_task answers None when the insert failed as well as
        # when a task was already open: True only when one really is (round 12).
        return bool(created) or bool(active_tasks(repo, task_ref))
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "[RETURNS] restock-blocked task could not be raised for %s: %s",
            return_id,
            exc,
        )
        return False


def _refund_takes_goods_back(refund_id: str) -> bool:
    """True when Goods back (Online Store > Refund reviews) can take this
    Shopify refund's goods: the door's own rule on its review row. No row
    (an AUTO post), or no answer: False."""
    try:
        from .online_store_refund_reviews import _REVIEW_COLLECTION, takes_goods_back

        db = _get_db()
        row = (db.get_collection(_REVIEW_COLLECTION).find_one({"shopify_refund_id": str(refund_id)})
               if db is not None else None)
        return bool(row) and takes_goods_back(row)
    except Exception:  # noqa: BLE001
        return False


def _units_still_out(
    units: List[Dict[str, Any]], already_back: Optional[Dict[str, float]],
    moved_ids: Optional[set] = None, line_units: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """A plan's units (to put back, or to set aside) less the ones already
    dealt with: what is still to do. The restock, the set-aside, the recovery
    door's stock note and the panel read it -- one rule.

    Each moved unit is credited ONCE (decision D43). First a unit whose bill
    line names it (`line_units` {order item id: stock id}) and that THIS
    return already moved (`moved_ids`, _units_moved_by_return) takes that
    line's slot; then the rest of `already_back` {product id: units}
    (_landed_units, the moved counts) takes the remaining slots of the
    product, those of lines that name no unit first. A unit moved by an
    EARLIER return is no credit here: the
    line's next SOLD unit is still out (a quantity-2 line that names one
    scanned unit)."""
    left = dict(already_back or {})
    moved = set(moved_ids or ())
    rest: List[Dict[str, Any]] = []
    for u in units or []:
        own = (line_units or {}).get(str(u.get("order_item_id") or ""))
        if own and own in moved:
            moved.discard(own)
            pid = str(u.get("product_id"))
            left[pid] = left.get(pid, 0) - 1
        else:
            rest.append(u)
    # The rest of the credit is units no line names (a first-available unit,
    # a minted one): it goes to the slots of lines that name no unit first.
    credited: set = set()
    for i in sorted(range(len(rest)),
                    key=lambda i: bool((line_units or {}).get(str(rest[i].get("order_item_id") or "")))):
        pid = str(rest[i].get("product_id"))
        if left.get(pid, 0) >= 1:
            left[pid] -= 1
            credited.add(i)
    return [u for i, u in enumerate(rest) if i not in credited]


def _units_moved_by_return(return_id: str) -> Tuple[Dict[str, float], Dict[str, float], set, set]:
    """({product id: units put back}, {product id: units set aside}, the ids
    put back, the ids set aside) that THIS return already moved, read from
    the stock itself (decision D43): a unit
    it flipped carries `returned_by_return_id`, a unit it minted its
    `source_id`, and an older flip its stock_audit row. So a record whose
    `restocked` rows were never saved (the press died, or Needs completing
    rebuilt it) never moves a unit twice. RAISES when the stock cannot be
    read: an unread answer is never "nothing moved yet". With no stock
    repository at all nothing can move either (the restock records intent,
    unapplied), so the answer is empty."""
    stock_repo = get_stock_repository()
    if stock_repo is None:
        return {}, {}, set(), set()
    units: Dict[str, Tuple[Dict[str, Any], Optional[str]]] = {
        str(u.get("stock_id") or u.get("_id")): (u, None) for u in _own_moved_units(stock_repo, return_id)}
    db = _get_db()
    audit = db.get_collection("stock_audit") if db is not None else None
    for row in (list(audit.find({"return_id": return_id})) if audit is not None else []):
        sid = str(row.get("stock_id") or "")
        if sid in units:
            # THIS return's own row says what it did with a stamped unit too:
            # its quarantine_reason may be an earlier return's.
            units[sid] = (units[sid][0], row.get("new_status") or units[sid][1])
        elif sid:
            for u in _find_stock(stock_repo, {"stock_id": sid}):
                units[sid] = (u, row.get("new_status"))
    back: Dict[str, float] = {}
    aside: Dict[str, float] = {}
    back_ids: set = set()
    aside_ids: set = set()
    for sid, (u, audited) in units.items():
        # The slot this return wrote with the unit says what it did with it,
        # whatever happened to the unit since (sold again, returned again).
        if _slots_of(u, return_id, "back"):
            set_aside = False
        elif _slots_of(u, return_id, "aside"):
            set_aside = True
        else:
            set_aside = (audited == "QUARANTINED") if audited else str(
                u.get("quarantine_reason") or "").startswith("CUSTOMER_RETURN_")
        pool = aside if set_aside else back
        (aside_ids if set_aside else back_ids).add(sid)
        pid = str(u.get("product_id"))
        pool[pid] = pool.get(pid, 0.0) + 1
    return back, aside, back_ids, aside_ids


def _with_recorded_ids(doc: Dict[str, Any], back_ids: set, aside_ids: set) -> Tuple[set, set]:
    """The moved ids read from the stock, plus the ones the record itself
    kept (restock_stock_ids / quarantined_stock_ids: an older press stamped
    no unit), so a line's own unit is credited to its line."""
    return ({*back_ids, *map(str, doc.get("restock_stock_ids") or [])},
            {*aside_ids, *map(str, doc.get("quarantined_stock_ids") or [])})


def _plus(a: Dict[str, float], b: Dict[str, float]) -> Dict[str, float]:
    """Per product, two counts of DIFFERENT units added."""
    return {k: a.get(k, 0.0) + b.get(k, 0.0) for k in {*a, *b}}


def _condition_not_kept(doc: Optional[Dict[str, Any]]) -> bool:
    """A rebuilt record from a press that kept no condition (before the press
    kept it): its pieces are set aside blind, so EVERY unit the return
    already moved -- put back or set aside -- is one of them (D43)."""
    return _rebuilt(doc) and any(isinstance(it, dict) and not it.get("condition")
                                 for it in (doc or {}).get("items") or [])


def _back_since_record(return_id: str, doc: Dict[str, Any], landed: Dict[str, float],
                       moved_back: Dict[str, float], back_ids: set) -> Dict[str, float]:
    """Per product, the pieces this return put back -- the retry and the
    panel read it (one rule): the larger of what the record's `restocked`
    rows say landed (`landed`; an older record's rows may count a unit the
    stock cannot trace) and the stock's count (`moved_back`, `back_ids`,
    _units_moved_by_return), PLUS every unit a retry put back after the
    record was saved -- a back slot of this return, its id not on the record
    (rows and ids are saved together). Those are never inside the larger-of:
    a taker reads the landing of the attempt it took over as one more piece
    back, never as the gap's, so it never moves a second unit (D45a).
    RAISES when the stock cannot be read."""
    recorded = set(map(str, doc.get("restock_stock_ids") or []))
    fresh: Dict[str, float] = {}
    stock_repo = get_stock_repository()
    for u in _own_moved_units(stock_repo, return_id, back_ids) if stock_repo is not None else []:
        if str(u.get("stock_id") or u.get("_id")) not in recorded and _slots_of(u, return_id, "back"):
            pid = str(u.get("product_id"))
            fresh[pid] = fresh.get(pid, 0.0) + 1
    return {k: max(landed.get(k, 0.0), moved_back.get(k, 0.0) - fresh.get(k, 0.0)) + fresh.get(k, 0.0)
            for k in {*landed, *moved_back}}


def _rebuilt(doc: Optional[Dict[str, Any]]) -> bool:
    """A record Needs completing REBUILT (from the credit line or the held
    refund), not the one the press composed: its `restocked` rows were never
    kept, so what the press already moved is read from the stock itself
    (_units_moved_by_return), and its lines are read with _retry_lines."""
    return (((doc or {}).get("recovered") or {}).get("source") or "unsaved doc") != "unsaved doc"


def _piece_product(it: Dict[str, Any], orig: Optional[Dict[str, Any]], rebuilt: bool,
                   order: Optional[Dict[str, Any]]) -> Optional[str]:
    """The stock product of a returned line, for every record, the panel and
    the retry alike (one rule): its BILL line's (line_stock_product_id -- a
    record saved before the line took its product still names its piece, a
    line that was never stock names none). A rebuilt line not on the bill
    names none; a line whose bill could not be read keeps its own."""
    if orig:
        return restock_engine.line_stock_product_id(orig)
    if rebuilt and order is not None:
        return None
    return it.get("product_id")


def _recovered_stock_state(
    doc: Dict[str, Any], order: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """A record's pieces by what happened to each, from its own stock state
    (the completion message and the panel's open-stock-step list read it):
    `damaged` {name: pieces} -- the pieces to SET ASIDE (damaged or opened;
    on a rebuilt record, a piece whose condition was not kept) --, `held`
    (GOOD, kept out by the return), `out` {name: pieces} -- the GOOD pieces
    NOT back in stock --, `aside_out` -- while the stock step is open, the
    pieces to set aside that still read sold --, `back` / `aside` (how many are dealt
    with) and `open`: its stock step is still retryable (POST
    /returns/{id}/complete-record/restock deals with each piece once).

    A line is read with the product of its BILL line (line_stock_product_id):
    a record saved before the line took its product still names its piece,
    and a line that was never stock (a lens, a service) names none. A REBUILT
    record (no restocked rows kept), and any record whose step is open, reads
    what already moved from the stock itself (_units_moved_by_return), with
    the retry's own credit (_units_still_out); an unreadable answer leaves
    the step open (the retry reads it again and moves nothing on a failed
    read)."""
    rebuilt = _rebuilt(doc)
    order = _with_removed_lines(order)
    by_item = _order_line_index(order)["by_item"]
    good: List[Dict[str, Any]] = []
    damaged: Dict[str, int] = {}
    aside_units: List[Dict[str, Any]] = []
    held: Dict[str, int] = {}
    for it in doc.get("items") or []:
        if not isinstance(it, dict):
            continue
        orig = by_item.get(str(it.get("order_item_id") or it.get("item_id") or ""))
        line = {**it, "product_id": _piece_product(it, orig, rebuilt, order)}
        try:
            qty = int(round(float(line.get("return_qty") or 0)))
        except (TypeError, ValueError):
            qty = 0
        if not line["product_id"] or qty <= 0:
            continue
        # A rebuilt line keeps no name: the bill line's.
        line["sku"] = line.get("sku") or (orig or {}).get("sku") or ""
        name = str(line["sku"] or line.get("product_name") or (orig or {}).get("product_name")
                   or line["product_id"])
        condition = str(line.get("condition") or ("OPENED" if rebuilt else "GOOD")).upper()
        if condition in _SET_ASIDE_CONDITIONS:
            damaged[name] = damaged.get(name, 0) + qty
            aside_units += [{"product_id": line["product_id"], "sku": name,
                             "order_item_id": line.get("order_item_id")}] * qty
        elif restock_engine.should_restock(line):
            good.append(line)
        else:
            held[name] = held.get(name, 0) + qty

    # Dealt with: the units that landed, and an online order's units its claim
    # never covered (they never left a shop: nothing goes back for them).
    dealt = _landed_units(doc.get("restocked"))
    for row in doc.get("restocked") or []:
        if isinstance(row, dict) and row.get("never_claimed"):
            pid = str(row.get("product_id"))
            dealt[pid] = dealt.get(pid, 0.0) + float(row.get("never_claimed") or 0)
    moved_back: Dict[str, float] = {}
    moved_aside: Dict[str, float] = {}
    back_ids: set = set()
    aside_ids: set = set()
    step_open = not doc.get("restock_applied")
    credit = dealt
    if step_open:
        try:
            moved_back, moved_aside, back_ids, aside_ids = _units_moved_by_return(str(doc.get("return_id")))
            credit = _back_since_record(str(doc.get("return_id")), doc, dealt, moved_back, back_ids)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[RETURNS] %s: what moved could not be read: %s", doc.get("return_id"), exc)
        back_ids, aside_ids = _with_recorded_ids(doc, back_ids, aside_ids)
    line_units = _order_line_units(order)[0]
    out: Dict[str, int] = {}
    for u in _units_still_out(restock_engine.plan_restock(good).get("units", []), credit,
                              back_ids, line_units):
        name = str(u.get("sku") or u.get("product_name") or u.get("product_id"))
        out[name] = out.get(name, 0) + 1
    aside_out: Dict[str, int] = {}
    # The same credit the retry gives (_retry_claimed): a blind rebuilt
    # record's pieces include the ones its press already put back.
    blind = _condition_not_kept(doc)
    if step_open:
        for u in _units_still_out(aside_units, _plus(moved_aside, moved_back) if blind else moved_aside,
                                  aside_ids | back_ids if blind else aside_ids, line_units):
            aside_out[u["sku"]] = aside_out.get(u["sku"], 0) + 1
    back = max(len(doc.get("restock_stock_ids") or []), int(sum(moved_back.values())))
    aside = max(len(doc.get("quarantined_stock_ids") or []), int(sum(moved_aside.values())))
    return {"damaged": damaged, "held": held, "out": out, "aside_out": aside_out,
            "back": back, "aside": aside,
            # The pieces to set aside that are dealt with: on a blind record
            # the ones its press put back are those pieces too.
            "aside_dealt": aside + (back if blind else 0),
            "open": bool(out or aside_out) and not doc.get("restock_applied")}


def _named(counts: Dict[str, int]) -> str:
    return ", ".join(f"{n} x {name}" for name, n in sorted(counts.items()))


def _recovered_stock_note(doc: Dict[str, Any], order: Optional[Dict[str, Any]] = None) -> str:
    """What a completed record tells staff about its pieces, PIECE BY PIECE,
    from the record's own stock state (_recovered_stock_state) -- never from
    the one restock_applied flag (it is also True when nothing was put back:
    an older imported order, an opened piece, a line saved with no product).

    It says, each part only when it has pieces:
      * what IS dealt with: the units back in stock and the ones set aside,
        damaged or opened;
      * a HISTORICAL order's pieces: IMS puts none back by rule and the store
        manager's stock-in task covers them (raise_stock_in_task) -- never a
        second entry beside that task;
      * each GOOD piece NOT back in stock, by name, with its ONE action: the
        panel's Retry stock step while the restock is open
        (_raise_restock_blocked_task's rule: a hand entry beside the retry is
        one frame counted twice); a record whose stock step reads finished
        has no retry, and still no hand entry;
      * while the stock step is open, each piece to set aside that still
        reads sold: the Retry stock step sets it aside, once (D7, D43);
      * each DAMAGED or OPENED piece not set aside (it still reads sold; no
        screen sets a sold piece aside);
      * the GOOD pieces the return itself kept out of stock (restock
        switched off)."""
    state = _recovered_stock_state(doc, order)
    damaged, held, out, aside_out = state["damaged"], state["held"], dict(state["out"]), state["aside_out"]
    historical = bool(doc.get("historical") or (order or {}).get("historical"))
    via_task = 0
    if doc.get("restock_applied") and historical:
        via_task, out = sum(out.values()), {}

    back, aside = state["back"], state["aside"]
    not_aside = 0 if aside_out else max(0, sum(damaged.values()) - state["aside_dealt"])
    done = ", ".join(part for part in (
        f"{back} piece(s) back in stock" if back else "",
        f"{aside} set aside (damaged or opened)" if aside else "") if part)
    parts = [f"Already dealt with: {done}."] if done else []
    if via_task:
        parts.append(f"{via_task} piece(s) are from an older imported order: IMS put none back - the "
                     "stock-in task raised for the store manager covers them, so do not add them a "
                     "second time.")
    if out and state["open"]:
        parts.append(f"NOT back in stock: {_named(out)}. Do not add these by hand - IMS would count "
                     "them twice. Press Retry stock step on this return (Returns > Needs completing): "
                     "IMS puts each piece back once."
                     + (" This is an older imported order, so the retry adds no stock row itself: it "
                        "raises one stock-in task for the store manager." if historical else ""))
    elif out:
        parts.append(f"NOT back in stock: {_named(out)}. This record's stock step is closed, so Retry "
                     "stock step cannot put them back, and a hand entry would leave each piece with "
                     "two stock records: ask the IMS admin to put them back.")
    if aside_out:
        parts.append(f"Still reading sold: {_named(aside_out)} (damaged or opened, or its condition was "
                     "not kept). Keep it off the shelf and press Retry stock step: IMS sets it aside in "
                     "Quarantine for the store manager to check, once.")
    if not_aside:
        parts.append("Damaged or opened and NOT set aside by IMS: "
                     + (_named(damaged) if not state["aside_dealt"] else f"{not_aside} of {_named(damaged)}")
                     + ". It still reads sold: keep it off the shelf and tell the IMS admin.")
    if held:
        parts.append(f"Left out of stock, as the return said (not for resale): {_named(held)}.")
    if not (via_task or out or aside_out or not_aside or held):
        parts.append("Nothing to add by hand." if done
                     else "No piece of this return is waiting to go back into stock.")
    return " ".join(parts)


def _new_label_note(restocked: Any) -> str:
    """What a return says when a piece went back under a NEW stock record
    (minted: its own sold record was not found, decision D5): the label has
    to be printed before the piece is on the shelf. Empty when none was."""
    minted = sum(int(row.get("minted") or 0) for row in restocked or [] if isinstance(row, dict))
    if not minted:
        return ""
    return (f"{minted} piece(s) went back into stock under a NEW barcode, because the sold record of "
            "this bill was not found. Before it goes on the shelf, print the new label: Inventory, "
            "open the product, Labels.")


def _restock_good_items(
    items: List[ReturnLine],
    store_id: Optional[str],
    return_id: str,
    order_id: Optional[str] = None,
    already_applied: bool = False,
    user_id: Optional[str] = None,
    processing_store_id: Optional[str] = None,
    order: Optional[Dict[str, Any]] = None,
    already_back: Optional[Dict[str, float]] = None,
    moved_ids: Optional[set] = None,
    slot_keys: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Put GOOD-condition returned units BACK into sellable serialized stock.

    Real per-store on-hand is the serialized `stock` collection (one row per
    physical unit - see inventory.py + get_stock_repository), NOT the
    product-level `stock_quantity` aggregate. For each resellable unit we:
      * RE-ACTIVATE the original serialized unit (status -> AVAILABLE) if we can
        find the SOLD/RETURNED row that left when it was sold; OTHERWISE
      * MINT a fresh AVAILABLE unit {quantity:1, source_type:"RETURN",
        source_id:<return_id>}.

    Idempotent: pass already_applied=True (when the return doc was restocked
    before) and this is a no-op. Fully fail-soft: any stock-write failure is
    logged and leaves applied=False on the return so it can be retried, never
    breaking the return record. Damaged / opened / opted-out units are skipped
    and listed under `skipped`.

    F9: the unit is ALWAYS put back on a PHYSICAL store. When the return is
    against an online order (its store_id is the virtual online billing bucket)
    the restock is REDIRECTED to the fulfilling / processing physical shop --
    see _resolve_restock_store -- and the redirect is stamped on the result.
    An online order with no resolvable physical store restocks NOTHING and
    leaves applied=False (loud, retryable) rather than minting a phantom unit.

    `already_back` {product id: units}: what an earlier attempt of this
    return put back (_landed_units); those units are not restocked again.
    `moved_ids`: the units this return already put back (the Retry stock
    step, _units_moved_by_return) -- a line whose own unit is among them is
    dealt with, each unit credited once (_units_still_out).
    `slot_keys`: the return slots of these units, chosen and written on the
    record BEFORE the call (a Shopify refund's claimed stock step,
    _retry_claimed), one per unit in plan order.

    Returns a dict with `restocked` (per-line summary for the return doc),
    `restock_stock_ids` (every stock row touched), `applied`, `skipped`, and the
    routing stamp (`restock_store_id` / `restock_store_redirected_from` /
    `restock_store_reason`).
    """
    plan = restock_engine.plan_restock(
        [it.model_dump() for it in (items or [])],
        already_applied=already_applied,
    )

    result: Dict[str, Any] = {
        "restocked": [],
        "restock_stock_ids": [],
        "applied": False,
        "skipped": plan.get("skipped", []),
        # F9 routing stamp -- stays None until a store is actually resolved, so
        # a return that restocked nothing never claims units landed somewhere.
        "restock_store_id": None,
        "restock_store_ids": [],
        "restock_store_redirected_from": None,
        "restock_store_reason": None,
    }
    if plan.get("already_applied"):
        result["applied"] = True
        return result

    line_units, named_ids = _order_line_units(order)
    units = _units_still_out(plan.get("units", []), already_back, moved_ids, line_units)
    if not units:
        # Nothing resellable -> trivially "applied" (no work left to retry).
        result["applied"] = True
        return result

    # A HISTORICAL order (our Shopify order-history import) predates IMS stock:
    # no door ever adds or reactivates a unit for it (owner 2026-10-01). The
    # one rule every door runs: one stock-in task for the shop's store manager
    # (the counter return and its retry here; the Shopify doors book first).
    if (order or {}).get("historical"):
        from ..services.shopify_refund import raise_stock_in_task

        historical_result = raise_stock_in_task(
            order, len(units), {str(u.get("sku") or u.get("product_id")) for u in units},
            f"Return {return_id}", f"historical_stock_in:{return_id}",
            # Once ever per return, however often its stock step runs (D122(3)).
            processing_store_id, return_id=return_id, task_id=f"TSK-STOCKIN-{return_id}")
        if not historical_result.get("applied"):
            _raise_restock_blocked_task(
                return_id, order_id, store_id, units, processing_store_id,
                historical=True, order_number=order.get("order_number"),
                stock_in_failed=True,
            )
        return {**result, **historical_result}

    stock_repo = None
    try:
        stock_repo = get_stock_repository()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[RETURNS] stock repo unavailable: %s", exc)

    # No DB / stock repo -> record intent only, leave applied=False to retry.
    if stock_repo is None:
        result["restocked"] = _restock_intent_rows(units)
        result["applied"] = False
        return result

    # F9: resolve the PHYSICAL store these units go back on. No-op (and no extra
    # work) for the ordinary counter return; only an online-order return is
    # redirected.
    routing = _resolve_restock_store(
        store_id, order_id, processing_store_id=processing_store_id, order=order
    )
    target_store = routing["store_id"]
    result["restock_store_id"] = target_store
    result["restock_store_redirected_from"] = routing["redirected_from"]
    result["restock_store_reason"] = routing["reason"]

    # Keyed on the REASON, not on `target_store is None`: a legacy order with no
    # store stamp at all is not an online store and must keep its existing
    # store-agnostic behaviour, not be newly blocked by this guard.
    if routing["reason"] == _RESTOCK_ROUTE_UNRESOLVED:
        # FAIL LOUD. Minting on the online store would publish stock no shop can
        # pick; silently dropping the unit would lose real goods. Record intent,
        # leave applied=False (the /retry-restock surface + the return doc keep
        # it visible) and shout so Sentry / the operator sees it.
        logger.error(
            "[RETURNS] restock BLOCKED for %s: order %s bills to ONLINE store %s "
            "and no physical fulfilment/processing store could be resolved. "
            "%d unit(s) NOT restocked (nothing minted on the online store). "
            "Set ONLINE_FULFILLMENT_STORE_ID or restock manually.",
            return_id,
            order_id,
            store_id,
            len(units),
        )
        # A log line is not a listener: file a deduped P1 task so the goods
        # surface as work in the app, not only in Railway.
        _raise_restock_blocked_task(
            return_id, order_id, store_id, units, processing_store_id,
            order_number=(order or {}).get("order_number"),
        )
        result["restocked"] = _restock_intent_rows(units)
        result["applied"] = False
        return result

    # F9 refinement -- ONLY on the redirected (online-order) path: an online
    # order booked before multi-location PR 5 (the deleted
    # _claim_units_multistore), or one Shopify split, left SEVERAL shops, so
    # each UNIT goes back to the shop it actually left from. Two layers:
    #   * a per-UNIT queue expanded from fulfillment_breakdown's qty (so ONE
    #     line split 1+1 across two shops sends one unit to each), and
    #   * a per-PRODUCT default for anything the breakdown does not cover.
    # The physical-store path never runs this block at all.
    is_redirected = bool(routing["redirected_from"])
    # Multi-location PR 5: a routed online order's units are exactly the ones
    # its claim SOLD to it. A line the claim never covered (a stock miss, a
    # short or empty claim) never left any shop: nothing goes back for it,
    # never a mint (a phantom, written back to Shopify and sold at the till).
    claimed_only = isinstance((order or {}).get("fulfillment_route"), dict)
    per_product_queue: Dict[str, List[str]] = {}
    per_product_default: Dict[str, str] = {}
    if is_redirected:
        redirect_order = (
            order if order is not None else _load_order_for_restock(order_id)
        )
        db_handle = _get_db()
        distinct_pids: List[str] = []
        for u in units:
            pid = u.get("product_id")
            if pid and pid not in distinct_pids:
                distinct_pids.append(pid)
        for pid in distinct_pids:
            per_product_queue[pid] = _fulfilment_unit_queue(
                db_handle, redirect_order, pid
            )
            hit = _resolve_restock_store(
                store_id,
                order_id,
                processing_store_id=processing_store_id,
                order=redirect_order,
                product_id=pid,
            )
            if hit["store_id"]:
                per_product_default[pid] = hit["store_id"]

    # We have a stock repo - actually re-add each unit, each under its own
    # return slot (decision D45a).
    slots = iter(slot_keys if slot_keys is not None and len(slot_keys) == len(units)
                 else _return_slot_keys(stock_repo, return_id, "back", units, moved_ids))
    used_ids: set = set()
    per_line_applied: Dict[str, Dict[str, Any]] = {}
    landed_stores: List[str] = []
    all_ok = True
    for u in units:
        slot = next(slots)
        pid = u.get("product_id")
        row = per_line_applied.setdefault(
            pid,
            {
                "product_id": pid,
                "sku": u.get("sku", ""),
                "product_name": u.get("product_name", ""),
                "quantity": 0,
                "reactivated": 0,
                "minted": 0,
                "never_claimed": 0,
                "applied": True,
                # WHICH physical store(s) this product's units landed on (set
                # from store_ids below).
                "store_id": None,
                "store_ids": [],
            },
        )
        # Never the online store: every source here is filtered through
        # _first_physical_store / _fulfilment_unit_queue, and target_store is
        # physical too (an UNRESOLVED route returned early above).
        queue = per_product_queue.get(pid) or []
        try:
            if queue:
                unit_store = _take_fulfilment_slot(
                    stock_repo, queue, pid, order_id, used_ids
                )
            else:
                unit_store = per_product_default.get(pid) or target_store
            sid = _reactivate_original_unit(
                stock_repo,
                pid,
                unit_store,
                order_id,
                used_ids,
                own_stock_id=line_units.get(str(u.get("order_item_id") or "")),
                named_ids=named_ids,
                return_id=return_id,
                slot=slot,
            )
        except _SlotTaken as taken:
            _credit_landed(row, result, landed_stores, taken.holder, return_id)
            continue
        except _ClaimLost:
            # Taken over (D79): this stale retry writes nothing more, but the
            # pieces it already landed are reported -- a Shopify door's booking
            # of them (_restock_booked) must stay; the caller answers 409.
            result["claim_lost"] = True
            all_ok = False
            row["applied"] = False
            break
        except Exception as exc:  # noqa: BLE001
            # A stock read or write that failed is no answer: never a mint
            # beside a unit that may still be SOLD (a phantom). Not applied,
            # so the restock stays open for the retry.
            logger.warning("[RETURNS] stock read/write failed, unit not restocked: %s", exc)
            all_ok = False
            row["applied"] = False
            continue
        if not sid and claimed_only:
            row["never_claimed"] += 1
            continue
        if unit_store and unit_store not in landed_stores:
            landed_stores.append(unit_store)
        if unit_store and unit_store not in row["store_ids"]:
            row["store_ids"].append(unit_store)
        if sid:
            row["reactivated"] += 1
            row["quantity"] += 1
            result["restock_stock_ids"].append(sid)
            _audit_stock_transition(
                stock_id=sid,
                prior_status="SOLD",
                new_status="AVAILABLE",
                return_id=return_id,
                store_id=unit_store,
                user_id=user_id,
            )
            continue
        # This bill has no SOLD unit of its own for the piece: mint a fresh
        # AVAILABLE serialized unit, never another bill's (decision D5).
        # P1-C: stamp returned_from_order_id (the sale this return reverses) so
        # the minted unit has a forward audit link to its origin -- without it a
        # fresh return-unit has NO connection back to the reversed sale. It
        # carries NO order_id / sold_at (it is unsold shelf stock); a later sale
        # stamps the new order_id cleanly.
        try:
            _check_restock_fence()
        except _ClaimLost:
            result["claim_lost"] = True  # as above: stop, the landed pieces reported
            all_ok = False
            row["applied"] = False
            break
        except Exception as exc:  # noqa: BLE001 -- the renew failed: no mint unfenced
            logger.warning("[RETURNS] restock claim not renewed, unit not minted: %s", exc)
            all_ok = False
            row["applied"] = False
            continue
        try:
            created = stock_repo.create(
                {
                    # F9: unit_store is guaranteed PHYSICAL here -- an online
                    # billing store was redirected above, and an unresolvable
                    # one returned early without minting anything.
                    "store_id": unit_store,
                    "product_id": pid,
                    # The one unit-barcode minter: without a code the returned
                    # frame could not be scanned back into a sale.
                    "barcode": barcode_svc.mint_unit_barcode(_get_db(), unit_store),
                    "barcode_printed": False,
                    "quantity": 1,
                    "status": "AVAILABLE",
                    "source_type": "RETURN",
                    "source_id": return_id,
                    "returned_from_order_id": order_id,
                    # Auditable redirect stamp: this unit was booked here
                    # because the order billed to a stockless online store.
                    "restocked_from_store_id": routing["redirected_from"],
                    "restock_route_reason": routing["reason"],
                    # One record per piece (D45a): a second mint of the slot is refused.
                    "return_slot": slot,
                    "return_slots": [slot],
                }
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[RETURNS] stock mint failed: %s", exc)
            created = None
        if not created:
            # Refused (the repository answers None): the slot's holder is
            # the piece, moved by a concurrent attempt -- or by this mint,
            # its reply lost.
            try:
                holder = _slot_holder(stock_repo, slot)
            except Exception:  # noqa: BLE001
                holder = None
            if holder:
                _credit_landed(row, result, landed_stores, holder, return_id)
                continue
        if created:
            new_id = created.get("stock_id") or created.get("_id")
            row["minted"] += 1
            row["quantity"] += 1
            if new_id:
                result["restock_stock_ids"].append(str(new_id))
                _audit_stock_transition(
                    stock_id=str(new_id),
                    prior_status=None,
                    new_status="AVAILABLE",
                    return_id=return_id,
                    store_id=unit_store,
                    user_id=user_id,
                )
        else:
            all_ok = False
            row["applied"] = False

    # A per-line row's store_id was set once from its FIRST unit and never
    # revised, so a 2-at-BOK + 1-at-PUN line read {quantity: 3, store_id: BOK}
    # -- the exact lie the top-level field is deliberately nulled to avoid.
    for row in per_line_applied.values():
        ids = row.get("store_ids") or []
        row["store_id"] = ids[0] if len(ids) == 1 else None

    result["restocked"] = list(per_line_applied.values())
    # Where the units ACTUALLY landed. When a split sent them to more than one
    # shop the single-valued field is set to None rather than naming one of
    # them -- a reconciliation consumer reading it must not be told the wrong
    # shop for the other half. `restock_store_ids` always carries the full set.
    result["restock_store_ids"] = list(landed_stores)
    if len(landed_stores) == 1:
        result["restock_store_id"] = landed_stores[0]
    elif len(landed_stores) > 1:
        result["restock_store_id"] = None
    # Applied only if every unit landed somewhere; otherwise leave False so a
    # later retry can finish the job (the stock_ids already added are recorded).
    result["applied"] = all_ok
    return result


# The conditions a returned piece is SET ASIDE for (QUARANTINED, off sale):
# never put back on sale, never left reading SOLD.
_SET_ASIDE_CONDITIONS = ("DAMAGED", "OPENED")


def _quarantine_damaged_units(
    items: List[ReturnLine],
    order_id: Optional[str],
    order: Optional[Dict[str, Any]],
    return_id: str,
    user_id: Optional[str],
    already_aside: Optional[Dict[str, float]] = None,
    moved_ids: Optional[set] = None,
) -> Tuple[List[Dict[str, Any]], bool]:
    """F21-3: a returned piece marked DAMAGED comes back QUARANTINED -- off
    sale, tracked, ready to go to the supplier -- never left SOLD. So does an
    OPENED piece (decision D6, 2026-11-11): it is in the shop, so stock shows
    it, off sale until the manager has looked at it (it used to stay SOLD).
    Only the unit THIS order sold (never another customer's piece);
    a line whose sold unit cannot be found (a historical import) moves
    nothing. Fail-soft per unit. Returns (the units set aside, ok): ok is
    False when a stock read or write failed, so the piece still reads SOLD
    and the return's stock step stays open for the retry (D7).

    The unit stays quarantined at the shop it was sold from (an online
    order's damaged piece handed in at another counter is not moved).

    `already_aside` {product id: units} and `moved_ids` (the Retry stock
    step, _units_moved_by_return): the units this return already set aside
    are not set aside again, each credited once (_units_still_out)."""
    lines = [it for it in items or [] if it.condition in _SET_ASIDE_CONDITIONS and it.product_id]
    if not order_id or not lines:
        return [], True
    try:
        stock_repo = get_stock_repository()
    except Exception:  # noqa: BLE001
        stock_repo = None
    if stock_repo is None:
        return [], True
    line_units, named_ids = _order_line_units(order)
    slots = _units_still_out(
        [{"product_id": line.product_id, "order_item_id": line.order_item_id, "line": line}
         for line in lines for _ in range(int(round(line.return_qty)))],
        already_aside, moved_ids, line_units)
    try:
        keys = _return_slot_keys(stock_repo, return_id, "aside", slots, moved_ids)
    except Exception as exc:  # noqa: BLE001 -- unread is never "nothing held"
        logger.warning("[RETURNS] damaged units not set aside, return slots unread: %s", exc)
        return [], False
    used: set = set()
    out: List[Dict[str, Any]] = []
    ok = True
    for slot, key in zip(slots, keys):
        line = slot["line"]
        try:
            sid = _reactivate_original_unit(
                stock_repo, line.product_id, None, order_id, used,
                own_stock_id=line_units.get(str(line.order_item_id or "")),
                named_ids=named_ids,
                return_id=return_id,
                slot=key,
                set_aside={
                    "status": "QUARANTINED",
                    "quarantine_reason": f"CUSTOMER_RETURN_{line.condition}",
                    "quarantine_at": datetime.now(timezone.utc),
                    "quarantine_by": user_id,
                    "quarantine_generation": uuid.uuid4().hex,
                    "quarantine_notes": f"{line.condition.capitalize()}, customer return {return_id}"[:200],
                    "quarantine_label_printed": False,
                },
            )
        except _ClaimLost:
            raise  # taken over: this stale retry writes nothing more (D79)
        except _SlotTaken as taken:  # a concurrent attempt set this piece aside (D45a)
            h = taken.holder
            out.append({"stock_id": str(h.get("stock_id") or h.get("_id")), "store_id": h.get("store_id"),
                        "product_id": line.product_id, "reason": f"CUSTOMER_RETURN_{line.condition}"})
            continue
        except Exception as exc:  # noqa: BLE001
            logger.warning("[RETURNS] damaged unit not set aside: %s", exc)
            ok = False
            continue
        if not sid:
            continue  # no SOLD unit of this bill left for it (a historical import)
        try:
            unit = (_find_stock(stock_repo, {"stock_id": sid}) or [{}])[0]
        except Exception:  # noqa: BLE001 -- the flip landed; only the shop is unknown
            unit = {}
        out.append({"stock_id": sid, "store_id": unit.get("store_id"),
                    "product_id": line.product_id,
                    "reason": f"CUSTOMER_RETURN_{line.condition}"})
        _audit_stock_transition(sid, "SOLD", "QUARANTINED", return_id,
                                unit.get("store_id"), user_id)
        try:
            from ..services import item_events as ie

            ie.record_post_write_event(
                _get_db(), event_type=ie.ItemEventType.QUARANTINE_IN,
                actor_id=user_id or "", stock_id=sid,
                from_state=ie.StockState.SOLD, to_state=ie.StockState.QUARANTINED,
                store_id=unit.get("store_id"), product_id=line.product_id,
                source_type="RETURN", source_id=return_id,
                payload={"quarantine_reason": f"CUSTOMER_RETURN_{line.condition}"},
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[RETURNS] damaged unit ledger row failed: %s", exc)
    return out, ok


def _reason_summary(items: List[ReturnLine]) -> str:
    """Distinct reasons across the returned lines, comma-joined."""
    seen: List[str] = []
    for it in items or []:
        if it.return_qty > 0 and it.reason and it.reason not in seen:
            seen.append(it.reason)
    return ", ".join(seen)


def _matched_unit_serial(stock_repo, product_id, store_id, order_id,
                         own_stock_id=None, named_ids=None) -> Optional[str]:
    """Best-effort lookup of the serial on the SOLD stock unit a return line
    refers to. Mirrors `_reactivate_original_unit`'s most-specific-first search
    (order_id+product+store SOLD, then product+store SOLD) and its unit order
    (_line_unit_first: the line's own unit first). Returns the unit's
    `serial` or None. Pure read, fail-soft -> None."""
    if stock_repo is None or not product_id:
        return None
    base: Dict[str, Any] = {"product_id": product_id, "status": "SOLD"}
    if store_id:
        base["store_id"] = store_id
    try:
        candidates: List[Dict[str, Any]] = []
        if order_id:
            q = dict(base)
            q["order_id"] = order_id
            candidates = stock_repo.find_many(q) or []
        if not candidates:
            candidates = stock_repo.find_many(dict(base)) or []
    except Exception as exc:  # noqa: BLE001
        logger.warning("[RETURNS] serial-match lookup failed: %s", exc)
        return None
    for unit in _line_unit_first(candidates, own_stock_id, named_ids or set()):
        serial = unit.get("serial")
        if serial:
            return str(serial).strip().upper()
    return None


def _consume_serial_override(body: "ReturnCreate", current_user: dict) -> bool:
    """Try to consume a manager-approved RETURN_SERIAL_OVERRIDE approval (E4).

    Returns True only when the E4 engine atomically consumes a valid, single-
    use, not-expired approval of the right action_type. SAFE DEFAULT: any
    missing token, missing engine, or error -> False (the mismatch stays
    blocked). E3w wires the EXISTING E4 `consume_approval` -- it does NOT
    reimplement approvals.

    TODO(E4-FE / #25-#27): expose the approval-request + PIN-approve flow in the
    POS returns UI so the till can mint this token; until then a manager mints
    it via POST /approvals/requests + /approvals/requests/{id}/approve."""
    token = (body.serial_mismatch_override_token or "").strip() or None
    request_id = (body.serial_mismatch_override_request_id or "").strip() or None
    if not token and not request_id:
        return False
    try:
        from ..services.approvals import ApprovalEngine

        engine = ApprovalEngine(db=_get_db())
        res = engine.consume_approval(
            consumed_by=current_user.get("user_id") or "",
            action_type="RETURN_SERIAL_OVERRIDE",
            request_id=request_id,
            approval_token=token,
        )
        return bool(res.get("ok"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[RETURNS] serial-override consume failed: %s", exc)
        return False


def _refuse_if_advance_refunded(order: Dict[str, Any]) -> None:
    """An order whose advance was refunded (or is being refunded) through
    /returns/advance-refund takes no counter return: the money already went
    back, and a return now would refund it twice."""
    if order.get("advance_refund_id"):
        raise HTTPException(
            status_code=409,
            detail=(
                "This order's advance was refunded through 'Refund advance and "
                "cancel', so a return cannot refund it again. Nothing was recorded."
            ),
        )


def _gate_refund_approval_matrix(
    body: "ReturnCreate",
    *,
    net_amount: float,
    store_id: Optional[str],
    entity_id: Optional[str],
    resolved_order_id: Optional[str],
    current_user: dict,
    prior_refunds: float = 0.0,
) -> Optional[str]:
    """F27: enforce the configurable refund approval matrix in FRONT of recording
    the refund. PURE GATE -- it changes NO money math; it only decides whether a
    consumed E4 approval token is required and verifies it.

    ON by default (owner ruling 2026-10-23: a refund above Rs 2,000 by sales /
    cashier staff needs a STORE_MANAGER+ approval). FAILS CLOSED: if the rule
    cannot be resolved the refund is refused (503), never let through.

    When the matrix is ENABLED and the resolved tier is > 0 the caller MUST supply
    a refund_approval_token / _request_id that resolves to a valid, single-use,
    not-expired E4 approval of action_type REFUND_APPROVAL_MATRIX that is bound to
    THIS refund -- the approval's store_id must match and its context.order_id must
    match this order, and its approved amount must be >= this net refund. A
    missing / mismatched / expired token -> HTTPException(403). Separation of
    duties (requester != approver) is enforced at approve-time by the E4 engine
    (REFUND_APPROVAL_MATRIX is a maker-checker action).

    Returns a dict ``{"approval_by", "approval_request_id", "approval_status"}``
    describing the consumed approval (for stamping the return doc), or None when
    no approval was required (gate dark / below floor). ``approval_status`` is
    always "APPROVED" here because the gate only proceeds past a SUCCESSFUL
    consume; a missing / invalid token raises 403 above.
    """
    # Every role the user holds that may refund decides, and the LOWEST tier
    # wins (RBAC is the union of roles): never the order an admin typed them in.
    _roles = [r for r in (current_user.get("roles") or []) if r in _RETURN_ROLES or r == "SUPERADMIN"]
    _roles = _roles or [(current_user.get("roles") or [None])[0]]
    reason = (body.refund_reason
              or next((it.reason for it in body.items
                       if it.return_qty > 0 and it.reason), None))
    running_total = round(float(prior_refunds or 0) + float(net_amount), 2)
    try:
        from ..services.refund_approval_matrix import required_tier_for_refund

        # The tier is decided on everything this order has refunded so far
        # (counter returns AND advance refunds) plus this refund: two Rs 1,500
        # returns on one bill are a Rs 3,000 refund. The approval consumed below
        # still covers THIS refund's amount.
        _sev = {"auto": 0, "admin": 1, "super": 2}
        tiers = [
            required_tier_for_refund(
                int(round(running_total * 100)),  # paise
                reason,
                role,
                store_id=store_id,
                entity_id=entity_id,
            )
            for role in _roles
        ]
        tier = None if None in tiers else min(tiers, key=lambda t: _sev.get(t, 0))
    except Exception as exc:  # noqa: BLE001 - fail CLOSED: an error never lets a refund through
        logger.error("[RETURNS] F27 tier resolve failed; refund refused: %s", exc)
        raise HTTPException(
            status_code=503,
            detail={
                "reason": "REFUND_APPROVAL_UNAVAILABLE",
                "message": (
                    "The refund approval rule could not be checked just now, so "
                    "nothing was recorded. Try again in a minute."
                ),
            },
        )

    if tier is None:
        return None  # gate dark / below the role floor -> no approval required

    token = (body.refund_approval_token or "").strip() or None
    request_id = (body.refund_approval_request_id or "").strip() or None
    if not token and not request_id:
        raise HTTPException(
            status_code=403,
            detail={
                "reason": "REFUND_APPROVAL_REQUIRED",
                "required_tier": tier,
                # The approver sees the BILL's running total, not just this
                # refund: a split refund is exactly what this rule catches.
                "this_refund": round(float(net_amount), 2),
                "prior_refunds": round(float(prior_refunds or 0), 2),
                "running_total": running_total,
                "message": (
                    f"This bill's refunds would reach Rs {running_total:,.2f} "
                    f"(Rs {float(prior_refunds or 0):,.2f} already refunded + "
                    f"Rs {float(net_amount):,.2f} now), which needs a manager's "
                    "approval. A store manager must approve the request, then the "
                    "refund goes through."
                ),
            },
        )

    try:
        from ..services.approvals import ApprovalEngine

        engine = ApprovalEngine(db=_get_db())
        res = engine.consume_approval(
            consumed_by=current_user.get("user_id") or "",
            action_type="REFUND_APPROVAL_MATRIX",
            request_id=request_id,
            approval_token=token,
            amount=float(net_amount),  # token's approved amount must be >= this refund
            expected_store_id=store_id,
            expected_context={"order_id": resolved_order_id} if resolved_order_id else None,
            min_tier=tier,  # F27: the token's approver tier must MEET the matrix tier
        )
    except Exception as exc:  # noqa: BLE001 - a consume error must NOT let the refund through
        logger.warning("[RETURNS] F27 approval consume failed: %s", exc)
        raise HTTPException(
            status_code=403,
            detail={"reason": "REFUND_APPROVAL_INVALID",
                    "message": "Could not validate the refund approval token."},
        )

    if not res.get("ok"):
        raise HTTPException(
            status_code=403,
            detail={
                "reason": "REFUND_APPROVAL_INVALID",
                "error": res.get("error"),
                "required_tier": tier,
                # The screen raises a fresh request with the server's figures.
                "this_refund": round(float(net_amount), 2),
                "prior_refunds": round(float(prior_refunds or 0), 2),
                "running_total": running_total,
                "message": (
                    "The refund approval token is invalid, expired, already "
                    "used, or bound to a different refund."
                ),
            },
        )
    consumed = res.get("request") or {}
    return {
        "approval_by": (consumed.get("reviewed_by") or current_user.get("user_id")),
        "approval_request_id": (consumed.get("request_id") or request_id),
        "approval_status": "APPROVED",
    }


def _normalize_tender(method: Optional[str]) -> str:
    """Canonicalise a payment/refund method for original-tender comparison.
    Folds the common card synonyms together (CARD == CREDIT_CARD == DEBIT_CARD)
    and upper-cases so a cosmetic-case difference never trips the hard-lock."""
    m = (method or "").strip().upper()
    if not m:
        return ""
    if m in ("CARD", "CREDIT_CARD", "DEBIT_CARD", "CREDITCARD", "DEBITCARD"):
        return "CARD"
    if m in ("BANK", "BANK_TRANSFER", "NEFT", "IMPS", "RTGS"):
        return "BANK_TRANSFER"
    return m


def _gate_original_tender(
    body: "ReturnCreate",
    *,
    order: Optional[Dict[str, Any]],
    store_id: Optional[str],
    entity_id: Optional[str],
) -> None:
    """F27 / DECISIONS sec 6: refunds always go back to the ORIGINAL tender.

    When ``refund.original_tender_enforce`` is ON (default True) for this scope
    and the cashier supplied a ``refund_method`` that differs from the order's
    original payment method, reject with 422 TENDER_MISMATCH -- a card sale can
    never be rerouted to a cash refund. Only applies to RETURN (an EXCHANGE/
    CREDIT_NOTE settles to store credit by design). PERMISSIVE / fail-soft: no
    user-chosen method, an unknown original tender (``SOURCE``), or a policy
    read error -> no block (the refund still DEFAULTS to the original method
    downstream). Turn the flag OFF to permit an explicit tender override.
    """
    if body.return_type != "RETURN":
        return
    chosen = (body.refund_method or "").strip()
    if not chosen:
        return  # no override attempted -> defaults to original tender downstream
    try:
        from ..services.policy_engine import get_policy

        scope: Dict[str, Any] = {}
        if store_id:
            scope["store_id"] = store_id
        if entity_id:
            scope["entity_id"] = entity_id
        enforce = bool(get_policy(
            "refund.original_tender_enforce", scope or None, default=True
        ))
    except Exception as exc:  # noqa: BLE001 - fail OPEN (no block) on a policy error
        logger.warning("[RETURNS] F27 tender-enforce policy read failed; no block: %s", exc)
        return
    if not enforce:
        return  # override explicitly permitted by policy

    original = _order_payment_method(order)
    if _normalize_tender(original) == "SOURCE" or not original:
        return  # original tender unknown -> cannot enforce, stay permissive
    if _normalize_tender(chosen) != _normalize_tender(original):
        raise HTTPException(
            status_code=422,
            detail={
                "reason": "TENDER_MISMATCH",
                "original_tender": original,
                "requested_method": chosen,
                "message": (
                    f"Refunds must go back to the original tender "
                    f"({original}). This cannot be changed while "
                    f"'Refund to original tender' is enforced."
                ),
            },
        )


def _guard_return_serial_mismatch(resolved_lines, body: "ReturnCreate",
                                  resolved_order_id, store_id, current_user,
                                  order=None):
    """E3 acceptance #8 (return half): hard-block a serial-mismatched return.

    For each resolved return line that carries a scanned `serial`, compare it to
    the matched SOLD stock unit's `serial`. A MISMATCH -> HTTP 409 with
    `reason=SERIAL_MISMATCH`, UNLESS a manager override is consumed (then the
    return proceeds and `override_by` is recorded on the response of the caller).

    PERMISSIVE: when EITHER serial is absent the check is skipped -- a legitimate
    return is never blocked on missing / dirty serial data. Returns the override
    actor id when an override was consumed (so the caller can stamp it), else
    None. Raises HTTPException(409) on an un-overridden mismatch."""
    # No serialized return line carries a serial -> nothing to compare; skip
    # before touching the stock repo (the common case, fully permissive).
    if not any((getattr(e["ret_line"], "serial", None) or "").strip()
               for e in resolved_lines):
        return None
    try:
        stock_repo = get_stock_repository()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[RETURNS] serial-guard stock repo unavailable: %s", exc)
        return None  # cannot compare -> permissive
    if stock_repo is None:
        return None  # no serialized stock to compare against -> permissive
    line_units, named_ids = _order_line_units(order)
    override_consumed: Optional[bool] = None  # lazy: only consume once if needed
    override_by: Optional[str] = None
    for entry in resolved_lines:
        ret_line = entry["ret_line"]
        orig_line = entry["orig_line"]
        scanned = (getattr(ret_line, "serial", None) or "").strip().upper()
        if not scanned:
            continue  # no till serial -> skip (permissive)
        product_id = orig_line.get("product_id") or ret_line.product_id
        unit_serial = _matched_unit_serial(
            stock_repo, product_id, store_id, resolved_order_id,
            own_stock_id=line_units.get(str(ret_line.order_item_id or "")),
            named_ids=named_ids,
        )
        if not unit_serial:
            continue  # no recorded serial -> skip (permissive)
        if scanned == unit_serial:
            continue  # match -> fine
        # MISMATCH. Allow ONLY a consumed manager override.
        if override_consumed is None:
            override_consumed = _consume_serial_override(body, current_user)
            if override_consumed:
                override_by = current_user.get("user_id")
        if not override_consumed:
            raise HTTPException(
                status_code=409,
                detail={
                    "reason": "SERIAL_MISMATCH",
                    "message": (
                        "Scanned serial does not match the sold unit's serial. "
                        "A manager override is required to proceed."
                    ),
                    "product_id": product_id,
                    "scanned_serial": scanned,
                    "expected_serial": unit_serial,
                },
            )
    return override_by


# ============================================================================
# THE EXCHANGE DOOR IS CLOSED (owner ruling 2026-08-25, lifecycle finding S1)
# ============================================================================
# An exchange put the returned frame back on the shelf (:3152, :3575) and
# settled the price difference at the till -- and never touched the REPLACEMENT
# at all. It was not decremented from stock and no invoice was ever raised for
# it. Every exchange therefore left behind one phantom frame the system still
# believed it owned, plus a real hand-over that reached no revenue figure, no
# GST return and no Tally export. The drawer balanced to the paisa, so nothing
# ever looked wrong.
#
# The ruling is to SHUT THE DOOR rather than half-build the billing -- a half-
# implemented exchange is exactly how this defect was born. Staff take the item
# back as a RETURN and then ring the replacement up as an ordinary sale; both of
# those paths already decrement stock and raise a bill correctly today. An
# exchange that raises a real second bill comes later as its own change, which
# is why the pricing/settlement machinery below is left intact rather than
# deleted.
#
# Closed at the SERVER, not just on the screen: an old browser tab or a direct
# call would otherwise still open the leak. Reading, listing, filtering and
# reversing EXCHANGE records already written is deliberately untouched.
_EXCHANGE_CLOSED_MSG = (
    "Exchanges are switched off. Take the item back as a Return & Refund, "
    "then ring up the replacement as a normal sale at the till -- that way it "
    "leaves stock and the customer gets a bill for it."
)


def _gate_exchange_closed(return_type: Optional[str]) -> None:
    """Refuse an EXCHANGE with an instruction a cashier can act on."""
    if str(return_type or "").strip().upper() == "EXCHANGE":
        raise HTTPException(status_code=400, detail=_EXCHANGE_CLOSED_MSG)


# ============================================================================
# ENDPOINTS
# ============================================================================


def _authorise_order_shop(order: Dict[str, Any], current_user: dict) -> Optional[str]:
    """THE return-side order guard (quote and create): the caller must reach
    the ORDER's shop. An order with no shop on record is HQ-only
    (can_access_store_scoped). Returns the order's store id."""
    order_store_id = order.get("store_id") or order.get("storeId")
    if not can_access_store_scoped(order_store_id, current_user):
        raise HTTPException(
            status_code=403,
            detail="No access to the store this order belongs to.",
        )
    return order_store_id


@router.post("/quote")
async def quote_return(
    body: ReturnCreate = Body(...),
    current_user: dict = Depends(require_roles(*_RETURN_ROLES)),
):
    """AUTHORITATIVE money preview for a return -- no side effects, nothing
    reserved, nothing written.

    The till MUST prefill its refund-tender picker from THIS ``net_refund``
    rather than computing an amount client-side. A client-side gross-up drifted
    from the server on every GST-inclusive sale (the server resolves the billed
    gross from the ORIGINAL order line as (taxable_value + tax_amount)/qty,
    while the till was re-applying GST to an already-inclusive price), so a
    Rs 5,900 refund prefilled as Rs 6,962 and the tender split then 400'd with
    no way for the cashier to recover. Deriving the figure from one server-side
    source makes that class of drift impossible.

    Also echoes the source order's CAPTURED tender breakdown (what each tender
    actually collected, net of prior per-tender refunds) so the till can show
    the cashier what is legitimately refundable per tender instead of guessing
    -- the same figures ``_gate_refund_tenders_against_order`` enforces on POST.
    """
    _gate_exchange_closed(body.return_type)
    order = _resolve_order(body)
    if order is None:
        raise HTTPException(status_code=404, detail="Original order not found")
    # The same shop rule as POST /returns: another shop's order, or one with
    # no shop on record, shows no amount or tender to shop staff.
    _authorise_order_shop(order, current_user)

    active_lines = [ln for ln in body.items if (ln.return_qty or 0) > 0]
    if not active_lines:
        raise HTTPException(status_code=400, detail="No returnable lines supplied")

    resolved_order_id = body.order_id or order.get("order_id")
    # The create's own line rule: never a figure for a line or a quantity the
    # create would refuse (a return made elsewhere since this form opened).
    _returnable_lines(active_lines, order, resolved_order_id)
    priced_lines, gross_refund, refund_round_off = _price_return(
        active_lines, order, resolved_order_id
    )

    restocking_fee = round(float(body.restocking_fee or 0.0), 2)
    if body.return_type == "EXCHANGE":
        restocking_fee = 0.0
    try:
        net_amount = engine.net_refund(gross_refund, restocking_fee)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    settlement = None
    replacement_priced: List[Dict[str, Any]] = []
    if body.return_type == "EXCHANGE":
        # Server-resolved replacement prices (never the client's) -- the same
        # rule as the refund side, because a COLLECT feeds the cash drawer.
        replacement_priced = _resolve_replacement_prices(
            [r.model_dump() for r in body.replacement_items]
        )
        try:
            settlement = engine.exchange_settlement(gross_refund, replacement_priced)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        _gate_exchange_settlement(settlement, replacement_priced, gross_refund)

    # The points-paid part goes back as points: the split covers the rest.
    from .loyalty import points_waived as _points_waived

    points_share = _points_paid_share(order, resolved_order_id, net_amount, strict=False)
    return_value, net_amount = net_amount, round(net_amount - points_share, 2)

    captured = _order_captured_tenders(order)
    non_refundable = _order_non_refundable_tenders(order)
    prior = _prior_refund_tenders(resolved_order_id)
    refundable = {
        t: round(max(captured.get(t, 0.0) - prior.get(t, 0.0), 0.0), 2)
        for t in captured
    }
    # STORE_CREDIT is the substitute for the whole non-refundable pool (gift
    # voucher / loyalty / EMI / credit). Offering it is what makes a part-voucher
    # sale refundable at all -- without it every payload a cashier can build is
    # rejected and the refund is un-completable.
    store_credit_allowance = round(
        max(sum(non_refundable.values()) - prior.get("STORE_CREDIT", 0.0), 0.0), 2
    )
    # Store credit needs a CUSTOMER to hold it. A walk-in sale has none, so
    # offering the tender here produced a dead end: the till built the only
    # split the quote allowed and the POST then failed, naming a remedy that was
    # itself rejected. Withhold the offer instead, and let the un-netted escape
    # path (no refund_tenders) carry the refund.
    _order_customer_id = (order or {}).get("customer_id")
    if store_credit_allowance > 0 and _order_customer_id:
        refundable["STORE_CREDIT"] = store_credit_allowance
    cash_in_refundable_total = round(
        sum(v for k, v in refundable.items() if k in _REFUND_CASH_IN), 2
    )
    # TRUE when a split made only of cash-in tenders CANNOT reach the net refund
    # (a part-voucher sale), so the till must surface WHY and offer the
    # STORE_CREDIT leg / the un-netted escape instead of dead-ending the cashier.
    # The pool must ACTUALLY EXIST. Without this guard a Shopify-paid order
    # (no captured tenders at all) reported cash_in_shortfall True with an EMPTY
    # non_refundable pool, so the till printed an impossible "refund that portion
    # as STORE_CREDIT" instruction AND suppressed the one correct advisory
    # ("record it as cash paid out") on exactly the orders it was written for.
    # A cash-in-only split cannot reach the net refund. This is the ROOT
    # condition; the REASON decides which advisory the till shows.
    _cash_in_cannot_cover = (
        body.return_type == "RETURN"
        and net_amount > 0
        and cash_in_refundable_total + 0.01 < net_amount
    )
    # cash_in_shortfall drives the "refund that portion as STORE_CREDIT" offer,
    # so it requires a pool that ACTUALLY EXISTS and a customer to hold it.
    cash_in_shortfall = (
        _cash_in_cannot_cover
        and round(sum(non_refundable.values()), 2) > 0
        and bool(_order_customer_id)
    )
    return {
        "order_id": resolved_order_id,
        "return_type": body.return_type,
        "gross_refund": gross_refund,
        # The bill's round off this return gives back (0 unless it completes
        # the bill) -- already inside gross_refund / net_refund.
        "round_off": refund_round_off,
        "restocking_fee": restocking_fee,
        # THE authoritative figure the refund-tender split must sum to: the
        # money this return pays (its value less the points-paid part).
        "net_refund": net_amount,
        # The part paid with points, given back as points (never as money).
        "points_paid_share": points_share,
        # D28: True = an admin closed this bill's points; the share is still
        # held back from the money but no points go back automatically.
        "points_waived": points_share > 0 and _points_waived(resolved_order_id),
        "return_value": return_value,
        "gst_breakup": engine.gst_breakup_lines(priced_lines),
        "settlement": settlement,
        # Server-resolved replacement lines + the total they sum to, so the till
        # shows (and the cashier confirms) the SAME figures the settlement used.
        # No client number reaches collect_amount unverified.
        "replacement_items_priced": replacement_priced,
        "replacement_total": round(
            sum(
                float(r.get("quantity") or 0) * float(r.get("unit_price") or 0)
                for r in replacement_priced
            ),
            2,
        ),
        # Per-tender truth for the picker (and what the POST gate enforces).
        "captured_tenders": captured,
        # What the sale took on instruments that cannot come back as cash.
        "non_refundable_tenders": non_refundable,
        "prior_refunds_by_tender": prior,
        "refundable_by_tender": refundable,
        "cash_in_shortfall": cash_in_shortfall,
        # TRUE whenever the server cannot certify a COMPLETE refundable split:
        # no captured payments at all (legacy / imported), a voucher pool the
        # cash tenders cannot cover, OR any other reason the cash-in tenders
        # fall short -- notably gateway + counter-cash (a real supported shape),
        # where BOTH advisories used to stay silent while every payload the till
        # could build was rejected. The till shows the escape banner and the
        # un-netted path rather than disabling the button with no explanation.
        "tenders_unverifiable": (not captured and not non_refundable)
        or _cash_in_cannot_cover,
    }


def _refund_hold_ttl_seconds() -> int:
    return _STALE_CLAIM_SECONDS


# The online refund door's entry in a bill's refund holds (shopify_refund.
# _hold_order_for_online): "shopify:<refund id>". One reservation for both
# doors, so an online refund and a counter return never price one bill at once
# (#1397, Codex round 6).
ONLINE_HOLD_PREFIX = "shopify:"
# The admin invoice-change credit note's and the advance refund's entries
# (bill_money_door): "credit-note:<ledger line id>", "advance:<return id>".
CREDIT_NOTE_HOLD_PREFIX = "credit-note:"
ADVANCE_HOLD_PREFIX = "advance:"


def _live_refund_holds(order_id: str, holds: Dict[str, Any],
                       field: str = "net_refund", own_refund: Optional[str] = None) -> Tuple[Dict[str, Any], float]:
    """(holds still counting, the COMPLETED returns' total of ``field``) -- read together.
    COMPLETED here is _counts_as_refunded (an unfinished online refund too).
    A hold counts only while its return has no COMPLETED doc (the doc's own
    total counts it then). A hold whose money went out is KEPT (marked by
    _keep_order_refund_hold) and never ages out: it stays the record of that
    refund until its doc exists. An un-kept hold younger than a press can run
    counts; an older one is a worker killed before any money moved, and ages
    out instead of blocking the bill forever."""
    documented = 0.0
    done: set = set()
    advance_docs: set = set()
    coll = _returns_coll()
    if coll is not None:
        try:
            for doc in coll.find({"order_id": order_id}, {"_id": 0}):
                if doc.get("advance_refund"):
                    advance_docs.add(doc.get("return_id"))
                if doc.get("advance_refund") and doc.get("status") in ("COMPLETED", "VOIDED"):
                    # The advance door's own record is finished (D85): its hold
                    # ("advance:<id>") no longer counts, even if its release failed.
                    done.add(f"{ADVANCE_HOLD_PREFIX}{doc.get('return_id')}")
                if doc.get("status") == "NOTHING_PAID":
                    done.add(doc.get("return_id"))  # finished, no money: its hold no longer counts
                    continue
                if not _counts_as_refunded(doc, own_refund):
                    continue
                done.add(doc.get("return_id"))
                if doc.get("shopify_refund_id"):
                    # An online refund's claim counts itself: its hold, never twice.
                    done.add(f"{ONLINE_HOLD_PREFIX}{doc.get('shopify_refund_id')}")
                documented += _doc_amount(doc, field)
        except Exception as exc:  # noqa: BLE001 -- fail CLOSED (owner 2026-10-23)
            logger.error("[RETURNS] earlier refunds unreadable for %s: %s", order_id, exc)
            raise HTTPException(
                status_code=503,
                detail="Could not check earlier refunds on this bill - try again. Nothing was recorded.",
            )
    done |= _credit_note_doors_finished([rid for rid, h in (holds or {}).items()
                                         if rid.startswith(CREDIT_NOTE_HOLD_PREFIX) and (h or {}).get("kept")])
    done |= _advance_doors_stopped(order_id, [
        rid for rid, h in (holds or {}).items()
        if rid.startswith(ADVANCE_HOLD_PREFIX) and (h or {}).get("kept")
        and _hold_aged_out({**h, "kept": False}) and rid[len(ADVANCE_HOLD_PREFIX):] not in advance_docs])
    live: Dict[str, Any] = {}
    for rid, h in (holds or {}).items():
        if rid in done or (own_refund and rid == f"{ONLINE_HOLD_PREFIX}{own_refund}"):
            continue
        if _hold_aged_out(h):
            continue
        live[rid] = h
    return live, round(documented, 2)


def _advance_doors_stopped(order_id: str, keys: List[str]) -> set:
    """D85(2): an advance refund's kept hold ("advance:<id>"), older than its
    ttl, with no record of that refund and the bill's advance claim not its
    own: the door stopped after its fence, before its claim or its record.
    It can write nothing from here -- its claim needs its hold (dropped by the
    next door that takes the bill, take_bill_hold) and its record stamp its
    claim (a stale claim is freed by pressing Refund advance again,
    release_stale_advance_claim) -- so the hold counts as finished: no bill
    waits on a developer for it. Fails CLOSED (503)."""
    coll = _orders_coll() if keys else None
    if coll is None:
        return set()
    try:
        order = coll.find_one({"order_id": order_id}) or {}
    except Exception as exc:  # noqa: BLE001
        logger.error("[RETURNS] advance claim unreadable for %s: %s", order_id, exc)
        raise HTTPException(status_code=503, detail=(
            "Could not check earlier refunds on this bill - try again. Nothing was recorded."))
    claim = order.get("advance_refund_id")
    return {k for k in keys if not claim or k != f"{ADVANCE_HOLD_PREFIX}{claim}"}


def _credit_note_doors_finished(keys: List[str]) -> set:
    """The admin credit-note door's kept holds ("credit-note:<line id>")
    whose own record is finished (D85): its ledger line ISSUED / ADJUSTED, or
    VOID and settled (nothing given). Such a hold is left only by a release
    that failed and never counts again -- no bill waits on a person for it. An
    un-kept one is the door still pricing (it ages out by its ttl). Fails
    CLOSED (503) like the returns read."""
    ledger = _ledger_coll() if keys else None
    if ledger is None:
        return set()
    try:
        rows = ledger.find({"entry_id": {"$in": [k[len(CREDIT_NOTE_HOLD_PREFIX):] for k in keys]}})
        return {f"{CREDIT_NOTE_HOLD_PREFIX}{r.get('entry_id')}" for r in rows
                if r.get("type") in (scl.ISSUED, scl.ADJUSTED)
                or (r.get("type") == "VOID" and r.get("void_settled") is not False)}
    except Exception as exc:  # noqa: BLE001 -- fail CLOSED (owner 2026-10-23)
        logger.error("[RETURNS] credit-note lines unreadable for %s: %s", keys, exc)
        raise HTTPException(status_code=503, detail=(
            "Could not check earlier credit notes on this bill - try again. Nothing was recorded."))


def _hold_aged_out(h: Optional[Dict[str, Any]]) -> bool:
    """An UN-kept hold older than its ttl (an online post's or a door's lives
    as long as its credit lock, its "ttl"; a counter return's
    _refund_hold_ttl_seconds): every other door may take the bill over, and
    its holder may no longer write (fence_bill_hold). A kept hold never ages."""
    from api.utils.event_time import parse_event_utc_naive

    h = h or {}
    if h.get("kept"):
        return False
    at = parse_event_utc_naive(h.get("at"))
    ttl = float(h.get("ttl") or _refund_hold_ttl_seconds())
    return at is None or (datetime.now(timezone.utc).replace(tzinfo=None) - at).total_seconds() > ttl


# "Nothing was paid" (Returns > Needs completing) has taken this counter
# return's hold (D85): every fence of its press refuses from here.
NOTHING_PAID_MARK = "nothing_paid"

# --------------------------------------------------------------------------- #
# D95 (#1397): ONE record per counter return, written insert-once under a
# deterministic _id by whoever completes it -- the counter press, or Returns >
# Needs completing ("Cash paid" / "Nothing was paid"). Whoever's insert lands
# OWNS the return; the other writes nothing. No decision reads a mark on the
# bill's hold or the fail-soft uniq_returns_return_id index.
# --------------------------------------------------------------------------- #
# A press whose record Needs completing wrote answers this, never 201, so the
# cash is never handed over twice.
RECORD_TAKEN_MESSAGE = "This return was completed from Needs completing. Do not pay at the counter."
# The press's insert could not be confirmed either way: the identical
# re-press (same Idempotency-Key) settles it.
RECORD_NOT_CONFIRMED_MESSAGE = "Not confirmed. Do not pay yet. Press Return again with the customer here."
# Needs completing found the press's own record: it writes nothing.
COUNTER_COMPLETED_MESSAGE = "The counter completed this return; nothing to do here."
# A record whose stock step is still open, said on the till's done screen.
STOCK_PENDING_NOTE = ("Its units are NOT back in stock yet: press 'Update stock' on this return in "
                      "Returns > History - do not add them by hand")
# Another request holds the stock step right now (if it stops, the next press
# or the hourly sweep finishes it).
STOCK_RUNNING_NOTE = ("Its units are being put back in stock by another request. If 'Update stock' still "
                      "shows on this return in Returns > History in a few minutes, press it - do not add "
                      "them by hand")
# D109(1): a read that failed is said, never shown as "no returns".
HISTORY_UNREADABLE_MESSAGE = "Could not load returns. Retry."
RETURN_UNREADABLE_MESSAGE = "Could not read the return - try again."
# Needs completing wrote the record but not its audit row (D84).
RECORD_AUDIT_AGAIN_MESSAGE = ("The record is saved, but its audit entry could not be written. Press again "
                              "to finish it.")


class RecordUnknown(Exception):
    """The record's insert raised and the record cannot be read back, or
    reads as absent (the insert may still land): nobody may say who owns the
    return yet."""


def record_key(return_id: str) -> str:
    """THE _id every writer of a counter return's record inserts under."""
    return f"ret:{return_id}"


def _insert_record(coll, doc: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """D95(1): THE one insert that decides who owns a return. None: this
    insert landed -- its caller owns the return. Otherwise the record that is
    already there (another writer's, or the caller's own whose acknowledgement
    was lost; a record an older build wrote under another _id reads the same,
    by its return id -- looked for BEFORE the insert too, since it would not
    collide on this _id). RecordUnknown: neither can be said -- D108(1): that
    includes a look that FAILED (nothing is inserted on a guess: the insert
    alone would decide by an index that may not be there)."""
    rid = doc["return_id"]
    try:
        older = coll.find_one({"return_id": rid})
    except Exception as exc:  # noqa: BLE001 -- unknown: nothing is inserted
        logger.error("[RETURNS] record of %s could not be looked for before its insert: %s", rid, exc)
        raise RecordUnknown(rid) from exc
    if older is not None:
        return older
    try:
        coll.insert_one({**doc, "_id": record_key(rid)})
        return None
    except Exception as exc:  # noqa: BLE001 -- a duplicate, or an answer that never came
        try:
            stored = coll.find_one({"return_id": rid})
        except Exception as read_exc:  # noqa: BLE001
            logger.error("[RETURNS] record of %s: insert raised (%s) and it cannot be read back: %s",
                         rid, exc, read_exc)
            raise RecordUnknown(rid) from read_exc
        if stored is None:
            logger.error("[RETURNS] record of %s: insert raised and no record reads back: %s", rid, exc)
            raise RecordUnknown(rid) from exc
        return stored


def _is_counter_record(doc: Optional[Dict[str, Any]]) -> bool:
    """A COMPLETED record the counter press itself wrote (never one Needs
    completing wrote, an online refund's or an advance refund's)."""
    doc = doc or {}
    return (doc.get("status") == "COMPLETED" and not doc.get("recovered")
            and not doc.get("shopify_refund_id") and not doc.get("advance_refund"))


def _replayed(stored: Dict[str, Any]) -> Dict[str, Any]:
    """What Needs completing answers when the return's record is already
    there: it writes nothing (D95(4))."""
    stored = dict(stored)
    stored.pop("_id", None)
    return {**stored, "replayed": True,
            "message": COUNTER_COMPLETED_MESSAGE if _is_counter_record(stored)
            else "This return's record already exists."}


def _stock_lines(items: Any) -> List[Dict[str, Any]]:
    """The returned lines whose units IMS still has to place: a GOOD one goes
    back on the shelf, a DAMAGED or OPENED one is set aside. A line that
    names no stock product (a lens, a service) places nothing."""
    out = []
    for it in items or []:
        d = it if isinstance(it, dict) else it.model_dump()
        cond = str(d.get("condition") or "GOOD").upper()
        try:
            qty = float(d.get("return_qty") or 0)
        except (TypeError, ValueError):
            qty = 0
        if qty > 0 and d.get("product_id") and (cond in _SET_ASIDE_CONDITIONS or restock_engine.should_restock(d)):
            out.append({"product_id": d.get("product_id"), "sku": d.get("sku") or "",
                        "product_name": d.get("product_name") or ""})
    return out


# Closing a blocked-restock task by hand (D122(5), D109(3)): what its 409 / 503 say.
TASK_UNITS_STILL_OUT_MESSAGE = ("This return's units are still NOT back in stock, so this task stays open and has "
                                "changed (open it again to read it). Use the button it names - 'Update stock' on "
                                "the return, or 'Retry stock step' in Needs completing: IMS puts each unit back "
                                "once and closes this task. Do not add them by hand.")
# D122(5) on a STANDING block (no physical shop resolved for an online order,
# or the order unreadable): the task keeps its own cause and action -- the
# 'Update stock' button cannot place these units until that is fixed.
TASK_BLOCKED_STILL_OUT_MESSAGE = ("This return's units are still NOT back in stock, so this task stays open. "
                                  "IMS cannot place them until what the task says is needed is done - do that "
                                  "first. Do not add them by hand.")
CLOSE_NOT_RECORDED_MESSAGE = "The return could not be updated just now - the task stays open. Try again."


async def note_stock_task_closed(return_id: str, current_user: dict, task: Optional[Dict[str, Any]] = None) -> None:
    """A person closes a return's blocked-restock task by hand (the tasks
    router calls this BEFORE the task closes).

    * D122(5): while the return's units are still out, the close is refused
      ONCE (409) and the task is rewritten to name the one action -- press
      Update stock (IMS places each unit once, on its return slot). Nobody is
      asked to check or add a unit by hand, and closing the task never marks
      the stock step as done: the return keeps its label and its button, and
      the hourly sweep still finishes a step that stopped part way.
    * D109(3): the return records who closed its task and when.

    503 when the return cannot be read or written: the task stays open."""
    coll = _returns_coll()
    if coll is None or not return_id:
        return
    try:
        doc = coll.find_one({"return_id": return_id})
    except Exception as exc:  # noqa: BLE001
        logger.error("[RETURNS] return %s unreadable while its task is closed: %s", return_id, exc)
        raise HTTPException(status_code=503, detail=CLOSE_NOT_RECORDED_MESSAGE) from exc
    if not doc:
        return
    if (doc.get("stock_pending") and not doc.get("restock_applied")
            and not ((task or {}).get("payload") or {}).get("close_refused")):
        if not _task_units_not_placed(doc, refused=True):
            raise HTTPException(status_code=503, detail=CLOSE_NOT_RECORDED_MESSAGE)
        raise HTTPException(status_code=409, detail=(
            TASK_BLOCKED_STILL_OUT_MESSAGE if _standing_block(doc) else TASK_UNITS_STILL_OUT_MESSAGE))
    if (doc.get("shopify_refund_id") and not doc.get("restock_applied") and _stock_lines(doc.get("items"))
            and not ((task or {}).get("payload") or {}).get("close_refused")):
        # D122(5) on a Shopify-refund record too (D130(2): never a step left
        # with nobody told -- it has no History label or button): refused
        # once, the task keeps its own cause and action (D129(3)).
        if not _raise_restock_blocked_task(
                return_id, doc.get("order_id"), doc.get("store_id"), _stock_lines(doc.get("items")),
                doc.get("store_id"), refund_id=doc.get("shopify_refund_id"), close_refused=True,
                order_number=doc.get("order_number")):
            raise HTTPException(status_code=503, detail=CLOSE_NOT_RECORDED_MESSAGE)
        raise HTTPException(status_code=409, detail=TASK_BLOCKED_STILL_OUT_MESSAGE)
    try:
        coll.update_one({"return_id": return_id}, {"$set": {
            "stock_task_closed_by": current_user.get("user_id"), "stock_task_closed_at": utc_now_iso()}})
    except Exception as exc:  # noqa: BLE001
        logger.error("[RETURNS] task of %s closed by hand, not recorded: %s", return_id, exc)
        raise HTTPException(status_code=503, detail=CLOSE_NOT_RECORDED_MESSAGE) from exc


_HOLD_LOST = ("This took too long and another refund or return of this bill may have been "
              "booked meanwhile, so NOTHING was issued. Check the bill and try again.")


def fence_bill_hold(coll, order_id: Any, key: str, *, extra: Optional[Dict[str, Any]] = None,
                    repo: Any = None) -> bool:
    """D79 (#1397): THE fence every door passes at the moment it starts to
    write money, credit, restock or a unit change on a bill. In ONE
    compare-and-set (refund_holds_v) its own hold must still be there -- not
    aged out (_hold_aged_out), not dropped by a door that took the bill over
    (take_bill_hold, _reserve_order_refund) -- and it becomes KEPT, so it never
    ages out while the writes run. False: the hold expired or was taken
    over -- the holder writes nothing (a stalled press never turns its old
    allowance into a new kept hold). An already-kept hold passes. A database
    error raises 503 (the caller writes nothing): an unreadable bill is never
    an absent one. No such bill: True for a door (as take_bill_hold), False
    for the counter (``repo``), whose hold was reserved ON the bill. ``repo``:
    the order repository's own read (read_or_raise, never find_by_id, which
    turns an error into None) and compare-and-set (update_if)."""
    for _ in range(8):
        try:
            order = repo.read_or_raise(order_id) if repo is not None else coll.find_one({"order_id": order_id})
        except Exception as exc:  # noqa: BLE001 -- unknown is not "no such bill"
            logger.error("[RETURNS] bill %s unreadable at the fence of %s: %s", order_id, key, exc)
            raise HTTPException(status_code=503, detail=(
                "Could not check this bill just now, so nothing was issued. Try again."))
        if not order:
            return repo is None  # a door: nothing to race; the counter: its hold is gone with the bill
        holds = dict(order.get("refund_holds") or {})
        mine = holds.get(key)
        if not mine or _hold_aged_out(mine) or mine.get(NOTHING_PAID_MARK):
            # Gone, aged out, or taken by "Nothing was paid" (D85): write nothing.
            return False
        holds[key] = {**mine, **(extra or {}), "kept": True}
        version = order.get("refund_holds_v")
        sets = {"refund_holds": holds, "refund_holds_v": int(version or 0) + 1}
        if repo is not None:
            if repo.update_if(order_id, {"refund_holds_v": version}, sets):
                return True
            continue
        res = coll.update_one({"order_id": order_id, "refund_holds_v": version}, {"$set": sets})
        matched = getattr(res, "matched_count", None)
        if getattr(res, "modified_count", 0) if matched is None else matched:
            return True
    raise HTTPException(status_code=503, detail="Too many refunds on this bill at once - nothing was issued. Try again.")


_ANOTHER_RETURN_RUNNING = "Another return of this bill is being processed - try again. Nothing was recorded."


def take_bill_hold(coll, order_id: Any, key: str, amount: float, *, door: str,
                   ttl: Optional[float] = None) -> bool:
    """THE one reservation every door that gives money back on a bill takes
    (#1397, Codex round 6/7): the online refund post ("shopify:<refund id>"),
    the admin invoice-change credit note ("credit-note:<line id>") and the
    advance refund ("advance:<return id>") put an entry in the bill's
    refund_holds, on the SAME compare-and-set (refund_holds_v) every counter
    return reserves through (_reserve_order_refund), BEFORE they price what
    the bill still owes, and drop it (drop_bill_hold) only once their own
    record counts. A counter return pressed meanwhile is refused (a ``door``
    hold), and a door never prices beside another un-kept hold or a door's
    kept one: False -- book nothing, try again. A KEPT counter hold (its money
    went out) is no refusal: every reader counts it. No such bill: True
    (nothing to race)."""
    try:
        for _ in range(8):
            order = coll.find_one({"order_id": order_id})
            if not order:
                return True
            holds = dict(order.get("refund_holds") or {})
            # Another un-kept hold refuses, and so does a door fenced mid-write
            # (its hold KEPT, fence_bill_hold) until its record counts; the
            # returns are read (to drop finished or aged ones) only when there is one.
            # So does a counter return fenced mid-write (KEPT "writing", its
            # units claimed, its money not yet out): a door never prices on a
            # claim that may still be given back (D79).
            others = {rid: h for rid, h in holds.items()
                      if rid != key and (not (h or {}).get("kept") or (h or {}).get("door")
                                         or ((h or {}).get("writing") and not (h or {}).get("money_out")))}
            if others and _live_refund_holds(order_id, others)[0]:
                return False
            # Taking the bill over drops every hold here no longer live: an
            # un-kept one (aged out, or its record counts) -- a stalled holder
            # that wakes finds it gone and writes nothing (fence_bill_hold,
            # D79) -- and a door's kept one whose record counts (its release
            # failed), as _reserve_order_refund drops it too.
            for rid in others:
                holds.pop(rid, None)
            version = order.get("refund_holds_v")
            holds[key] = {"amount": round(float(amount or 0), 2), "at": utc_now_iso(), "door": door,
                          **({"ttl": ttl} if ttl else {})}
            res = coll.update_one({"order_id": order_id, "refund_holds_v": version},
                                  {"$set": {"refund_holds": holds, "refund_holds_v": int(version or 0) + 1}})
            matched = getattr(res, "matched_count", None)
            if getattr(res, "modified_count", 0) if matched is None else matched:
                return True
    except Exception:  # noqa: BLE001 -- unreadable (incl. the 503 of _live_refund_holds): busy
        logger.warning("[RETURNS] refund hold %s not taken for %s", key, order_id, exc_info=True)
    return False


def drop_bill_hold(coll, order_id: Any, key: str) -> None:
    """Drop a door's hold. A release that fails: an un-kept hold ages out (its
    ttl); a kept one (fenced) is dropped by the next door or counter return
    that takes the bill once its record counts, else the stuck-hold sweep
    raises a task (sweep_stuck_return_holds)."""
    try:
        for _ in range(8):
            order = coll.find_one({"order_id": order_id}) or {}
            holds = dict(order.get("refund_holds") or {})
            if key not in holds:
                return
            holds.pop(key)
            version = order.get("refund_holds_v")
            res = coll.update_one({"order_id": order_id, "refund_holds_v": version},
                                  {"$set": {"refund_holds": holds, "refund_holds_v": int(version or 0) + 1}})
            matched = getattr(res, "matched_count", None)
            if getattr(res, "modified_count", 0) if matched is None else matched:
                return
    except Exception:  # noqa: BLE001
        logger.warning("[RETURNS] refund hold %s not released for %s", key, order_id, exc_info=True)


_BILL_BUSY = ("Another refund, return or credit note of this bill is being processed - try again "
              "in a minute. Nothing was issued.")


@contextmanager
def bill_money_door(db, coll, order_id: Any, key: str, amount: float, *, door: str):
    """A door that gives money back on a bill outside the counter and the
    online post (the admin credit note, the advance refund): the online
    post's credit lock, then the shared hold (take_bill_hold), for as long as
    it prices and books. Busy: 409, nothing issued. Yields the door's fence:
    called right before its first write (fence_bill_hold, D79) -- a press
    whose hold aged out or was taken over meanwhile gets 409 and writes
    nothing."""
    from ..services.shopify_refund import _CLAIM_STALE_SECONDS, _lock_order_credit, _unlock_order_credit

    locked, token = _lock_order_credit(db, order_id) if db is not None else (True, None)
    if not locked:
        raise HTTPException(status_code=409, detail=_BILL_BUSY)
    held = False

    def fence() -> None:
        if coll is not None and not fence_bill_hold(coll, order_id, key):
            raise HTTPException(status_code=409, detail=_HOLD_LOST)

    try:
        held = coll is None or take_bill_hold(coll, order_id, key, amount, door=door, ttl=_CLAIM_STALE_SECONDS)
        if not held:
            raise HTTPException(status_code=409, detail=_BILL_BUSY)
        yield fence
    finally:
        if held and coll is not None:
            drop_bill_hold(coll, order_id, key)
        if db is not None:
            _unlock_order_credit(db, order_id, token)


def bill_room_left(db, order: Dict[str, Any]) -> Optional[float]:
    """What a correction note may still give back on this bill: what was paid
    -- or, on a bill not fully paid yet that no return has paid back on, what
    was billed (the note lowers what is still owed; staff steps unchanged) -- less everything every door already
    gave back on it (the online door's reader, which counts counter returns,
    kept holds, online refunds and earlier notes alike). None when the bill
    tracks no payment. Read under bill_money_door."""
    from ..services.shopify_refund import _given_back_elsewhere

    paid = refundable_ceiling(order, include_credit_notes=False)
    if paid is None or db is None:
        return None
    back = _given_back_elsewhere(db, order, "")
    if back is None:
        raise HTTPException(status_code=503, detail=(
            "Could not check this bill's earlier refunds - try again. Nothing was issued."))
    # Once a return or refund paid money back on the bill (goods came back),
    # the note is capped by what was PAID (#1397 round 8): the billed figure
    # let a note give back more than the cash taken while the returned item's
    # balance stayed owed.
    returned = _sum_prior_refunds(order.get("order_id"), strict=True) > 0.01 or any(
        (h or {}).get("kept") for h in (order.get("refund_holds") or {}).values())
    cap = paid if returned else max(paid, _order_billed_total(order))
    return round(cap - back["given"], 2)


def _reserve_order_refund(order_id: Optional[str], net_amount: float, return_id: str,
                          bill: Optional[Dict[str, Any]] = None, idem_key: str = "") -> Tuple[float, bool, float]:
    """Reserve this refund on the ORDER, atomically, BEFORE the over-refund
    cap and the Rs 2,000 approval rule decide (PR #1264): two returns fired at
    once each read the other's refund, so neither can dodge the rule or the
    cap. Each return holds its own entry in ``refund_holds`` (compare-and-set
    on ``refund_holds_v``); the prior total is the COMPLETED returns plus the
    live holds of returns still being written. The hold also carries this
    return's points-paid share, priced in the same compare-and-set
    (_points_paid_share), so a return pressed alongside it never holds the
    same points back again (#1397 round 7). Returns (prior total, reserved?,
    points-paid share). Released by _release_order_refund when the return
    fails; a hold whose worker died ages out (_live_refund_holds). A
    repository without compare-and-set (test doubles) reads the documented
    sum only, and prices the share from ``bill``.

    ``idem_key``: the press's Idempotency-Key, CLAIMED here once -- the hold
    carries it, and a second request of the same press that finds a live hold
    with its key is refused in this compare-and-set (two identical requests
    arriving together each recorded a return)."""
    documented = _sum_prior_refunds(order_id, strict=True)
    repo = get_order_repository()
    update_if = getattr(repo, "update_if", None) if repo is not None else None
    if not order_id or not callable(update_if) or getattr(repo, "collection", None) is None:
        return documented, False, _points_paid_share(bill, order_id, net_amount, strict=True)
    for _ in range(8):
        order = repo.find_by_id(order_id) or {}
        version = order.get("refund_holds_v")
        live, documented = _live_refund_holds(order_id, order.get("refund_holds") or {})
        prior = round(documented + sum(float(h.get("amount") or 0) for h in live.values())
                      + _shopify_money_off_returns(order_id, strict=True), 2)
        # A kept hold of a nothing-paid return is still there only while its
        # give-backs are unfinished: never counted, never dropped (its marks
        # are the trace).
        unfinished = _nothing_paid_ids(order_id)
        keep = {rid: h for rid, h in (order.get("refund_holds") or {}).items()
                if rid not in live and (rid in unfinished or "*" in unfinished) and (h or {}).get("kept")}
        # Another door (online refund, admin credit note, advance refund) is
        # pricing this bill right now: wait for it, on every bill -- its units
        # are not claimed on the line, so the same line could be paid twice
        # (#1397 round 7).
        if any(rid != return_id and (h or {}).get("door") for rid, h in live.items()):
            raise HTTPException(status_code=409, detail=_ANOTHER_RETURN_RUNNING)
        if _points_paid(order) > 0 and any(rid != return_id for rid in live):
            # One return at a time on a points-paid bill (#1397): a return that
            # fails after reserving releases its hold, and one priced beside it
            # would then pay the points part again.
            raise HTTPException(status_code=409, detail=_ANOTHER_RETURN_RUNNING)
        if idem_key and any(rid != return_id and (h or {}).get("idempotency_key") == idem_key
                            for rid, h in live.items()):
            # Another request of THIS press is still writing: one press, one
            # return. Its re-press replays the record once it has landed.
            raise HTTPException(status_code=409, detail=_ANOTHER_RETURN_RUNNING)
        share = _points_paid_share(order, order_id, net_amount, strict=True)
        live[return_id] = {"amount": round(float(net_amount), 2), "at": utc_now_iso(),
                           "points_paid_share": share, **({"idempotency_key": idem_key} if idem_key else {})}
        if update_if(order_id, {"refund_holds_v": version},
                     {"refund_holds": {**keep, **live}, "refund_holds_v": int(version or 0) + 1}):
            return prior, True, share
    raise HTTPException(status_code=503, detail="Too many refunds on this bill at once - nothing was recorded. Try again.")


def _nothing_paid_ids(order_id: Optional[str]) -> set:
    coll = _returns_coll()
    if coll is None or not order_id:
        return set()
    try:
        return {d.get("return_id") for d in coll.find({"order_id": order_id, "status": "NOTHING_PAID"})}
    except Exception:  # noqa: BLE001 -- unreadable: keep every kept hold (never drop a trace)
        return {"*"}


def _claimed_line(rl: Dict[str, Any]) -> Dict[str, Any]:
    """A claimed return line as the hold and the credit line keep it: what
    Needs completing gives back (item, qty, token) and what a record
    completed there restocks (retry_restock: the unit's condition and the
    press's restock choice)."""
    ret = rl["ret_line"]
    return {"item_id": rl["orig_line"].get("item_id") or rl["orig_line"].get("id"),
            "product_id": rl["orig_line"].get("product_id"), "qty": float(ret.return_qty),
            "token": rl["token"], "sku": ret.sku, "product_name": ret.product_name,
            # The IMS product the press restocks (an online line keeps
            # Shopify's id as its product_id).
            "ims_product_id": ret.product_id,
            "condition": ret.condition, "restock": ret.restock,
            # A piece taken off the invoice: its claim is on the bill's removed
            # lines (_line_array), and every give-back finds it there.
            **({"removed_from_bill": True} if rl["orig_line"].get("removed_from_bill") else {})}


def _hold_taken(order_id: Optional[str], return_id: Optional[str]) -> bool:
    """The press's own hold is gone from the bill or taken by "Nothing was
    paid" (an unreadable bill reads as not taken: the caller's own refusal
    stands)."""
    coll = _orders_coll() if order_id and return_id else None
    if coll is None:
        return False
    try:
        order = coll.find_one({"order_id": order_id}) or {}
    except Exception:  # noqa: BLE001
        return False
    mine = (order.get("refund_holds") or {}).get(return_id)
    return not mine or bool(mine.get(NOTHING_PAID_MARK))


def _keep_order_refund_hold(order_id: Optional[str], return_id: Optional[str], *,
                            amount: Optional[float] = None, extra: Optional[Dict[str, Any]] = None,
                            fence: bool = False) -> None:
    """The money went out (or is about to): the hold becomes the refund's
    record until its doc lands -- it never ages out from here
    (_live_refund_holds). ``amount``: re-create a hold that aged out (the
    reconciler finishing a return's credit). ``extra``: fields stamped on it
    (the unsaved doc, for Returns > Complete record). ``fence``: the press
    itself, about to move money -- its hold must still be its own and live
    (fence_bill_hold, D79), else 409 and nothing is issued."""
    repo = get_order_repository()
    if not order_id or not return_id or repo is None or not callable(getattr(repo, "update_if", None)):
        return
    if fence:
        if not fence_bill_hold(None, order_id, return_id, extra=extra, repo=repo):
            logger.error("[RETURNS] refund hold %s on %s expired or taken over: nothing issued",
                         return_id, order_id)
            raise HTTPException(status_code=409, detail=_HOLD_LOST)
        return
    for _ in range(8):
        order = repo.find_by_id(order_id) or {}
        holds = dict(order.get("refund_holds") or {})
        if return_id not in holds:
            if amount is None:
                return
            holds[return_id] = {"amount": round(float(amount), 2), "at": utc_now_iso()}
        holds[return_id] = {**holds[return_id], **(extra or {}), "kept": True}
        if repo.update_if(order_id, {"refund_holds_v": order.get("refund_holds_v")},
                          {"refund_holds": holds, "refund_holds_v": int(order.get("refund_holds_v") or 0) + 1}):
            return
    logger.error("[RETURNS] refund hold %s on %s NOT kept", return_id, order_id)


def _release_order_refund(order_id: str, return_id: str) -> bool:
    """Give back a hold whose return was not recorded. True when it is gone
    (an un-kept hold whose release is lost ages out; a KEPT one never does --
    it then shows in Needs completing)."""
    repo = get_order_repository()
    try:
        for _ in range(8):
            order = repo.find_by_id(order_id) or {}
            holds = dict(order.get("refund_holds") or {})
            if return_id not in holds:
                return True
            holds.pop(return_id)
            if repo.update_if(order_id, {"refund_holds_v": order.get("refund_holds_v")},
                              {"refund_holds": holds, "refund_holds_v": int(order.get("refund_holds_v") or 0) + 1}):
                return True
    except Exception as exc:  # noqa: BLE001 -- never hide the return's own error
        logger.error("[RETURNS] refund hold %s on %s not released: %s", return_id, order_id, exc)
        return False
    logger.error("[RETURNS] refund hold %s on %s NOT released", return_id, order_id)
    return False


def _task_step_lost(return_id: Optional[str], step: str, detail: Dict[str, Any], store_id: Optional[str] = None) -> None:
    """A give-back whose act failed after its mark: never silent -- one P1
    task per return and step, for a person."""
    try:
        from ..dependencies import get_task_repository
        from ..services.task_triggers import create_system_task

        create_system_task(
            get_task_repository(),
            title=f"Return {return_id}: a give-back did not finish ({step})",
            description=(f"Return {return_id}: the step '{step}' was claimed but its write failed, so it is "
                         "not retried by itself. Check the bill's returned units (and its refund hold) and fix "
                         f"them by hand. Details: {detail}"),
            priority="P1",
            category="Accounts",
            store_id=store_id,
            dedupe_ref=f"return_step_lost:{return_id}:{step}",
            extra={"link": f"/returns?panel=needs-completing&return={return_id}",
                   "payload": {"return_id": return_id, "step": step, **detail}},
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("[RETURNS] step-lost task not raised for %s/%s: %s", return_id, step, exc)


def _disposition_lines(items) -> list:
    """Each returned line's identity, qty and what happens to the piece
    (condition, restock, scanned serial). Reads a ReturnLine or a saved
    return's stored line dict alike; a stored line missing a field holds the
    ReturnLine default it was recorded under."""
    out = []
    for it in items or []:
        d = it if isinstance(it, dict) else it.model_dump()
        qty = float(d.get("return_qty") or 0)
        if qty > 0:
            out.append((str(d.get("order_item_id") or d.get("product_id") or ""), round(qty, 4),
                        str(d.get("condition") or "GOOD"), bool(d.get("restock", True)),
                        str(d.get("serial") or "").strip()))
    return sorted(out)


def _return_fingerprint(body: "ReturnCreate", legacy: bool = False) -> str:
    """What one press of the Returns screen asked for: a reused
    Idempotency-Key carrying other content is refused, never replayed.

    ``legacy=True`` is the formula saved before #1381 (identity + qty only):
    a return saved under it is matched by _replay_matches, which also checks
    the disposition against the saved return's own lines."""
    import hashlib
    import json as _json

    # Condition, restock and the scanned serial decide what happens to the
    # piece, so a changed disposition under the same key is a different press.
    lines = _disposition_lines(body.items)
    if legacy:
        lines = [ln[:2] for ln in lines]
    tenders = sorted((str(t.method or ""), round(float(t.amount or 0), 2)) for t in (body.refund_tenders or []))
    raw = _json.dumps([body.order_id or body.order_number, body.return_type,
                       round(float(body.restocking_fee or 0), 2), lines, tenders])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _replay_matches(existing: Dict[str, Any], body: "ReturnCreate") -> bool:
    """Is this press the one the saved return recorded? A current-format
    fingerprint answers alone; an old-format one (saved before the disposition
    joined it) must ALSO find the retry's condition / restock / serial on the
    saved return's own lines -- the old hash alone cannot tell them apart."""
    saved = existing.get("idempotency_fingerprint")
    if saved is None or saved == _return_fingerprint(body):
        return True
    return (saved == _return_fingerprint(body, legacy=True)
            and _disposition_lines(existing.get("items")) == _disposition_lines(body.items))


@router.post("", status_code=201)
@router.post("/", status_code=201)
async def create_return(
    body: ReturnCreate = Body(...),
    current_user: dict = Depends(require_roles(*_RETURN_ROLES)),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
):
    """Create a customer return / exchange / credit-note (see _create_return).
    A refund reservation taken on the order is released whenever the return
    fails before it is recorded."""
    held: Dict[str, Any] = {}
    try:
        return await _create_return(body, current_user, idempotency_key, held)
    except BaseException:
        if held.get("unclear") or held.get("money_out"):
            # The credit may have landed, or it did (money_out): the hold and
            # the approval stay spent -- released only by a person (Returns >
            # Needs completing), never automatically.
            raise
        # Nothing moved: the units this press claimed go back and the
        # credit-note number it took is written off -- each ONCE, on THE one
        # set of give-back marks (_give_back). A step that could not be done
        # (or whose claim's outcome is unknown) raises a P1 task and KEEPS the
        # hold: the trace is never deleted, and the return shows in Needs
        # completing, where "Nothing was paid" finishes it.
        rid, hoid = held.get("return_id"), held.get("order_id")
        claimed = held.pop("claimed", None) or []
        number = held.pop("credit_note_number", None)
        acts: Dict[str, Any] = {}
        if claimed:
            acts["claims_released"] = lambda: all([_release_returnable_qty(oid, orig_line, qty, token=tok)
                                                   for oid, orig_line, qty, tok in claimed])
        if number:
            acts["number_written_off"] = lambda: _record_unused_credit_note(
                number, {"order_id": hoid, "store_id": held.get("store_id")}, rid or "", current_user,
                "return not recorded")
        try:
            done = _give_back(hoid, rid, held.get("store_id"), acts, finisher=False, sole_owner=True)
        except Exception as exc:  # noqa: BLE001 -- never hide the return's own error
            logger.error("[RETURNS] give-backs of %s not finished: %s", rid, exc)
            done = False
        if rid:
            if done:
                _release_order_refund(hoid, rid)
            else:
                # Kept WITH its facts: "Nothing was paid" knows which units
                # and which number to give back (money review 17).
                _keep_order_refund_hold(hoid, rid, extra={
                    "lines": [{"item_id": orig_line.get("item_id") or orig_line.get("id"),
                               "product_id": orig_line.get("product_id"), "qty": qty, "token": tok,
                               **({"removed_from_bill": True} if orig_line.get("removed_from_bill") else {})}
                              for _oid, orig_line, qty, tok in claimed],
                    "note_number": number, "store_id": held.get("store_id")})
        if held.get("approval_request_id"):
            # The approval this failed return spent is given back, not burned.
            try:
                from ..services.approvals import ApprovalEngine

                ApprovalEngine(db=_get_db()).release_consumption(
                    held["approval_request_id"], consumed_by=current_user.get("user_id") or "")
            except Exception as exc:  # noqa: BLE001
                logger.error("[RETURNS] approval %s not released: %s", held["approval_request_id"], exc)
        raise


async def _return_removed_goods(
    body: "ReturnCreate",
    order: Dict[str, Any],
    order_id: Optional[str],
    store_id: Optional[str],
    resolved: List[Dict[str, Any]],
    current_user: dict,
    idem_key: str,
    idem_fingerprint: Optional[str],
    held: Dict[str, Any],
    serial_override_by: Optional[str] = None,
) -> Dict[str, Any]:
    """A physical piece comes back that an edit had already taken off this bill (a
    revised invoice on a parcel). The revision took it off what the customer owes,
    so the return moves goods only: no refund, no credit note, no tax reversal, no
    points reversal. The unit stayed SOLD to this bill for exactly this; the stock
    step frees it once.

    THE counter press's protocol, not a second one (D95, D122): the Rs 0 refund
    hold on the bill is the press's intent and claims its key; the key is read
    again under it; the unit claim is fenced on that hold (D79/D85) and on the
    bill's removed lines (_line_array); the hold is KEPT with the press's facts
    (goods_only) before the record; the ONE insert (_own_record_or_refuse)
    decides who owns the return; only then does THE stock step place the piece
    (_finish_press). An unconfirmed insert is 503 and its identical re-press makes
    the same insert (_unconfirmed_press_doc); Needs completing finishes a press
    that stopped."""
    _refuse_while_a_return_settles(order, order_id)
    return_id = generate_return_id()
    _prior, reserved, _share = _reserve_order_refund(order_id, 0.0, return_id, bill=order, idem_key=idem_key)
    if reserved:
        held.update(order_id=order_id, return_id=return_id)
        replay = _recorded_press(idem_key, body, current_user)
        if replay:
            _release_order_refund(order_id, return_id)
            return _replay_answer(replay)
        fresh_idx = _order_line_index(get_order_repository().find_by_id(order_id) or order, with_removed=True)
        for rl in resolved:
            _refuse_over_return(order_id, rl["ret_line"],
                                _resolve_original_line(rl["ret_line"], fresh_idx) or rl["orig_line"])
    for idx, rl in enumerate(resolved):
        rl["token"] = f"{return_id}:{idx}"
    _keep_order_refund_hold(order_id, held.get("return_id"), fence=True, extra={
        "writing": True, "store_id": store_id, "lines": [_claimed_line(rl) for rl in resolved]})
    taken: List[Dict[str, Any]] = []
    for rl in resolved:
        if not _claim_returnable_qty(order_id, rl["orig_line"], float(rl["ret_line"].return_qty),
                                     token=rl["token"], hold_key=held.get("return_id")):
            for done in taken:
                _release_returnable_qty(order_id, done["orig_line"], float(done["ret_line"].return_qty),
                                        token=done["token"])
            if _hold_taken(order_id, held.get("return_id")):
                raise HTTPException(status_code=409, detail=_HOLD_LOST)
            raise HTTPException(status_code=409, detail=(
                "This piece was just returned by another transaction. Reload the bill and check."))
        taken.append(rl)
    # Every error from here until the record's insert gives these back (create_return).
    held["claimed"] = [(order_id, d["orig_line"], float(d["ret_line"].return_qty), d["token"]) for d in taken]
    held["store_id"] = store_id
    # The lines as the record and THE stock step read them: Rs 0, the sale's
    # identity (_returnable_lines already gave each its bill line and stock product).
    lines = [rl["ret_line"].model_copy(update={"unit_price": 0.0, "gst_rate": 0.0}) for rl in resolved]
    customer_id = order.get("customer_id") or order.get("customerId")
    # From here the press owns its outcome (no give-back): the hold is KEPT with
    # its Rs 0 facts and its key, so Needs completing can finish it and the
    # identical re-press is refused there, never recorded twice.
    if held.get("return_id"):
        _keep_order_refund_hold(order_id, return_id, fence=True, extra={
            "lines": [_claimed_line(d) for d in taken],
            "tenders": None, "note_number": None, "store_id": store_id, "return_type": body.return_type,
            "net_amount": 0.0, "points_paid_share": 0.0, "gross_refund": 0.0, "restocking_fee": 0.0,
            "round_off": 0.0, "gst_view": {}, "order_number": order.get("order_number"),
            "customer_id": customer_id, "goods_only": True,
            "idempotency_key": idem_key or None, "idempotency_fingerprint": idem_fingerprint,
            "money_out": True,
        })
    held["money_out"] = True
    doc: Dict[str, Any] = {
        "return_id": return_id,
        "order_id": order_id,
        "order_number": order.get("order_number"),
        "historical": bool(order.get("historical")),
        "customer_id": customer_id,
        "customer_name": order.get("customer_name") or "",
        "store_id": store_id,
        "return_type": body.return_type,
        "goods_only": True,
        "items": [ln.model_dump() for ln in lines],
        "replacement_items": [],
        "returned_value": 0.0,
        "gross_refund": 0.0,
        "round_off": 0.0,
        "restocking_fee": 0.0,
        "net_refund": 0.0,
        "points_paid_share": 0.0,
        "gst_breakup": None,
        "credit_note_number": None,
        "refund_amount": 0.0,
        "refund_method": None,
        "refund_tenders": None,
        "collect_method": None,
        "drawer_auto_netted": False,
        "credit_amount": 0.0,
        "collect_amount": None,
        "settlement": None,
        "restocked": [],
        "restock_applied": False,
        "restock_stock_ids": [],
        "stock_pending": bool(_stock_lines(lines)),
        "processing_store_id": current_user.get("active_store_id"),
        "quarantined_stock_ids": [],
        "restock_store_id": None,
        "restock_store_ids": [],
        "restock_store_redirected_from": None,
        "restock_store_reason": None,
        "credit_entry": None,
        "status": "COMPLETED",
        # Nothing was refunded, so the bill's points are not reversed (the edit
        # that took the piece off already re-gated them): never flagged.
        "loyalty_reversal_failed": False,
        "reason_summary": _reason_summary(lines),
        "approval_note": body.approval_note or "",
        "serial_override_by": serial_override_by,
        "created_by": current_user.get("user_id"),
        "created_by_name": current_user.get("full_name", current_user.get("username", "")),
        "created_at": utc_now_iso(),
        "idempotency_key": (idem_key or None),
        "idempotency_fingerprint": idem_fingerprint,
        "press_token": uuid.uuid4().hex,
        "audited": False,
    }
    billed_and_removed = _with_removed_lines(order)
    coll = _returns_coll()
    if coll is not None:
        await _own_record_or_refuse(coll, doc, held, lines, billed_and_removed, current_user)
    return await _finish_press(coll, doc, lines, billed_and_removed, current_user)


async def _create_return(body: "ReturnCreate", current_user: dict, idempotency_key, held: Dict[str, Any]):
    """Create a customer return / exchange / credit-note.

    Money is RECORDED, never executed. Returns the new return_id plus the
    computed amounts for the chosen return_type.

    POS-14: supports an optional ``Idempotency-Key`` header. When a non-empty
    key is supplied and a return with that key already exists in the
    ``returns`` collection, the EXISTING return_id is returned without
    duplicating the financial record. A lookup that cannot be read is never
    "no earlier press" (503, _recorded_press), and the key is claimed once on
    the bill's hold (_reserve_order_refund), so one press records one return.
    """
    # Before ANYTHING else -- an EXCHANGE must not even replay an idempotency
    # key, because the door it would replay through is shut.
    _gate_exchange_closed(body.return_type)
    # POS-14: idempotency guard -- look for an existing return with this key.
    # isinstance guard: when this endpoint is called directly (unit tests), the
    # default is the FastAPI Header(...) object, not a str -- don't .strip() it.
    idem_key = idempotency_key.strip() if isinstance(idempotency_key, str) else ""
    # Of the press AS SENT: taken before its lines take the sale's identity
    # (_returnable_lines), so a retry of the same press matches it.
    idem_fingerprint = _return_fingerprint(body) if idem_key else None
    replay = _recorded_press(idem_key, body, current_user)
    if replay:
        return _replay_answer(replay)

    # Accounting period lock: cannot create returns in a closed month.
    # IST audit: lock against the IST business day, not the UTC day --
    # date.today() on Railway (UTC) is yesterday between 00:00-05:30 IST,
    # which falsely blocked returns for 5.5h on the 1st after a month-lock.
    db = _get_db()
    if db is not None:
        from .finance import check_period_locked
        from ..utils.ist import ist_today
        check_period_locked(db, ist_today())

    active_lines = [it for it in body.items if it.return_qty > 0]
    if not active_lines:
        raise HTTPException(
            status_code=400, detail="Select at least one item to return"
        )

    order = _resolve_order(body)

    # 0. QUANTITY INTEGRITY (the over-refund guard). A return must trace to a
    #    real original sale line, and the returned qty can never exceed what is
    #    still returnable (purchased - already_returned). This blocks both the
    #    "return_qty 100 on a qty-1 line" over-refund AND the "submit the same
    #    return 3x" repeat over-refund. Applies to RETURN / CREDIT_NOTE /
    #    EXCHANGE alike. Two layers, mirroring the voucher redeem:
    #      (a) a pre-validation scan over prior `returns` -> clear 400 with the
    #          cumulative cap, and the only guard in DB-less / no-atomic mode;
    #      (b) an atomic find_one_and_update claim on the order line's remaining
    #          returnable qty -> closes the concurrent double-submit race.
    #    We must resolve the order to do (a)+(b); an unresolvable order or line
    #    is a hard 400 -- we never blind-refund.
    if order is None:
        raise HTTPException(
            status_code=400,
            detail=(
                "Original order could not be resolved -- a return must reference "
                "the order it is against (order_id or order_number)."
            ),
        )

    # IDOR guard (P1): the refund's store is DERIVED FROM THE RESOLVED ORDER, not
    # from the user-supplied body.store_id -- otherwise a store-scoped role could
    # refund ANOTHER store's order (and/or book the refund into a third store).
    # _resolve_order fetches by id/number with no ownership check, so we authorise
    # the caller against the ORDER's store here. HQ roles (SUPERADMIN/ADMIN) pass
    # via can_access_store_scoped.
    order_store_id = _authorise_order_shop(order, current_user)
    # If the client supplied a store_id, it MUST equal the order's store -- a
    # mismatch is a mis-book attempt (refund one store's sale into another).
    if body.store_id and str(body.store_id) != str(order_store_id):
        raise HTTPException(
            status_code=403,
            detail=(
                "store_id does not match the order's store; a return is booked "
                "into the store the original order belongs to."
            ),
        )
    # The refund's store is the ORDER's store (never the client value). Fall back
    # to validate_store_access only when the order has no store stamp (legacy
    # doc) -- that still authorises the caller and never trusts a foreign store.
    store_id = order_store_id or validate_store_access(body.store_id, current_user)

    # D95(3): the identical re-press of a press whose record insert could not
    # be confirmed (503). Its hold kept the very doc, so the SAME insert-once
    # is made again: it lands now, finds the press's own record (201), or
    # finds the one Needs completing wrote meanwhile (409). Nothing is priced,
    # claimed or issued a second time; the first press's claims, hold and
    # approval stay exactly as they are.
    _kept = _unconfirmed_press_doc(order, idem_key)
    _kept_coll = _returns_coll() if _kept is not None else None
    if _kept is not None and _kept_coll is not None:
        if not _replay_matches(_kept, body):
            raise HTTPException(status_code=409, detail=(
                f"This press already recorded return {_kept.get('return_id')} with different "
                "items or amounts. Reload the bill before starting a new return."))
        held["unclear"] = True
        # A goods-only press's piece is on the bill's removed lines (a no-op otherwise).
        _kept_order = _with_removed_lines(order)
        await _own_record_or_refuse(_kept_coll, _kept, held, active_lines, _kept_order, current_user)
        return await _finish_press(_kept_coll, _kept, active_lines, _kept_order, current_user)

    # Store credit / refund belongs to the customer on the ORIGINAL bill. A
    # body customer_id used to override it unchecked, so a return could credit
    # ANY account. A different customer is refused (no family-wallet rule
    # covers store credit; family_wallet.py pools loyalty points only).
    order_customer_id = order.get("customer_id") or order.get("customerId")
    _refuse_if_advance_refunded(order)
    if body.customer_id and str(body.customer_id) != str(order_customer_id or ""):
        raise HTTPException(
            status_code=400,
            detail=(
                "A return's refund or store credit goes to the customer on the "
                "original bill only. This return names a different customer, so "
                "nothing was recorded."
            ),
        )

    # BUG-096: only a completed sale is returnable. Reject a CANCELLED / DRAFT /
    # REFUNDED / VOID order -- you cannot refund a sale that never completed or was
    # already fully refunded. Legacy orders with no status field fall through to
    # the cumulative monetary cap below (the amount_paid guard catches never-paid).
    _ostatus = order.get("status") or order.get("orderStatus")
    # Owner ruling 27: a Shopify test checkout is never a sale -- no credit
    # note number, no GST reversal, no Day-End refund leg.
    if order.get("is_test") or str(_ostatus or "").upper() == "TEST":
        raise HTTPException(
            status_code=400,
            detail="This is a Shopify test order, not a sale, so it cannot be returned or refunded.",
        )
    if _ostatus in ("CANCELLED", "DRAFT", "REFUNDED", "VOID", "VOIDED"):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Cannot create a return against an order with status "
                f"'{_ostatus}'. Only a confirmed / processing / ready / delivered "
                f"order is returnable."
            ),
        )
    # A DELIVERED online order stays DELIVERED when Shopify refunds it in full
    # (owner ruling 2026-09-28), so the status check above no longer stops it.
    # The money already went back on Shopify: a counter refund here would pay
    # the customer twice (and a second credit note would reverse the GST twice).
    if str(order.get("payment_status") or "").upper() == "REFUNDED":
        raise HTTPException(
            status_code=400,
            detail=(
                "Shopify already refunded this order in full, so the counter "
                "cannot refund it again. If the goods came back, press Goods back "
                "on its refund in Online Store > Refund reviews."
            ),
        )

    resolved_order_id = body.order_id or order.get("order_id")

    # Resolve every line + validate the cumulative cap BEFORE touching money or
    # claiming anything, so a bad line rejects with nothing reserved (the rule
    # the quote runs too). Resolution is stashed for the atomic claim that runs
    # only AFTER every 400/422 input check passes (so a validation error never
    # leaves a phantom reservation).
    resolved_lines = _returnable_lines(active_lines, order, resolved_order_id, with_removed=True)
    # D82: the unique return-slot indexes ARE the guarantee that one returned
    # piece becomes one stock record (D45a) -- for this press as for the Retry
    # stock step. Missing or unreadable: refuse BEFORE anything is written
    # (hold, claim, credit, stock), never run unguarded.
    if not _return_slot_index_ok():
        raise HTTPException(status_code=503, detail=(
            "Returns are paused: the database check that keeps one returned piece to one stock record "
            "is not installed. Nothing was changed. Tell head office."))

    removed = [rl for rl in resolved_lines if rl["orig_line"].get("removed_from_bill")]
    if removed and len(removed) != len(resolved_lines):
        raise HTTPException(
            status_code=400,
            detail=("A piece taken off this invoice is returned on its own: nothing is refunded "
                    "for it, so return the billed items separately. Nothing was recorded."),
        )

    # 0b. SERIAL-MISMATCH HARD-BLOCK (E3 acceptance #8, return half). Runs after
    #     the quantity guard and BEFORE any money math / atomic claim -- and
    #     before EITHER door (billed goods, or goods taken off the bill) moves a
    #     unit -- so a mismatched return rejects with nothing reserved.
    #     Permissive: skipped when either the scanned or the recorded serial is
    #     absent. A consumed manager override (E4) lets it proceed;
    #     `serial_override_by` is stamped on the return doc. A removed line's
    #     own unit is found through the bill's removed lines.
    serial_override_by = _guard_return_serial_mismatch(
        resolved_lines, body, resolved_order_id, store_id, current_user,
        order=_with_removed_lines(order) if removed else order,
    )
    if removed:
        return await _return_removed_goods(
            body, order, resolved_order_id, store_id, removed, current_user, idem_key, idem_fingerprint,
            held, serial_override_by=serial_override_by,
        )

    # 1. Money math (pure engine; validates negatives). returned_value is the
    #    GST-INCLUSIVE gross the customer paid: the original order line's
    #    `gst_rate` is recovered (see _priced_return_lines) and the NET
    #    unit_price grossed up by it. This fixes the under-refund bug where the
    #    bare net subtotal was returned, dropping the GST the customer paid.
    priced_lines, gross_refund, refund_round_off = _price_return(
        active_lines, order, resolved_order_id
    )

    # Restocking fee: optional Rs deduction for damaged / opened goods. Only
    # meaningful on a refund (RETURN / CREDIT_NOTE); an EXCHANGE is a like-for-
    # like swap settled on the difference, so a fee there is ambiguous -> 422.
    restocking_fee = round(float(body.restocking_fee or 0.0), 2)
    if restocking_fee > 0 and body.return_type == "EXCHANGE":
        raise HTTPException(
            status_code=422,
            detail="restocking_fee does not apply to an EXCHANGE",
        )
    try:
        # net = gross - fee; raises if the fee exceeds the gross refund.
        net_amount = engine.net_refund(gross_refund, restocking_fee)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    # BUG-096 cumulative monetary cap: the total net value refunded across ALL
    # COMPLETED returns for this order may never exceed what the customer actually
    # paid (order.amount_paid). Closes unlimited / repeatable over-refund (and a
    # refund on a never-paid order -> amount_paid 0 -> any refund rejected).
    # Checked HERE in the validation phase -- BEFORE the atomic qty claim below --
    # so a rejected over-refund never leaves a phantom reservation. 1-paisa epsilon.
    _refuse_while_a_return_settles(order or {}, resolved_order_id)
    return_id = generate_return_id()
    _prior_refunds, _reserved, points_share = _reserve_order_refund(
        resolved_order_id, net_amount, return_id, bill=order, idem_key=idem_key)
    if _reserved:
        held.update(order_id=resolved_order_id, return_id=return_id)
        # The key is read AGAIN under the reservation: a request of this press
        # that recorded the return after the read at the top (its hold no
        # longer counts, so the reservation above let this one in) is
        # replayed, never recorded a second time. An unreadable lookup: 503,
        # and create_return gives this hold back.
        replay = _recorded_press(idem_key, body, current_user)
        if replay:
            _release_order_refund(resolved_order_id, return_id)
            return _replay_answer(replay)
        # Each line read AGAIN under the reservation (#1397 round 8): an online
        # refund of the same line that posted after the read above (a
        # no_restock one books no returned_qty, so the atomic claim cannot see
        # it) is counted now; any later one waits on this hold.
        fresh_idx = _order_line_index(get_order_repository().find_by_id(resolved_order_id) or order)
        for rl in resolved_lines:
            _refuse_over_return(resolved_order_id, rl["ret_line"],
                                _resolve_original_line(rl["ret_line"], fresh_idx) or rl["orig_line"])
    # The ceiling is read AFTER the reservation (#1397 round 7): an admin
    # credit note booked while this return was being priced is in it.
    try:
        _refund_ceiling = refundable_ceiling(order)
        if _refund_ceiling is None:
            # Legacy order with no payment tracking -> cap at the order's billed value
            # (still blocks unlimited over-refund). A CURRENT order always has
            # amount_paid present (0 == genuinely never paid -> any refund rejected).
            _refund_ceiling = round(_order_billed_total(order)
                                    - credit_notes_outside_returns(resolved_order_id), 2)
    except CeilingUnreadable:
        raise HTTPException(status_code=503, detail=(
            "Could not check this bill's credit notes - try again. Nothing was recorded."))
    if round(_prior_refunds + net_amount, 2) > _refund_ceiling + 0.01:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Refund would exceed what is refundable on this order. "
                f"Cap (amount paid / order value): Rs {_refund_ceiling:.2f}; "
                f"already refunded: Rs {_prior_refunds:.2f}; this refund: Rs {net_amount:.2f}."
            ),
        )

    # ------------------------------------------------------------------
    # TENDER CAPTURE + SETTLEMENT VALIDATION (pre-claim).
    # These MUST run here, in the validation phase, NOT during recording: a 400
    # raised after the atomic returnable-qty claim below permanently burns the
    # customer's returnable quantity and claws back their loyalty points with no
    # return doc written, so the retry then fails with "returnable quantity 0".
    # Keeping them here preserves the invariant this file documents at the claim:
    # the claim is the LAST thing that can fail before side effects.
    # ------------------------------------------------------------------
    replacement_dump = [r.model_dump() for r in body.replacement_items]
    settlement: Optional[Dict[str, Any]] = None
    if body.return_type == "EXCHANGE":
        # AUTHORITATIVE replacement pricing from the catalog. The client's
        # unit_price is NOT trusted: the settlement difference drives a real
        # cash collection, so a typed number would be a drawer input.
        replacement_dump = _resolve_replacement_prices(replacement_dump)
        try:
            settlement = engine.exchange_settlement(gross_refund, replacement_dump)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        _gate_exchange_settlement(settlement, replacement_dump, gross_refund)

    # The points-paid part goes back as points (the loyalty reversal below):
    # what this return PAYS -- the split, the refund, the store credit -- is the
    # rest. net_amount stays the return's value: the cap, the approval rule and
    # the credit note's tax all read it, unchanged. points_share was priced
    # inside the reservation above (the one rule: _points_paid_share).
    pays = round(net_amount - points_share, 2)

    refund_tenders: Optional[List[Dict[str, Any]]] = None
    collect_method: Optional[str] = None
    drawer_auto_netted = False
    if body.return_type == "RETURN":
        refund_tenders, drawer_auto_netted = _normalize_refund_tenders(
            body.refund_tenders, pays
        )
        # AUTHORITATIVE cross-check: a tender may only be refunded up to what it
        # actually collected on this order (a UI rule is not a control).
        refund_tenders, drawer_auto_netted = _gate_refund_tenders_against_order(
            refund_tenders, order=order, order_id=resolved_order_id
        )
    elif body.return_type == "EXCHANGE" and settlement is not None:
        if settlement["direction"] == engine.COLLECT:
            # The difference is a NEW cash-in; record the tender it was taken in
            # (drawer-truth), not the original sale's tender. Absent -> UNKNOWN.
            collect_method = _normalize_collect_method(body.collect_method)
            drawer_auto_netted = collect_method is not None

    # F27 ORIGINAL-TENDER HARD-LOCK. Runs before recording (and before the matrix
    # gate) so a tender mismatch rejects with nothing reserved. PERMISSIVE: no-op
    # unless the cashier supplied a refund_method that differs from the order's
    # original tender AND the policy is enforced (default True) for this scope.
    _gate_original_tender(
        body,
        order=order,
        store_id=store_id,
        entity_id=(order or {}).get("entity_id"),
    )

    # F27 REFUND APPROVAL MATRIX GATE. Runs AFTER all money math + the over-refund
    # cap (so net_amount is final) and BEFORE any recording / atomic stock claim,
    # so a refund that needs approval rejects with nothing reserved. PURE GATE: it
    # changes NO money math -- it only requires + verifies a consumed E4 approval
    # token bound to this refund when the matrix is enabled and the tier is > 0.
    # ON by default (owner 2026-10-23); fails CLOSED. The tier reads the ORDER's
    # refunds so far plus this one, so splitting a refund cannot dodge the rule.
    _refund_approval = _gate_refund_approval_matrix(
        body,
        net_amount=net_amount,
        prior_refunds=_prior_refunds,
        store_id=store_id,
        entity_id=(order or {}).get("entity_id"),
        resolved_order_id=resolved_order_id,
        current_user=current_user,
    )
    refund_approval_by = (_refund_approval or {}).get("approval_by")
    refund_approval_request_id = (_refund_approval or {}).get("approval_request_id")
    if refund_approval_request_id:
        held["approval_request_id"] = refund_approval_request_id
    refund_approval_status = (_refund_approval or {}).get("approval_status")
    # Resolve the approver's display name (NAMES not UUIDs in history). Fail-soft.
    refund_approval_by_name = _resolve_user_name(refund_approval_by)

    # Back the GST out of the gross for the credit note / GSTR-1 reversal. The
    # tax is INSIDE the gross (not added on top). EXACT per-line back-out --
    # each line at ITS OWN rate, the same engine the online refund path uses --
    # so a mixed-rate return (18% sunglass + 5% lens) reverses the true tax,
    # not a dominant-rate approximation of it.
    gst_view = engine.gst_breakup_lines(priced_lines)
    # A restocking fee lowers the refund, so it lowers the tax reversed: the
    # view is scaled ONCE here to the net (its round-off share alongside), for
    # every tender and type -- the doc and any credit note file the same figure.
    _ro = refund_round_off
    if restocking_fee > 0:
        gst_view, _ro = _scale_gst_view(gst_view, refund_round_off, net_amount)

    # `ret_value` carries the GST-inclusive gross for the response + doc
    # (preserves the existing field name; now correctly gross, not net).
    ret_value = gross_refund

    customer_id = order_customer_id
    customer_name = (
        (order or {}).get("customer_name") or (order or {}).get("customerName") or ""
    )

    # 2. Type-specific recording. (`settlement`, `refund_tenders`,
    #    `collect_method` and `drawer_auto_netted` were computed + validated in
    #    the pre-claim validation phase above -- never recomputed here.)
    refund_amount: Optional[float] = None
    credit_amount: Optional[float] = None
    collect_amount: Optional[float] = None
    credit_entry: Optional[Dict[str, Any]] = None

    # 2b. ATOMIC QUANTITY CLAIM (the concurrency belt-and-suspenders, mirroring
    #     the voucher redeem guard). All 400/422 input validation has now passed,
    #     so this is the LAST thing that can fail before side effects. Each line
    #     reserves its returnable qty atomically; if any claim loses the race to
    #     a concurrent double-submit we release the ones already taken and reject
    #     (all-or-nothing) so a partial reservation never lingers, and so we
    #     never issue store credit / persist a return that lost the race.
    for idx, rl in enumerate(resolved_lines):
        # The claim's own token (this return, this line): its release matches
        # only while the token is on the line and pulls it -- exactly once.
        rl["token"] = f"{return_id}:{idx}"
    # D79: the unit claim is this press's FIRST write, so it is fenced: a press
    # whose hold aged out or was taken over while it stalled claims nothing
    # (409) -- no other door ever prices on a claim that is then given back.
    # From here the hold is KEPT and marked "writing" (no door takes the bill
    # until the money is out, take_bill_hold), with the lines a crash leaves
    # for Needs completing. A refusal below gives it back (create_return).
    _keep_order_refund_hold(resolved_order_id, held.get("return_id"), fence=True, extra={
        "writing": True, "store_id": store_id,
        "lines": [_claimed_line(rl) for rl in resolved_lines]})
    claimed: List[Dict[str, Any]] = []
    for rl in resolved_lines:
        ok = _claim_returnable_qty(
            resolved_order_id, rl["orig_line"], float(rl["ret_line"].return_qty), token=rl["token"],
            hold_key=held.get("return_id"),
        )
        if not ok:
            for done in claimed:
                _release_returnable_qty(
                    resolved_order_id,
                    done["orig_line"],
                    float(done["ret_line"].return_qty),
                    token=done["token"],
                )
            if _hold_taken(resolved_order_id, held.get("return_id")):
                # Nothing was paid (or another door) took the bill over while
                # this press stalled: its claim never landed (D85).
                raise HTTPException(status_code=409, detail=_HOLD_LOST)
            name = (
                rl["ret_line"].product_name
                or rl["orig_line"].get("product_name")
                or rl["orig_line"].get("product_id")
            )
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Return for '{name}' could not be reserved -- it was just "
                    "returned by another transaction. Re-check the returnable "
                    "quantity and retry."
                ),
            )
        claimed.append(rl)
    # Every later error before the money moves gives these back (create_return).
    held["claimed"] = [(resolved_order_id, d["orig_line"], float(d["ret_line"].return_qty), d["token"])
                       for d in claimed]
    held["store_id"] = store_id

    # The refund-advance door claims the ORDER (advance_refund_id) and then
    # looks for reserved units; this door reserved its units above and now
    # looks for that claim. Whichever writes second sees the other, so the
    # two can never both refund one order.
    _orders_now = get_order_repository()
    _refuse_if_advance_refunded(
        (_orders_now.find_by_id(resolved_order_id) if _orders_now is not None else None) or {}
    )

    # Rule 53 (owner 2026-10-18): a return that reverses output tax is a
    # credit note -- numbered ONCE from the sale shop's series, whatever the
    # refund tender (a cash refund writes no ledger row; GSTR-1 files the
    # return under this number). Refused -> nothing recorded, retryable.
    credit_note_number: Optional[str] = None
    if float(gst_view.get("tax") or 0) > 0 or float(gst_view.get("taxable") or 0) > 0:
        _closed = _credit_note_window_closed(order or {})
        # A store-credit leg needs a customer record to carry it: refused
        # BEFORE a number is taken (no number written off for nothing).
        _gives_credit = body.return_type == "CREDIT_NOTE" or any(
            str(t.get("method") or "") in _REFUND_NON_DRAWER for t in (refund_tenders or []))
        if not _closed and _gives_credit:
            _crepo = get_customer_repository()
            if not order_customer_id or (_crepo is not None and _crepo.find_by_id(order_customer_id) is None):
                _closed = ("This sale has no customer record, so store credit cannot be issued - take the "
                           "customer's details and retry, or refund to a payment tender.")
        if _closed:
            raise HTTPException(status_code=400, detail=f"{_closed} Nothing was recorded.")
        try:
            credit_note_number = next_document_number(_get_db(), store_id, "C")
        except InvoiceNumberError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"This return's credit note cannot be numbered, so NOTHING "
                f"was recorded: {exc}",
            ) from exc
        held["credit_note_number"] = credit_note_number

    # The order's refund/return mark before any credit or restock (multi-
    # location PR 5): a Re-map running on another worker never moves its
    # claims under this return. Fail-soft.
    try:
        from ..services.online_fulfillment_route import mark_refund_or_return

        mark_refund_or_return(_get_db(), resolved_order_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[RETURNS] order refund mark skipped: %s", exc)

    def _hold_facts() -> Dict[str, Any]:
        """What the kept hold records for Needs completing: the claimed lines,
        the tenders, the credit-note number, the store."""
        return {
            "lines": [_claimed_line(d) for d in claimed],
            "tenders": refund_tenders,
            "note_number": credit_note_number,
            "store_id": store_id,
            "return_type": body.return_type,
            # What a recovered record needs to file the reversal once and
            # stay inside the cap (money review 14).
            "net_amount": round(float(net_amount), 2),
            "points_paid_share": points_share,
            "gross_refund": round(float(gross_refund), 2),
            "restocking_fee": round(float(restocking_fee), 2),
            "round_off": round(float(_ro), 2),
            "gst_view": gst_view,
            "order_number": body.order_number or (order or {}).get("order_number"),
            "customer_id": customer_id,
            # Round 12: the record Needs completing writes carries the press's
            # key, so an identical re-press is refused (409), never a new return.
            "idempotency_key": idem_key or None,
            "idempotency_fingerprint": idem_fingerprint,
        }

    def _issue_credit_or_fail(
        amount: float,
        *,
        reason: str,
        gross: Optional[float] = None,
        fee: Optional[float] = None,
        note_amount: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Issue store credit and FAIL LOUD if no ledger row lands.

        EVERY credit-issuing branch goes through here. Previously only the
        RETURN branch checked the result, so a walk-in (no customer record --
        routine counter behaviour, and _issue_store_credit returns None on a
        falsy customer_id) got a 201 saying "Store credit added to customer
        account" with ZERO ledger rows AND a permanently burned returnable
        quantity. A 201 must never claim credit that does not exist.

        GST: gst_view is the EXACT per-line back-out (gst_breakup_lines), so
        the stamped tax is gst_view's tax SCALED by the credited share of the
        gross: identical to gst_view at fee 0, proportional under a restocking
        fee, and right for mixed-rate returns where a single dominant-rate
        back-out drifts. A RATIO of two gross-inclusive amounts stays in
        [0, gst_view.tax] -- unlike the old SUBTRACTION across mixed bases
        that made the stamped tax vanish at fee 900 and go negative at fee
        1500 (reports.py SUBTRACTS the CDNR from hsn_by_rate, so a negative
        tax ADDS to the bucket)."""
        # ONE credit note per return: a mixed-tender RETURN's note reverses
        # the WHOLE return's tax (note_amount), its balance moves by the
        # store-credit leg only (balance_delta).
        _note = round(float(note_amount), 2) if note_amount is not None else round(amount, 2)
        rate = float(gst_view.get("gst_rate") or 0)
        # What was PAID for the returned goods = the lines' gross plus the
        # bill's round off this return carries. The credited share of it takes
        # its share of the lines' tax; its share of the round off is neither
        # taxable nor tax (owner ruling 2026-10-08). At round off 0 this is
        # exactly the old split.
        _view_gross = float(gst_view.get("gross") or 0.0) + _ro
        _view_tax = float(gst_view.get("tax") or 0.0)
        tax = round(_view_tax * (_note / _view_gross), 2) if _view_gross > 0 else 0.0
        _ro_share = (
            round(_ro * (_note / _view_gross), 2)
            if _view_gross > 0
            else 0.0
        )
        taxable = round(_note - tax - _ro_share, 2)
        # The hold is KEPT before the balance can move: a worker killed after
        # the credit lands never leaves it to age out (the cap and the
        # Rs 2,000 tier would forget a paid credit). A clean refusal releases
        # it (create_return); the reconciler's undo is the only other releaser.
        # It carries what Needs completing needs if the press dies here.
        # D79: fenced -- a press whose hold aged out or was taken over while
        # it stalled issues nothing (409; create_return gives everything back).
        _keep_order_refund_hold(resolved_order_id, held.get("return_id"), extra=_hold_facts(), fence=True)
        _outcome: Dict[str, Any] = {}
        try:
            entry = _issue_store_credit(
                customer_id,
                _note,
                reason=reason,
                ref=return_id,
                current_user=current_user,
                gross=gross if gross is not None else _note,
                restocking_fee=fee,
                taxable=taxable,
                tax=tax,
                gst_rate=rate or None,
                interstate=(
                    order.get("interstate")
                    if isinstance(order.get("interstate"), bool)
                    else None
                ),
                # The ORDER's store: the credit note reverses under the GSTIN the
                # sale was filed under, not the counter it was processed at.
                store_id=store_id,
                note_number=credit_note_number,
                # Ties the credit to its order before this return's doc lands
                # (shopify_refund._given_back_elsewhere reads it).
                order_id=resolved_order_id,
                balance_delta=round(amount, 2) if note_amount is not None else None,
                settlement="PARTIAL" if note_amount is not None and round(amount, 2) < _note else None,
                entry_id=f"{return_id}:credit",
                undo_on_void={
                    "order_id": resolved_order_id,
                    "return_id": held.get("return_id"),
                    "lines": [{**_claimed_line(d), "purchased": _line_purchased_qty(d["orig_line"])}
                              for d in claimed],
                    "refund_tenders": refund_tenders,
                    "net_amount": round(float(net_amount), 2),
                    "points_paid_share": points_share,
                    "return_type": body.return_type,
                },
                outcome=_outcome,
            )
        except CreditNotConfirmed as unconfirmed:
            # It may already be on the balance: keep the unit claims and the
            # refund hold (a redo is refused), keep the number (the line owns
            # it), and the reconciler settles the line -- undoing the claims
            # if it never landed. Never 'nothing was recorded'.
            held["unclear"] = True
            _keep_order_refund_hold(resolved_order_id, held.get("return_id"))
            raise HTTPException(status_code=503, detail=(
                CREDIT_UNCONFIRMED_MESSAGE if unconfirmed.moves_balance else LINE_UNCONFIRMED_MESSAGE))
        except Exception as exc:  # noqa: BLE001 -- one owner per outcome
            # An unexpected error: if no line was written, the claims are this
            # press's to give back (as a refusal); if a line exists (or that
            # cannot be read), its owner is the reconciler -- unclear.
            logger.error("[RETURNS] credit for %s raised: %s", return_id, exc)
            try:
                _line = (_ledger_coll().find_one({"entry_id": f"{return_id}:credit"})
                         if _ledger_coll() is not None else None)
                _unknown = False
            except Exception:  # noqa: BLE001
                _line, _unknown = None, True
            if _line is not None or _unknown:
                held["unclear"] = True
                raise HTTPException(status_code=503, detail=CREDIT_UNCONFIRMED_MESSAGE) from exc
            entry, _outcome["not_written"] = None, True
        if entry is None and _outcome.get("fenced"):
            # D85: Returns > Needs completing answered "Nothing was paid" while
            # this press stalled; its fence holds the credit line -- nothing
            # was issued. create_return gives the claims and the number back
            # on the shared marks (the takeover's own give-backs never repeat).
            logger.error("[RETURNS] return %s taken over by 'Nothing was paid': nothing issued", return_id)
            raise HTTPException(status_code=409, detail=_HOLD_LOST)
        if entry is None:
            # The claims go back and the number is written off by
            # create_return (the press's one owner) -- unless a VOID that
            # stood already wrote the number off with its line.
            if not _outcome.get("not_written"):
                held.pop("credit_note_number", None)
            _crepo = get_customer_repository()
            _no_customer = not customer_id or (_crepo is not None and _crepo.find_by_id(customer_id) is None)
            _why = (
                "this sale has no customer record, so store credit cannot be "
                "issued - take the customer's details and retry, or refund to a "
                "payment tender"
                if _no_customer
                else "the credit ledger could not be written - retry shortly"
            )
            raise HTTPException(
                status_code=400 if _no_customer else 503,
                detail=(
                    f"Could not issue the Rs {amount:.2f} store-credit portion of "
                    f"this return, so NOTHING was recorded: {_why}."
                ),
            )
        held["money_out"] = True  # the credit landed: a later error releases nothing
        return entry

    if body.return_type == "RETURN":
        # Net of any restocking fee = the cash actually given back. The explicit
        # refund-tender breakdown was validated + cross-checked pre-claim.
        refund_amount = pays
        refund_method = body.refund_method or _order_payment_method(order)

        # ISSUE the NON-DRAWER portion. A STORE_CREDIT (or reissued voucher) leg
        # is a PROMISE OF MONEY: without this the customer surrendered the goods,
        # took only the cash legs in notes, and the balance existed NOWHERE in
        # IMS -- and because refund_amount counts the full net against the
        # cumulative cap, the corrective refund was blocked forever. The drawer
        # stayed correct, so nothing flagged it.
        _non_drawer_total = round(
            sum(
                float(t.get("amount") or 0)
                for t in (refund_tenders or [])
                if str(t.get("method") or "") in _REFUND_NON_DRAWER
            ),
            2,
        )
        if _non_drawer_total > 0:
            credit_entry = _issue_credit_or_fail(
                _non_drawer_total,
                reason=f"Refund {return_id} - non-drawer tender portion",
                gross=gross_refund,
                fee=restocking_fee,
                note_amount=net_amount,
            )
            # ONE figure: the return doc carries exactly the note's tax (the
            # whole refund, net of any restocking fee), never a second one.
            gst_view = _gst_view_as_filed(gst_view, credit_entry)
            credit_amount = _non_drawer_total

    elif body.return_type == "CREDIT_NOTE":
        credit_amount = pays
        refund_method = "STORE_CREDIT"
        # SAME GUARD AS THE RETURN BRANCH ABOVE. A restocking fee equal to the
        # gross is legitimate ("take the goods back, issue nothing") and the FE
        # permits it -- its max IS the gross. Calling the issuer with 0 made
        # _issue_store_credit return None (it refuses amount <= 0), which the
        # fail-loud path then reported as a ledger outage, sending the cashier
        # into an infinite retry against a perfectly healthy ledger.
        # The note reverses the whole return's tax; the balance moves by what
        # this return pays (the points-paid part goes back as points).
        if net_amount > 0:
            credit_entry = _issue_credit_or_fail(
                pays,
                reason=f"Credit note for return {return_id}",
                gross=gross_refund,
                fee=restocking_fee,
                note_amount=net_amount if points_share > 0 else None,
            )

    else:  # EXCHANGE (settlement + collect_method validated pre-claim above)
        refund_method = body.refund_method or _order_payment_method(order)
        if settlement["direction"] == engine.COLLECT:
            collect_amount = settlement["difference"]
        elif settlement["direction"] == engine.REFUND:
            # Refund the difference as store credit (recorded, not executed).
            credit_amount = settlement["difference"]
            credit_entry = _issue_credit_or_fail(
                settlement["difference"],
                reason=f"Exchange refund for return {return_id}",
            )

    # The money is out (credit issued / refund recorded below) and the goods
    # come back from here (the loyalty reversal, the restock): the reservation
    # is part of the order's refunded total -- kept, never aging out until
    # this return's doc exists. From this mark on, any error keeps the claims,
    # the hold and the approval for a person (money_out) -- never a give-back
    # after units were restocked (money review 15).
    if held.get("return_id"):
        # Fenced only while nothing has gone out (a cash-only refund): once a
        # credit landed (money_out) the hold has been kept since the first
        # fence, and a refusal here would tell staff "nothing was issued"
        # with the credit on the balance -- the plain keep, fail-soft.
        _keep_order_refund_hold(held.get("order_id"), held.get("return_id"),
                                extra={**_hold_facts(), "money_out": True}, fence=not held.get("money_out"))
    held["money_out"] = True

    # D95(2) as amended by D107: the record before every STOCK side effect.
    # What this return gives back in money is decided above -- its store
    # credit line '<return id>:credit' is already written (insert-once under
    # its own key; Needs completing builds its record from a landed line, and
    # the D85 fence on that key decides credit versus 'Nothing was paid'), or
    # its cash is about to be handed over. The ONE insert below decides who
    # owns the return -- this press, or Returns > Needs completing if it took
    # the return while this press stalled. Only then do the goods come back
    # (_finish_press): the press never places a unit before its own insert
    # has won.
    now = utc_now_iso()
    _has_customer = bool(customer_id) and customer_id != "walk-in" and not str(customer_id).startswith("walkin-")
    doc: Dict[str, Any] = {
        "return_id": return_id,
        "order_id": resolved_order_id,
        "order_number": body.order_number or (order or {}).get("order_number"),
        # The return retains the known history even if its order is later
        # unreadable. None means unknown, never silently a current stock sale.
        "historical": bool(order.get("historical")) if order is not None else None,
        "customer_id": customer_id,
        "customer_name": customer_name,
        "store_id": store_id,
        "return_type": body.return_type,
        # Persist the GST-resolved lines (each carries the rate it was billed
        # at) so the doc is self-describing for the credit note / audit.
        "items": priced_lines,
        "replacement_items": replacement_dump,
        "returned_value": ret_value,
        # GST-inclusive gross the customer paid for the returned qty, the
        # optional restocking fee, and the resulting net refund. Persisted so
        # the credit note / GSTR-1 reversal is auditable.
        "gross_refund": gross_refund,
        # The bill's round off this return gave back (its share of the net
        # when a restocking fee scaled the refund).
        "round_off": _ro,
        "restocking_fee": restocking_fee,
        "net_refund": net_amount,
        # The part paid with points: given back as points, not in refund_amount
        # / credit_amount. Later returns of the bill read it (_points_paid_share).
        "points_paid_share": points_share,
        "gst_breakup": gst_view,
        # The credit note's Rule 53 number (None when nothing reverses tax).
        "credit_note_number": credit_note_number,
        "refund_amount": refund_amount,
        "refund_method": refund_method,
        # DRAWER-TRUTH: the explicit refund-tender breakdown the Day-End readers
        # net off (RETURN) and the tender an exchange difference was collected in
        # (EXCHANGE COLLECT). None when the cashier gave no breakdown -> the
        # refund is UNKNOWN to the drawer and netted nowhere (manual workaround).
        "refund_tenders": refund_tenders,
        "collect_method": collect_method,
        # True when this return carries an explicit breakdown, so it WILL be
        # auto-deducted in Day-End -- the FE warns staff not to also key it as a
        # manual "cash paid out" (double-count guard).
        "drawer_auto_netted": drawer_auto_netted,
        "credit_amount": credit_amount,
        "collect_amount": collect_amount,
        "settlement": settlement,
        # The stock step (GOOD units back on the shelf, DAMAGED / OPENED ones
        # set aside) runs AFTER this insert has won and stamps its result
        # here (_finish_press); until then it is pending.
        "restocked": [],
        "restock_applied": False,
        "restock_stock_ids": [],
        "stock_pending": bool(_stock_lines(active_lines)),
        # The counter the goods were handed back at: where an ONLINE order's
        # units go when the order names no shop, whoever finishes the step.
        "processing_store_id": current_user.get("active_store_id"),
        # F21-3: the DAMAGED / OPENED pieces this return set aside (QUARANTINED).
        "quarantined_stock_ids": [],
        # F9 audit stamp: WHICH store the returned units were put back on, and
        # -- when the order billed to a stockless ONLINE store -- what it was
        # redirected from and why.
        "restock_store_id": None,
        "restock_store_ids": [],
        "restock_store_redirected_from": None,
        "restock_store_reason": None,
        "credit_entry": credit_entry,
        "status": "COMPLETED",
        # BUG-099: True while the loyalty reversal is not applied. It runs
        # after this insert (_finish_press clears the flag); a press that stops
        # in between is settled by the loyalty sweep (idempotent on the return).
        "loyalty_reversal_failed": _has_customer,
        "reason_summary": _reason_summary(active_lines),
        "approval_note": body.approval_note or "",
        # E3w: stamped only when a manager override cleared a SERIAL_MISMATCH on
        # this return (None for the normal / matched-serial path) -- the override
        # actor for the audit trail.
        "serial_override_by": serial_override_by,
        # F27: stamped only when the refund approval matrix was enabled and a
        # consumed E4 approval token cleared this refund (None when the gate was
        # dark or no approval was required) -- the approver for the audit trail.
        "refund_approval_by": refund_approval_by,
        # The approver's display name + the approval request id + status, so the
        # returns-history table can show an "Approved by <name>" pill without a
        # second lookup. All None when no approval was required (gate dark).
        "refund_approval_by_name": refund_approval_by_name,
        "refund_approval_request_id": refund_approval_request_id,
        "refund_approval_status": refund_approval_status,
        "created_by": current_user.get("user_id"),
        "created_by_name": current_user.get(
            "full_name", current_user.get("username", "")
        ),
        "created_at": now,
        # POS-14: stamp the idempotency key so a duplicate POST with the same key
        # is caught by the guard at the top of this handler without double-refunding.
        "idempotency_key": (idem_key or None),
        "idempotency_fingerprint": idem_fingerprint,
        # This press's own mark on its record: a lost acknowledgement reads
        # it back as its own (D95(3)).
        "press_token": uuid.uuid4().hex,
        # D84: True once its RETURN_CREATED audit row is written (_finish_press).
        "audited": False,
    }


    coll = _returns_coll()
    if coll is not None:
        await _own_record_or_refuse(coll, doc, held, active_lines, order, current_user)
    return await _finish_press(coll, doc, active_lines, order, current_user)


def _recorded_press(idem_key: str, body: "ReturnCreate", current_user: dict) -> Optional[Dict[str, Any]]:
    """POS-14 / D95(3): the return an earlier press of this Idempotency-Key
    recorded, or None. The identical re-press is how a 'Not confirmed' press
    is settled, so a lookup that cannot be read is NEVER read as "no earlier
    press" (it wrote a second return of a line with units left): 503, press
    again. Read at the start of the press and AGAIN under its reservation."""
    coll = _returns_coll() if idem_key else None
    if coll is None:
        return None
    try:
        existing = coll.find_one({"idempotency_key": idem_key})
    except Exception as exc:  # noqa: BLE001 -- unknown: never a fresh press
        logger.error("[RETURNS] idempotency lookup of %s unreadable: %s", idem_key, exc)
        raise HTTPException(status_code=503, detail=RECORD_NOT_CONFIRMED_MESSAGE) from exc
    if not existing:
        return None
    # A known key from another shop replays nothing and names nothing: the
    # same 404 as GET /returns/{id}.
    in_reach_or_404(existing, current_user, "Return not found")
    # D95(3): a record Needs completing wrote is never replayed as a success
    # (the counter pays nothing); the press's own record -- landed, even if
    # its answer was lost -- is.
    if existing.get("recovered"):
        raise HTTPException(status_code=409, detail=RECORD_TAKEN_MESSAGE)
    if not _replay_matches(existing, body):
        raise HTTPException(status_code=409, detail=(
            f"This press already recorded return {existing.get('return_id')} with different "
            "items or amounts. Reload the bill before starting a new return."))
    return existing


def _replay_answer(replay: Dict[str, Any]) -> Dict[str, Any]:
    """D95(3): the "press Return again -> pay" answer of a press whose record
    landed (its first answer was lost, or was 503). It says everything the
    first answer says (_press_answer) and writes the audit row that press
    never reached -- or says press again (D84). Only a record that says its
    row is not written (``audited`` False): one recorded before this rule
    carries no mark and has its row under another id -- a second row is never
    added to it (the same guard as the read repair, _repair_audit)."""
    logger.info("[RETURNS] idempotency replay for key %s -> return %s",
                replay.get("idempotency_key"), replay.get("return_id"))
    if replay.get("audited") is False:
        if not _audit_return_created(replay):
            raise HTTPException(status_code=503, detail=RECORD_NOT_CONFIRMED_MESSAGE)
        _mark_audited(replay.get("return_id"))
    from .loyalty import points_waived as _points_waived

    return {
        **_press_answer(
            replay,
            points_waived=(float(replay.get("points_paid_share") or 0.0) > 0
                           and _points_waived(replay.get("order_id"))),
            # D95(2): the press stopped before it placed the units (its
            # record says so): the till is told, never silent.
            stock_note=((STOCK_RUNNING_NOTE if replay.get("restock_in_progress") else STOCK_PENDING_NOTE)
                        if replay.get("stock_pending") and not replay.get("restock_applied")
                        else _new_label_note(replay.get("restocked")))),
        "_idempotent_replay": True,
    }


def _unconfirmed_press_doc(order: Optional[Dict[str, Any]], idem_key: str) -> Optional[Dict[str, Any]]:
    """D95(3): the doc a press of this Idempotency-Key kept on its hold when
    its record insert could not be confirmed (503)."""
    if not idem_key:
        return None
    for hold in ((order or {}).get("refund_holds") or {}).values():
        doc = (hold or {}).get("doc") or {}
        if doc.get("idempotency_key") == idem_key and doc.get("press_token"):
            return dict(doc)
    return None


async def _announce_set_aside(units: Any, store_id: Optional[str], current_user: dict) -> None:
    """F21-3: each piece a return set aside (QUARANTINED) is told to the task
    agent, which raises its 7-day follow-up. Fail-soft."""
    for unit in units or []:
        try:
            from agents.registry import dispatch_event

            await dispatch_event(
                "stock.quarantined",
                {"stock_id": unit["stock_id"], "store_id": unit.get("store_id") or store_id,
                 "reason": unit.get("reason") or "CUSTOMER_RETURN_DAMAGED", "actor_id": current_user.get("user_id")},
                source="returns_router",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[RETURNS] stock.quarantined dispatch failed: %s", exc)


async def _own_record_or_refuse(coll, doc: Dict[str, Any], held: Dict[str, Any], active_lines: List[ReturnLine],
                                order: Optional[Dict[str, Any]], current_user: dict) -> None:
    """D95(3): the press writes its record and learns who owns the return.

    * Its insert landed, or the record there is its own (the same press
      token: only the acknowledgement was lost): it goes on to place the
      units and answers 201.
    * A record Needs completing wrote: 409, never 201 -- the cash is never
      handed over twice. A DAMAGED / OPENED unit is still set aside (D92(2)),
      on its return slot (the slot that record's Retry stock step picks, so
      it moves once), and noted on that record.
    * Not known either way (the insert raised and the record cannot be read,
      or reads as absent): 503. The doc rides on the hold, so the identical
      re-press makes the SAME insert again (_unconfirmed_press_doc)."""
    rid, order_id = doc["return_id"], doc.get("order_id")
    try:
        stored = _insert_record(coll, doc)
    except RecordUnknown as exc:
        held["unclear"] = True  # it may have landed: nothing is given back
        _keep_order_refund_hold(order_id, rid, extra={"doc": dict(doc)})
        raise HTTPException(status_code=503, detail=RECORD_NOT_CONFIRMED_MESSAGE) from exc
    if stored is None or (stored.get("press_token") == doc.get("press_token") and _is_counter_record(stored)):
        return
    held["unclear"] = True  # finished from Needs completing: nothing is given back here
    logger.error("[RETURNS] return %s was completed from Needs completing while its press ran: 409", rid)
    if stored.get("status") == "COMPLETED" and _return_slot_index_ok():
        units, _ = _quarantine_damaged_units(active_lines, order_id, order, rid, current_user.get("user_id"),
                                             moved_ids=set())
        await _announce_set_aside(units, doc.get("store_id"), current_user)
        if units:
            try:
                coll.update_one({"return_id": rid}, {"$addToSet": {
                    "quarantined_stock_ids": {"$each": [u["stock_id"] for u in units]}}})
            except Exception as exc:  # noqa: BLE001
                logger.warning("[RETURNS] quarantined units of %s not noted on its record: %s", rid, exc)
    raise HTTPException(status_code=409, detail=RECORD_TAKEN_MESSAGE)


class _NoRecord:
    """No returns collection (no database: in-memory doubles). The stock step
    still runs, as its only worker; there is no record to stamp."""

    def update_one(self, *_a: Any, **_k: Any) -> Any:
        from types import SimpleNamespace

        return SimpleNamespace(matched_count=1)


async def _finish_press(coll, doc: Dict[str, Any], active_lines: List[ReturnLine],
                        order: Optional[Dict[str, Any]], current_user: dict) -> Dict[str, Any]:
    """D95(2): everything a counter press does AFTER its record insert has
    won -- the loyalty reversal, then THE stock step of the record
    (_run_stock_step: the one claim, return slots and closing stamp every
    finisher uses, D122). A press that stops in here leaves the record saying
    what is pending: the loyalty sweep settles the points; the next 'Update
    stock' press or the hourly sweep finishes the stock step by running the
    same slots again. Also run by the identical re-press of an unconfirmed
    record. D122(4): the answer says what the stored record says."""
    return_id, order_id, store_id = doc["return_id"], doc.get("order_id"), doc.get("store_id")
    customer_id = doc.get("customer_id")
    points_share = round(float(doc.get("points_paid_share") or 0.0), 2)

    # BUG-099 loyalty reversal: claw back points earned on the original order
    # + restore points redeemed on it. Fail-soft, idempotent on return_id. A
    # genuine failure leaves the record flagged for the sweep. Walk-in / no
    # customer -> skip (walk-ins never earn loyalty).
    loyalty_reversal_failed = False
    points_waived = False  # D28: an admin closed this bill's points; none go back
    if (customer_id and customer_id != "walk-in" and not str(customer_id).startswith("walkin-")
            and not doc.get("goods_only")):  # nothing refunded: the edit already re-gated its points
        try:
            from .loyalty import reverse_for_return as _reverse_loyalty

            _lr = _reverse_loyalty(return_id, order_id, customer_id,
                                   points_paid_share=points_restore_share(order, points_share))
            points_waived = bool(_lr.get("waived"))
            if _lr.get("ok"):
                logger.info(
                    "[RETURNS] loyalty reversed for %s: clawed=%s restored=%s",
                    return_id,
                    _lr.get("earned_clawed", 0),
                    _lr.get("redeemed_restored", 0),
                )
            elif _lr.get("reason") != "missing_ids":
                loyalty_reversal_failed = True
                logger.error(
                    "[RETURNS] loyalty reversal FAILED for %s: %s",
                    return_id,
                    _lr.get("reason"),
                )
        except Exception as exc:  # noqa: BLE001
            loyalty_reversal_failed = True
            logger.error(
                "[RETURNS] loyalty reversal exception for %s: %s", return_id, exc
            )

    # THE stock step, under the record's claim: GOOD units back on the shelf,
    # DAMAGED / OPENED ones set aside, each on its return slot. Fail-soft: a
    # failure never breaks the return -- the step stays open on the record.
    # F9: the counter the goods were handed back at is the fallback physical
    # store when an online order carries no fulfilment stamp.
    step: Dict[str, Any] = {}
    counter = current_user.get("active_store_id")
    try:
        if coll is None:
            step = _retry_claimed(_NoRecord(), {"return_id": return_id}, dict(doc), current_user, counter,
                                  order=order)
        else:
            step = _run_stock_step(coll, return_id, current_user, counter, order=order)
    except _ClaimLost:
        # This press stalled past the claim's age and another finisher (an
        # 'Update stock' press, the sweep) took the step over: it finishes it.
        logger.error("[RETURNS] stock step of %s was taken over while its press ran", return_id)
    except HTTPException as exc:
        logger.error("[RETURNS] stock step of %s not run by its press: %s", return_id, exc.detail)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[RETURNS] restock failed (recorded, not applied): %s", exc)
    await _announce_set_aside(step.pop("set_aside_units", None), store_id, current_user)

    # D84: the return's audit row, before the press answers 201. What is not
    # the stock step's is stamped here; a stamp that cannot be written leaves
    # the points flagged for the sweep (the reversal is idempotent).
    audited = _audit_return_created(doc)
    rec: Optional[Dict[str, Any]] = {**doc, **{k: step[k] for k in (
        "restocked", "restock_applied", "restock_stock_ids", "restock_store_id", "restock_store_ids",
        "restock_store_redirected_from", "restock_store_reason") if k in step}}
    if coll is not None:
        try:
            coll.update_one({"return_id": return_id},
                            {"$set": {"loyalty_reversal_failed": loyalty_reversal_failed, "audited": audited}})
        except Exception as exc:  # noqa: BLE001
            logger.error("[RETURNS] points / audit result of %s not stamped on its record: %s", return_id, exc)
        # D122(4): the answer is read off the stored record -- a closing stamp
        # whose reply was lost, or another request's, reads as what it wrote.
        try:
            rec = coll.find_one({"return_id": return_id})
        except Exception as exc:  # noqa: BLE001 -- unknown: said so below
            logger.warning("[RETURNS] stock step of %s unreadable after its press: %s", return_id, exc)
            rec = None

    units = _stock_lines(active_lines)
    if rec is None:
        rec = doc
        stock_note = ("IMS could not confirm whether its units are back in stock: if 'Update stock' shows on this "
                      "return in Returns > History, press it - do not add them by hand") if units else None
    elif rec.get("restock_applied") or not units:
        # Said on the screen: a piece that went back under a new barcode.
        stock_note = _new_label_note(rec.get("restocked"))
    elif rec.get("restock_in_progress"):
        # Another request holds the step (or this press's closing stamp did
        # not land): the next press or the hourly sweep finishes it.
        stock_note = STOCK_RUNNING_NOTE
    else:
        # The step stays open on the record, with its button. A blocked
        # restock has raised its task, with its cause; any other open step
        # gets ONE task naming the button from the hourly sweep.
        stock_note = STOCK_PENDING_NOTE

    if not audited and doc.get("idempotency_key"):
        # D84: the audit row could not be written. Nothing is paid on a 503;
        # the identical re-press replays this record and writes the row once
        # (_replay_answer). A press without a key cannot be pressed again (it
        # would be a new return): reading its record repairs it (_repair_audit).
        raise HTTPException(status_code=503, detail=RECORD_NOT_CONFIRMED_MESSAGE)
    return _press_answer(rec, points_waived=points_waived, stock_note=stock_note)


def _audit_once(log_id: str, row: Dict[str, Any]) -> bool:
    """D84: ONE audit row under a fixed id. True only when the row is there
    (written now, or by an earlier request), or when there is no audit trail
    at all (no database). False: not confirmed -- the caller answers an error
    that says press again, and the identical retry writes it once."""
    try:
        from ..dependencies import get_audit_repository

        audit = get_audit_repository()
        if audit is None:
            return True
        if audit.find_by_id(log_id):
            return True  # written already (a second insert under this id is refused anyway)
        if audit.create({"log_id": log_id, **row}) is not None:
            return True
        return bool(audit.find_by_id(log_id))  # another request wrote it meanwhile
    except Exception as exc:  # noqa: BLE001
        logger.error("[RETURNS] audit row %s not written: %s", log_id, exc)
        return False


def _audit_return_created(rec: Dict[str, Any]) -> bool:
    """D84: ONE RETURN_CREATED audit row per counter return, under a fixed
    id, written by whichever request finishes the press or replays it: the
    identical re-press of a 503 writes the row its first press never reached,
    and two requests of one press write it once. False: not confirmed."""
    return _audit_once(f"return_created:{rec.get('return_id')}", {
        "action": "RETURN_CREATED",
        "entity_type": "return",
        "entity_id": rec.get("return_id"),
        "store_id": rec.get("store_id"),
        "user_id": rec.get("created_by"),
        "details": {
            "return_type": rec.get("return_type"),
            "returned_value": rec.get("returned_value"),
            "gross_refund": rec.get("gross_refund"),
            "restocking_fee": rec.get("restocking_fee"),
            "net_refund": rec.get("net_refund"),
            "refund_amount": rec.get("refund_amount"),
            "credit_amount": rec.get("credit_amount"),
            "collect_amount": rec.get("collect_amount"),
        },
        "created_at": rec.get("created_at"),
    })


def _mark_audited(return_id: Optional[str]) -> None:
    """The record says its own audit row is written (read repair looks only
    at records that say it is not). Fail-soft: a lost mark is repaired on the
    next read (the row is found under its fixed id)."""
    try:
        _returns_coll().update_one({"return_id": return_id}, {"$set": {"audited": True}})
    except Exception as exc:  # noqa: BLE001
        logger.warning("[RETURNS] audited mark of %s not written: %s", return_id, exc)


def _repair_audit(doc: Optional[Dict[str, Any]]) -> None:
    """D84, read repair: a record that says its audit row was not written
    (``audited`` False: the write failed and nobody pressed again) gets it
    when the record is read (Returns > History, GET /returns/{id}). Only such
    records -- one written before this rule carries no mark and is left as it
    is (no history is rewritten)."""
    if not doc or doc.get("audited") is not False:
        return
    if _audit_complete(doc) if doc.get("recovered") else _audit_return_created(doc):
        _mark_audited(doc.get("return_id"))
        doc["audited"] = True


def _press_answer(rec: Dict[str, Any], *, points_waived: bool, stock_note: Optional[str]) -> Dict[str, Any]:
    """THE answer of a counter press, read off its record: the first answer
    (_finish_press) and the identical re-press of a landed record (the
    replay) say the same. The till's Day-End note reads drawer_auto_netted and
    refund_tenders: a replay without them read as "not netted" and told the
    cashier to enter cash Day-End already nets as a paid-out (deducted
    twice)."""
    gross_refund, restocking_fee = rec.get("gross_refund"), float(rec.get("restocking_fee") or 0.0)
    points_share = round(float(rec.get("points_paid_share") or 0.0), 2)
    pays = round(float(rec.get("net_refund") or 0.0) - points_share, 2)
    fee_note = (
        f" (gross Rs {gross_refund} - restocking fee Rs {restocking_fee})"
        if restocking_fee > 0
        else ""
    )
    points_note = ""
    if points_share > 0:
        points_note = (
            f"; Rs {points_share} was paid with points: {POINTS_WAIVED_NOTE}" if points_waived
            else f"; Rs {points_share} paid with points goes back to the customer's points"
        )
    message = {
        "RETURN": f"Refund of Rs {pays} recorded{fee_note}{points_note}",
        "CREDIT_NOTE": f"Store credit of Rs {pays} issued{fee_note}{points_note}",
        "EXCHANGE": "Exchange recorded",
    }.get(rec.get("return_type"), "Return recorded")
    if rec.get("goods_only"):
        message = "Goods back. Nothing refunded: this piece was already taken off the invoice"
    if stock_note:
        message += ". " + stock_note

    return {
        "return_id": rec.get("return_id"),
        "return_type": rec.get("return_type"),
        "returned_value": rec.get("returned_value"),
        "gross_refund": gross_refund,
        # The bill's round off this return gave back (scaled under a fee).
        "round_off": rec.get("round_off"),
        "restocking_fee": rec.get("restocking_fee"),
        "net_refund": rec.get("net_refund"),
        "points_paid_share": rec.get("points_paid_share"),
        # D28: True = this bill's points are settled by head office; none went back.
        "points_waived": points_waived,
        "gst_breakup": rec.get("gst_breakup"),
        "credit_note_number": rec.get("credit_note_number"),
        "refund_amount": rec.get("refund_amount"),
        "refund_method": rec.get("refund_method"),
        "refund_tenders": rec.get("refund_tenders"),
        "collect_method": rec.get("collect_method"),
        "drawer_auto_netted": rec.get("drawer_auto_netted"),
        "credit_amount": rec.get("credit_amount"),
        # The ledger row backing any store-credit portion, so the till can show
        # the customer what was issued (and a caller can verify it exists).
        "credit_entry": rec.get("credit_entry"),
        "collect_amount": rec.get("collect_amount"),
        "settlement": rec.get("settlement"),
        "restocked": rec.get("restocked") or [],
        "restock_applied": bool(rec.get("restock_applied")),
        "restock_stock_ids": rec.get("restock_stock_ids") or [],
        "restock_store_id": rec.get("restock_store_id"),
        "restock_store_ids": rec.get("restock_store_ids") or [],
        "restock_store_redirected_from": rec.get("restock_store_redirected_from"),
        # Without the reason a caller sees redirected_from=<online store> and
        # cannot tell "routed by the fulfilment breakdown" from "fell back to
        # the counter". The persisted doc and the retry response both carry it.
        "restock_store_reason": rec.get("restock_store_reason"),
        "stock_note": stock_note or "",
        "goods_only": bool(rec.get("goods_only")),
        "message": message,
    }


_COMPLETE_RECORD_ROLES = ("ACCOUNTANT", "ADMIN")  # SUPERADMIN auto-passes


@router.get("/needs-completing")
async def needs_completing(current_user: dict = Depends(require_roles(*_COMPLETE_RECORD_ROLES))):
    """Returns > Needs completing: counter returns held by a kept refund hold
    with no finished record -- what is known (credit line, unsaved record,
    cash leg) for the person who completes them. Store-scoped."""
    orders, coll = _orders_coll(), _returns_coll()
    if orders is None or coll is None:
        raise HTTPException(status_code=503, detail="Database not available")
    out: List[Dict[str, Any]] = []
    try:
        bills = list(orders.find({"refund_holds_v": {"$ne": None}}))
        for order in bills:
            store = order.get("store_id")
            if not can_access_store_scoped(store, current_user):
                continue
            for rid, hold in (order.get("refund_holds") or {}).items():
                hold = hold or {}
                if not hold.get("kept"):
                    continue
                # A nothing-paid return whose hold is still kept has a
                # give-back to finish: listed (the hold goes once it is done).
                # D95(4)/(5): a COMPLETED record -- the counter's own included,
                # even one whose answer was lost -- is finished: never listed.
                if coll.find_one({"return_id": rid, "status": "COMPLETED"}):
                    continue
                state = _unfinished_return(rid)
                line = state["line"]
                if not _hold_actionable(hold, line):
                    continue  # a press may still be running (or the line still settling)
                doc = hold.get("doc") or {}
                tenders = doc.get("refund_tenders") or (line or {}).get("undo_on_void", {}).get("refund_tenders") \
                    or hold.get("tenders")
                out.append({
                    "return_id": rid,
                    "order_id": order.get("order_id"),
                    "order_number": order.get("order_number") or hold.get("order_number"),
                    "store_id": hold.get("store_id") or store,
                    "amount": round(float(hold.get("amount") or 0), 2),
                    "at": _money_moved_at(state),
                    "credit_line": ({"type": line.get("type"), "amount": line.get("delta") if line.get("type") != "VOID"
                                     else line.get("void_delta"), "note_number": line.get("note_number")}
                                    if line is not None else None),
                    "cash_leg": round(sum(float(t.get("amount") or 0) for t in _drawer(tenders)), 2),
                    "record_not_saved": bool(doc),
                    "money_known": bool((line is not None and line.get("type") != "VOID") or doc
                                        or hold.get("money_out")),
                })
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="Could not read the unfinished returns - try again.") from exc
    # Completed returns whose cash part is still owed to the customer
    # ("Cash owed - now paid").
    owed: List[Dict[str, Any]] = []
    try:
        for doc in coll.find({"status": "COMPLETED", "owed_amount": {"$gt": 0}, "owed_paid_at": None}):
            if not can_access_store_scoped(doc.get("store_id"), current_user):
                continue
            # D123: a payout already stored (its press answered 503 and was
            # never pressed again) settles the return here -- it is not owed.
            if settle_owed_paid(coll, doc) is None:
                continue
            owed.append({"return_id": doc.get("return_id"), "order_id": doc.get("order_id"),
                         "order_number": doc.get("order_number"), "store_id": doc.get("store_id"),
                         "owed_amount": round(float(doc.get("owed_amount") or 0), 2),
                         "owed_tenders": doc.get("owed_tenders") or []})
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="Could not read the owed returns - try again.") from exc
    # Completed records with pieces still reading sold ("Retry stock step"):
    # GOOD ones to put back and ones to set aside, named until the retry
    # deals with each.
    stock_open: List[Dict[str, Any]] = []
    try:
        for doc in coll.find({"status": "COMPLETED", "recovered": {"$ne": None},
                              "restock_applied": {"$ne": True}}):
            if not can_access_store_scoped(doc.get("store_id"), current_user):
                continue
            state = _recovered_stock_state(doc, _load_order_for_restock(doc.get("order_id")))
            if state["open"]:
                stock_open.append({"return_id": doc.get("return_id"), "order_id": doc.get("order_id"),
                                   "order_number": doc.get("order_number"), "store_id": doc.get("store_id"),
                                   "pieces": _named(state["out"]),
                                   # Damaged or opened (or condition not kept):
                                   # the retry sets these aside, never on sale.
                                   "aside_pieces": _named(state["aside_out"])})
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="Could not read the open stock steps - try again.") from exc
    # Till store-credit / gift-voucher payments taken but never on their bill
    # (the unbilled tasks' list): each has one action, "Give back this
    # unbilled payment" (money review 20).
    from datetime import timedelta

    from .customers import PENDING_TIMEOUT_SECONDS, unbilled_legs, voucher_leg_needs_cash

    unbilled: List[Dict[str, Any]] = []
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=PENDING_TIMEOUT_SECONDS)).isoformat()
        for leg in unbilled_legs(cutoff):
            order = leg.get("order") or {}
            if not leg["unresolved"] or not can_access_store_scoped(order.get("store_id") or leg.get("store_id"),
                                                                    current_user):
                continue
            unbilled.append({"key": leg["key"], "kind": leg["kind"], "amount": round(leg["amount"], 2),
                             "order_id": leg["order_id"], "order_number": order.get("order_number"),
                             "store_id": order.get("store_id") or leg.get("store_id"),
                             "customer_id": leg.get("customer_id") or order.get("customer_id"),
                             "voucher_code": leg.get("voucher_code"),
                             # Paid back in cash: the row asks where the cash comes from.
                             "cash_payout": leg["kind"] == "GIFT_VOUCHER" and voucher_leg_needs_cash(
                                 leg.get("voucher"), order, leg["key"])})
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="Could not read the unbilled payments - try again.") from exc
    return {"items": sorted(out, key=lambda r: str(r.get("at") or "")), "owed": owed, "unbilled": unbilled,
            "stock_open": stock_open}


class GiveBackBody(BaseModel):
    key: str  # the leg's id, POSPAY:<order>:<leg>
    # Only for a voucher leg paid back in cash (an expired or cancelled voucher
    # on a walk-in bill): THE cash rule (_place_cash_legs).
    cash_paid_from: Optional[Literal["STORE_DRAWER", "HQ"]] = None


@router.post("/unbilled-payments/give-back")
async def give_back_unbilled_payment(
    body: GiveBackBody = Body(...),
    current_user: dict = Depends(require_roles(*_COMPLETE_RECORD_ROLES)),
):
    """"Give back this unbilled payment" (money review 20): THE one door for a
    till store-credit or gift-voucher payment that was taken but never reached
    its bill. Claims the leg first, refuses a leg on its bill, credits once,
    then marks it given back. Accounts / Admin; store-scoped; audited."""
    from .customers import give_back_unbilled_leg

    return give_back_unbilled_leg(body.key.strip(), current_user, body.cash_paid_from)


@router.get("")
@router.get("/")
async def list_returns(
    store_id: Optional[str] = Query(None),
    return_type: Optional[str] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    current_user: dict = Depends(get_current_user),
):
    """List returns, store-scoped, newest first.

    Admins may read every shop; area managers may read their assigned shops.
    Other roles default to their active shop. Explicit shop filters are checked
    by the shared store-access rule.
    """
    coll = _returns_coll()
    if coll is None:
        # D109(1): never an empty history for a list that could not be read.
        raise HTTPException(status_code=503, detail=HISTORY_UNREADABLE_MESSAGE)

    roles = current_user.get("roles", []) or []
    is_admin, own_stores = user_store_scope(current_user)
    if not store_id and "AREA_MANAGER" in roles and not is_admin:
        # Legacy membership can contain null/blank entries. Mongo's $in:[None]
        # also matches unattributed rows, so only actual shop IDs may be queried.
        effective_store = {"$in": sorted(s for s in own_stores if isinstance(s, str) and s)}
    else:
        effective_store = resolve_store_scope(store_id, current_user)

    # A "Cash owed - now paid" payout row is a drawer leg of an earlier
    # return, never a Rs 0 return of its own in the history.
    query: Dict[str, Any] = {"payout_of": None}
    if effective_store:
        query["store_id"] = effective_store
    if return_type:
        query["return_type"] = return_type

    try:
        total = coll.count_documents(query)
        cursor = (
            coll.find(query, {"_id": 0}).sort("created_at", -1).skip(skip).limit(limit)
        )
        returns = list(cursor)
    except Exception as exc:  # noqa: BLE001
        # D109(1): staff are sent here to press 'Update stock' (D95(4)); an
        # empty list would read as "nothing to do".
        logger.warning("[RETURNS] list failed: %s", exc)
        raise HTTPException(status_code=503, detail=HISTORY_UNREADABLE_MESSAGE) from exc

    for doc in returns:
        _repair_audit(doc)  # D84: only a record that says its audit row is not written
    return {"returns": returns, "total": total}


@router.get("/{return_id}")
async def get_return(
    return_id: str = Path(..., description="Return ID"),
    current_user: dict = Depends(get_current_user),
):
    """Get a single return by id."""
    coll = _returns_coll()
    if coll is None:
        raise HTTPException(status_code=503, detail=RETURN_UNREADABLE_MESSAGE)
    try:
        doc = coll.find_one({"return_id": return_id}, {"_id": 0})
    except Exception as exc:  # noqa: BLE001 -- unreadable is never "not found"
        logger.warning("[RETURNS] get failed: %s", exc)
        raise HTTPException(status_code=503, detail=RETURN_UNREADABLE_MESSAGE) from exc
    # Missing, foreign-shop and unattributed rows have the same response to a
    # store-scoped caller, so guessing an ID cannot reveal customer/refund data.
    doc = in_reach_or_404(doc, current_user, "Return not found")
    _repair_audit(doc)  # D84: a record whose audit row was never written gets it on a read
    return doc


class CompleteRecordBody(BaseModel):
    # The person finishing the record answers ONE question: was the cash
    # part of the refund paid out (Yes / No), or was nothing paid at all
    # (the return stopped before any money moved)?
    cash_leg_paid: Optional[bool] = None
    nothing_paid: bool = False
    note: str = ""


def _unfinished_return(return_id: str) -> Dict[str, Any]:
    """What IMS holds for an unfinished counter return: its credit line, the
    bill (by the refund hold) and the hold. Raises 503 when unreadable."""
    ledger, orders = _ledger_coll(), _orders_coll()
    try:
        line = ledger.find_one({"entry_id": f"{return_id}:credit"}) if ledger is not None else None
        order = (orders.find_one({f"refund_holds.{return_id}": {"$exists": True}}) if orders is not None else None)
        if order is None and line is not None and orders is not None:
            order = orders.find_one({"order_id": (line.get("undo_on_void") or {}).get("order_id") or line.get("order_id")})
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="Could not read this return - try again.") from exc
    hold = ((order or {}).get("refund_holds") or {}).get(return_id) or {}
    return {"line": _real_credit_line(line), "order": order or {}, "hold": hold}


def _real_credit_line(line: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """A return's credit line, or None when there is none -- the fence
    "Nothing was paid" writes at its id (scl.FENCED, D85) is no credit line."""
    return None if line is not None and line.get("type") == scl.FENCED else line


def _money_moved_at(state: Dict[str, Any]) -> Optional[str]:
    """When the money of an unfinished return REALLY moved (its drawer day):
    the unsaved doc's date, else its credit line's original date (a finish in
    a later month redates the line -- redated_from keeps the real day), else
    the hold's. The GST date is decided separately (customers._finish_dates)."""
    line, hold = state["line"] or {}, state["hold"]
    return ((hold.get("doc") or {}).get("created_at") or line.get("redated_from") or line.get("created_at")
            or hold.get("at"))


def _drawer(tenders: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    return [t for t in (tenders or []) if str(t.get("method") or "") not in _REFUND_NON_DRAWER]


def _task_cash_owed(rid: str, amount: float, store_id: Optional[str], order_id: Optional[str]) -> None:
    try:
        from ..dependencies import get_task_repository
        from ..services.task_triggers import create_system_task

        create_system_task(
            get_task_repository(),
            title=f"Pay customer Rs {amount:.2f} for return {rid} (cash part never paid)",
            description=(f"Return {rid} on order {order_id}: its record was completed and the person said the "
                         f"cash part (Rs {amount:.2f}) was never paid. The customer is owed it: pay it, then "
                         "press 'Cash owed - now paid' in Returns > Needs completing."),
            priority="P1",
            category="Accounts",
            store_id=store_id,
            dedupe_ref=f"return_cash_owed:{rid}",
            extra={"link": f"/returns?panel=needs-completing&return={rid}",
                   "payload": {"order_id": order_id, "return_id": rid, "amount": amount}},
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("[RETURNS] cash-owed task not raised for %s: %s", rid, exc)


@router.post("/{return_id}/complete-record", status_code=201)
async def complete_return_record(
    return_id: str = Path(..., description="Return ID"),
    body: CompleteRecordBody = Body(...),
    current_user: dict = Depends(require_roles(*_COMPLETE_RECORD_ROLES)),
):
    """Returns > Needs completing (money reviews 12-14): finish a counter
    return whose record never landed. The person answers ONE question:

    * cash_leg_paid True / False -- money moved (its store credit settled, its
      record could not be saved, or the counter finished its money step): the
      doc is written COMPLETED, its GST date when the money moved (a locked
      month dates the first open day, flagged) and its drawer day when the cash
      moved. An unpaid cash part is kept OFF the drawer legs as OWED, with a
      P1 "pay the customer" task (Accounts mark it paid on the doc later).
    * nothing_paid -- it stopped before any money moved: the hold and the unit
      claims go back and the credit-note number is written off, each ONCE.

    Store-scoped -- the check runs before anything is read back. A hold that
    may belong to a press still running is refused (409). Idempotent: an
    existing doc is returned; a nothing-paid one re-runs its unfinished steps."""
    if body.nothing_paid == (body.cash_leg_paid is not None):
        raise HTTPException(status_code=422, detail=(
            "Answer one question: was the cash part paid (yes / no), or was nothing paid at all?"))
    coll = _returns_coll()
    if coll is None:
        raise HTTPException(status_code=503, detail="Database not available")
    try:
        existing = coll.find_one({"return_id": return_id})
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="Could not read the returns - try again.") from exc
    state = _unfinished_return(return_id)
    line, order, hold = state["line"], state["order"], state["hold"]
    spec = (line or {}).get("undo_on_void") or {}
    store_id = ((existing or {}).get("store_id") or (line or {}).get("store_id") or hold.get("store_id")
                or order.get("store_id"))
    # The store check FIRST: a guessed id never reads another shop's record back.
    if not (existing or line or hold) or not can_access_store_scoped(store_id, current_user):
        raise HTTPException(status_code=404, detail="Return not found.")
    if existing is not None:
        existing = dict(existing)
        existing.pop("_id", None)
        released = None
        if existing.get("status") == "NOTHING_PAID":
            released = _nothing_paid_steps(return_id, line, existing, current_user)
        if (existing.get("recovered") and float(existing.get("owed_amount") or 0) > 0
                and not existing.get("owed_paid_at")):
            # A lost answer may have left OWED without its task: deduped.
            _task_cash_owed(return_id, float(existing["owed_amount"]), store_id, existing.get("order_id"))
        if existing.get("recovered") and existing.get("status") == "COMPLETED":
            _task_units_not_placed(existing)  # likewise its stock task (deduped)
        if existing.get("recovered") and existing.get("audited") is False:
            # D84: the answer that wrote this record could not write its audit
            # row (or stopped before it): this press writes it, once.
            _audit_complete_or_503(existing)
        # D95(4): the counter's own record (or an earlier answer here) owns
        # the return: nothing is written, nothing is asked again.
        if released is False:
            return {**_replayed(existing), "hold_released": False, "message": NOTHING_PAID_PENDING}
        return {**_replayed(existing), **({"hold_released": True} if released else {})}
    if line is not None and line.get("type") == "ISSUING":
        raise HTTPException(status_code=409, detail=(
            "This return's store credit is still being confirmed - it settles by itself within 10 "
            "minutes. Complete the record then."))
    if hold and not _hold_actionable(hold, line):
        raise HTTPException(status_code=409, detail=HOLD_STILL_RUNNING)
    credit_landed = line is not None and line.get("type") != "VOID"
    doc_kept = dict(hold.get("doc") or {})
    order_id = spec.get("order_id") or order.get("order_id") or doc_kept.get("order_id")
    now = utc_now_iso()
    recovered = {"by": current_user.get("user_id"), "at": now, "note": body.note or "",
                 "cash_leg_paid": body.cash_leg_paid, "nothing_paid": body.nothing_paid}

    if body.nothing_paid:
        if credit_landed or doc_kept or hold.get("money_out"):
            raise HTTPException(status_code=409, detail=(
                "Money moved on this return (store credit, or the counter finished its refund), so it "
                "cannot be marked as nothing paid. Answer whether the cash part was paid."))
        return _complete_nothing_paid(return_id, line, order, hold, store_id, recovered, current_user)

    if not credit_landed and not doc_kept and not hold.get("money_out"):
        raise HTTPException(status_code=409, detail=(
            "IMS gave nothing on this return (no store credit, no saved record). If cash was handed over "
            "anyway, Accounts records it by hand; otherwise answer 'Nothing was paid'."))

    # The GST date is when the money moved -- a locked or filed month dates
    # the first open day, flagged (customers._finish_dates, the rule every
    # ledger row follows). The DRAWER day is when the cash really moved,
    # never redated: the Day-End readers window refunds by it.
    from .customers import _audit_credit_event, _finish_dates

    moved_at = _money_moved_at(state) or now
    redate = _finish_dates({"entry_id": f"return:{return_id}", "created_at": moved_at})
    created_at = redate.get("created_at", moved_at)

    def _split(tenders):
        """(drawer-netted legs, OWED legs, owed amount): an unpaid cash part
        stays OFF refund_tenders, so no Day-End reader ever nets it."""
        if body.cash_leg_paid or not tenders:
            return tenders, [], 0.0
        paid = [t for t in tenders if str(t.get("method") or "") in _REFUND_NON_DRAWER]
        owed = [{**t, "status": "OWED"} for t in tenders if str(t.get("method") or "") not in _REFUND_NON_DRAWER]
        return paid, owed, round(sum(float(t.get("amount") or 0) for t in owed), 2)

    facts = hold
    if doc_kept:
        doc = doc_kept
        doc.pop("_id", None)
        tenders, owed_legs, owed = _split(doc.get("refund_tenders"))
        doc.update(refund_tenders=tenders)
        source = "unsaved doc"
    else:
        if not credit_landed and (facts.get("net_amount") is None or facts.get("gst_view") is None):
            raise HTTPException(status_code=409, detail=(
                "This return's figures were not kept, so its record cannot be rebuilt here. Accounts "
                "record it by hand."))
        base = line if credit_landed else {}
        tenders_in = spec.get("refund_tenders") or facts.get("tenders")
        tenders, owed_legs, owed = _split(tenders_in)
        credit = round(float(base.get("delta") or 0), 2)
        drawer = round(sum(float(t.get("amount") or 0) for t in _drawer(tenders_in)), 2)
        rtype = spec.get("return_type") or facts.get("return_type") or ("RETURN" if tenders_in else "CREDIT_NOTE")
        gst = facts.get("gst_view")
        if gst is None and base.get("taxable") is not None and base.get("tax") is not None:
            tv, t = float(base["taxable"]), float(base["tax"])
            rate = base.get("gst_rate")
            gst = {"taxable": tv, "tax": t, "gross": round(tv + t, 2), "gst_rate": rate,
                   "by_rate": {str(rate): {"taxable": tv, "tax": t, "gross": round(tv + t, 2)}} if rate else {}}
        # The whole refund: its credit note covers all of it; the reserved
        # amount, never more (it stays inside the cap).
        net = facts.get("net_amount") if facts.get("net_amount") is not None else round(credit + drawer, 2)
        # The points-paid part went back as points, never in the money.
        points_share = round(float(facts.get("points_paid_share") or 0.0), 2)
        doc = {
            "return_id": return_id,
            "order_id": order_id,
            "order_number": order.get("order_number") or facts.get("order_number"),
            "customer_id": base.get("customer_id") or facts.get("customer_id"),
            "customer_name": order.get("customer_name") or "",
            "store_id": store_id,
            "return_type": rtype,
            # The return-line shape every reader counts (the over-return
            # book reads return_qty and order_item_id).
            "items": [{"order_item_id": ln.get("item_id"), "item_id": ln.get("item_id"),
                       "product_id": ln.get("ims_product_id") or ln.get("product_id"),
                       "return_qty": float(ln.get("qty") or 0),
                       "sku": ln.get("sku") or "", "product_name": ln.get("product_name") or "",
                       # As returned, when the press kept it (_retry_lines): a
                       # piece whose condition was not kept is set aside (D6).
                       **{k: ln[k] for k in ("condition", "restock") if ln.get(k) is not None}}
                      for ln in (spec.get("lines") or facts.get("lines") or [])],
            "replacement_items": [],
            "gross_refund": base.get("gross_refund") or facts.get("gross_refund") or net,
            "restocking_fee": base.get("restocking_fee") or facts.get("restocking_fee") or 0.0,
            # The kept round-off share (a restocking fee is never refunded
            # later as round off).
            "round_off": facts.get("round_off") or 0.0,
            "net_refund": net,
            "points_paid_share": points_share,
            "gst_breakup": gst,
            "credit_note_number": base.get("note_number") or facts.get("note_number"),
            "refund_amount": round(net - points_share, 2) if rtype == "RETURN" else None,
            "refund_method": "STORE_CREDIT" if rtype == "CREDIT_NOTE" else None,
            "refund_tenders": tenders if rtype == "RETURN" else None,
            "drawer_auto_netted": bool(rtype == "RETURN" and _drawer(tenders)),
            "credit_amount": credit,
            "credit_entry": {k: v for k, v in base.items() if k != "_id"} or None,
            "restocked": [],
            "restock_applied": False,
            "restock_stock_ids": [],
            "created_by": current_user.get("user_id"),
            # A goods-only press (a piece already taken off the invoice) stays
            # one: Rs 0, never read as a refund, no points to reverse.
            **({"goods_only": True} if facts.get("goods_only") else {}),
            "idempotency_key": facts.get("idempotency_key"),
            "idempotency_fingerprint": facts.get("idempotency_fingerprint"),
            # Nothing kept says whether the press reached its loyalty reversal,
            # so the sweep (reconcile_loyalty_reversals) settles it: the engine
            # is idempotent on the return, and a reversal already made moves
            # nothing and clears this. A kept doc already holds the press's answer.
            "loyalty_reversal_failed": not facts.get("goods_only"),
        }
        source = "credit line" if credit_landed else "held refund"
    if owed:
        doc.update(owed_tenders=owed_legs, owed_amount=owed)
    # D95(4): the press never places a unit before its own record has landed,
    # so a record written here means its units are NOT placed yet: the stock
    # step stays open on the record, with its task and the panel's Retry
    # stock step (D7). What is still out is read piece by piece, from the
    # stock itself (_recovered_stock_state). A doc kept by an older build's
    # press, which restocked BEFORE its insert, keeps that press's answer.
    units_out = bool(_recovered_stock_state(doc, order)["open"])
    doc.update(status="COMPLETED", created_at=created_at, drawer_at=moved_at, stock_pending=units_out,
               audited=False,  # D84: True once its RETURN_RECORD_COMPLETED row is written
               recovered=dict(recovered, source=source, redated_from=redate.get("redated_from"),
                              redated_cross_fy=redate.get("redated_cross_fy")))
    for stale_mark in ("restock_in_progress", "restock_claim", "restock_started_at"):
        doc.pop(stale_mark, None)
    try:
        # D95(1): THE insert-once every writer of this return's record makes.
        # The counter's own record already there: nothing is written here.
        stored = _insert_record(coll, doc)
    except RecordUnknown as exc:
        raise HTTPException(status_code=503, detail="The record could not be saved - nothing changed. Try again.") from exc
    if stored is not None and not _own_recovered(stored, recovered):
        return _replayed(stored)
    # This answer's own record (landed now, or landed with only its
    # acknowledgement lost): its tasks and its audit row follow.
    if owed:
        _task_cash_owed(return_id, owed, store_id, order_id)
    if units_out:
        _task_units_not_placed(doc)
    if redate.get("redated_from"):
        _audit_credit_event("RETURN_RECORD_REDATED", {"entry_id": f"return:{return_id}", "store_id": store_id,
                                                      "order_id": order_id})
    _audit_complete_or_503(doc)
    return {**doc, "message": "Return record completed. " + _recovered_stock_note(doc, order)
            + (f" The customer is owed Rs {owed:.2f} - a task was raised." if owed else ""),
            # The panel offers Retry stock step exactly when the message does.
            "stock_step_open": units_out}


def _task_units_not_placed(doc: Dict[str, Any], *, refused: bool = False) -> bool:
    """D95(4): ONE P1 task for a record whose returned units are not placed
    yet (its press stopped, or Needs completing wrote it), naming the button
    that places them -- no unit is left without a task and a button. The
    record remembers it was raised (the stock sweep never raises it again
    once a person closed it). ``refused`` (D122(5)): a person tried to close
    the task with the units still out -- the open task is rewritten to name
    the button and marked, so the close is refused once only."""
    rid = doc.get("return_id")
    if not doc.get("stock_pending") or (doc.get("stock_task_raised") and not refused):
        return bool(doc.get("stock_task_raised"))
    # A standing block keeps its task's own cause and action (the button
    # cannot work until it is fixed); only an open step names the button.
    raised = _raise_restock_blocked_task(
        rid, doc.get("order_id"), doc.get("store_id"), _stock_lines(doc.get("items")), doc.get("store_id"),
        counter_stopped=not _standing_block(doc), in_panel=bool(doc.get("recovered")), close_refused=refused,
        historical=doc.get("historical") if isinstance(doc.get("historical"), bool) else None,
        order_number=doc.get("order_number"))
    if raised:
        try:
            _returns_coll().update_one({"return_id": rid}, {"$set": {"stock_task_raised": True}})
        except Exception as exc:  # noqa: BLE001 -- deduped on its ref: a second raise is a no-op
            logger.warning("[RETURNS] stock task of %s not noted on its record: %s", rid, exc)
    return raised


def _standing_block(doc: Dict[str, Any]) -> bool:
    """The record's stock step is BLOCKED for a standing reason (its last run
    found no physical shop for an online order, or could not read the
    order): its blocked-restock task names the cause and the one action."""
    return doc.get("restock_store_reason") == _RESTOCK_ROUTE_UNRESOLVED


class OwedPaidBody(BaseModel):
    method: Literal["CASH", "UPI", "CARD", "BANK_TRANSFER"] = "CASH"
    # CASH: from the shop's drawer (netted at Day-End) or by HQ (recorded,
    # never netted) -- the advance-refund rule (_place_cash_legs).
    cash_paid_from: Optional[Literal["STORE_DRAWER", "HQ"]] = None
    note: str = ""


@router.post("/{return_id}/owed-paid", status_code=201)
async def mark_owed_paid(
    return_id: str = Path(..., description="Return ID"),
    body: OwedPaidBody = Body(...),
    current_user: dict = Depends(require_roles(*_COMPLETE_RECORD_ROLES)),
):
    """"Cash owed - now paid" (money review 14): the unpaid cash part of a
    completed return is paid to the customer TODAY. Books the drawer leg on
    the day it is paid (a payout record the Day-End readers net on that day,
    with no refund amount of its own -- the return already counts it) and
    closes the pay-the-customer task. Once only; store-scoped."""
    coll = _returns_coll()
    if coll is None:
        raise HTTPException(status_code=503, detail="Database not available")
    try:
        doc = coll.find_one({"return_id": return_id, "status": "COMPLETED"})
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="Could not read the return - try again.") from exc
    in_reach_or_404(doc, current_user, "Return not found.")
    owed = round(float(doc.get("owed_amount") or 0), 2)
    if owed <= 0:
        raise HTTPException(status_code=409, detail="Nothing is owed on this return.")
    # The payout row is THE record of the payment, written FIRST under a
    # fixed _id: a re-press (or a lost answer) replays the STORED payment --
    # its method, its cash source, its day -- never the new answer, and the
    # return is marked paid from it afterwards (money review 16).
    try:
        payout = coll.find_one({"_id": f"payout:{return_id}"})
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="Could not read the return - try again.") from exc
    first = payout is None
    if first:
        legs, outside = _place_cash_legs([{"method": body.method, "amount": owed}], body.cash_paid_from,
                                         doc.get("store_id"))
        now = utc_now_iso()
        payout = {
            "_id": f"payout:{return_id}",
            "return_id": f"{return_id}-PAYOUT", "payout_of": return_id, "order_id": doc.get("order_id"),
            "store_id": doc.get("store_id"), "return_type": "RETURN", "status": "COMPLETED",
            "net_refund": 0.0, "refund_amount": 0.0, "credit_amount": 0.0, "items": [],
            "refund_tenders": legs, "paid_outside_drawer": outside or None, "method": body.method,
            "cash_paid_from": body.cash_paid_from if body.method == "CASH" else None,
            "drawer_auto_netted": bool(legs), "gst_breakup": None, "credit_note_number": None,
            "created_at": now, "drawer_at": now, "created_by": current_user.get("user_id"), "note": body.note or "",
        }
        try:
            coll.insert_one(dict(payout))
        except Exception as exc:  # noqa: BLE001 -- another press wrote it first (or a lost answer)
            try:
                stored = coll.find_one({"_id": f"payout:{return_id}"})
            except Exception:  # noqa: BLE001
                stored = None
            if stored is None:
                raise HTTPException(status_code=503, detail=(
                    "The payment could not be booked - press again (it is booked once).")) from exc
            payout, first = stored, False
    # The return is settled as paid FROM the stored payment (its audit row,
    # then its mark, then its task): the one rule every reader of an owed
    # return runs too (D123), so a 503 here that nobody presses again never
    # leaves a paid return on the owed list.
    problem = settle_owed_paid(coll, doc, payout, current_user)
    if problem == "audit":
        raise HTTPException(status_code=503, detail=(
            "The payment is booked, but its audit entry could not be written. Press again."))
    if problem:
        raise HTTPException(status_code=503, detail=(
            "The payment is booked but the return could not be marked - press again."))
    return {"return_id": return_id, "owed_paid": owed, "method": payout.get("method") or body.method,
            "cash_paid_from": payout.get("cash_paid_from"),
            "replayed": not first, "message": f"Rs {owed:.2f} booked as paid to the customer."}


def settle_owed_paid(coll, doc: Dict[str, Any], payout: Optional[Dict[str, Any]] = None,
                     actor: Optional[dict] = None) -> Optional[str]:
    """D123: THE rule that settles a return's owed cash as paid, read through
    its STORED payout row (fixed id ``payout:<return id>``, written first by
    'Cash owed - now paid'). Every reader of an owed return runs it -- that
    door, the owed list (Needs completing), closing the 'Pay customer' task,
    the hourly sweep -- so a payout whose press answered 503 and was never
    pressed again still takes the return off the owed list and closes its
    task (the D110 rule: every reader settles).

    In the door's order (D84): the audit row under its fixed id FIRST, then
    the mark on the return, then the task. None: settled (now or earlier).
    "unpaid": no payout row -- the cash is still owed. "unread" / "audit" /
    "mark": not settled this time; the return stays owed and the next reader
    tries again. ``payout``: the row, when the caller already holds it."""
    rid = doc.get("return_id")
    if doc.get("owed_paid_at"):
        return None
    if payout is None:
        try:
            payout = coll.find_one({"_id": f"payout:{rid}"})
        except Exception as exc:  # noqa: BLE001 -- unknown: still shown as owed
            logger.warning("[RETURNS] payout row of %s unreadable: %s", rid, exc)
            return "unread"
        if payout is None:
            return "unpaid"
    owed = round(float(doc.get("owed_amount") or 0), 2)
    method = payout.get("method")
    if not _audit_once(f"return_owed_paid:{rid}", {
            "action": "RETURN_RECORD_COMPLETED", "entity_type": "return", "entity_id": rid,
            "store_id": doc.get("store_id"), "user_id": payout.get("created_by"),
            "details": {"owed_paid": owed, "method": method, "cash_paid_from": payout.get("cash_paid_from"),
                        "note": payout.get("note") or ""},
            "created_at": payout.get("created_at")}):
        return "audit"
    try:
        coll.update_one({"return_id": rid, "status": "COMPLETED", "owed_paid_at": None},
                        {"$set": {"owed_paid_at": payout.get("created_at"), "owed_paid_by": payout.get("created_by"),
                                  "owed_paid_method": method, "owed_paid_from": payout.get("cash_paid_from")}})
    except Exception as exc:  # noqa: BLE001 -- the payout stands; the next reader marks the return
        logger.warning("[RETURNS] return %s paid, not marked: %s", rid, exc)
        return "mark"
    _close_task(f"return_cash_owed:{rid}", actor or {"user_id": payout.get("created_by")},
                f"Paid Rs {owed:.2f} by {method}")
    return None


def settle_owed_for_task(return_id: str, current_user: dict) -> None:
    """D123: someone closes the 'Pay customer' task -- a return whose payout
    is already stored is settled as paid first (fail-soft: the task closes
    either way, as it always could)."""
    coll = _returns_coll()
    if coll is None or not return_id:
        return
    try:
        doc = coll.find_one({"return_id": return_id, "status": "COMPLETED"})
    except Exception as exc:  # noqa: BLE001
        logger.warning("[RETURNS] owed return %s unreadable while its task is closed: %s", return_id, exc)
        return
    if doc and round(float(doc.get("owed_amount") or 0), 2) > 0:
        settle_owed_paid(coll, doc, actor=current_user)


def _close_task(dedupe_ref: str, current_user: dict, note: str, match: Optional[dict] = None) -> None:
    """Close the active tasks on `dedupe_ref` (only those also matching `match`). Never raises."""
    try:
        from ..dependencies import get_task_repository
        from ..services.task_triggers import _ACTIVE

        repo = get_task_repository()
        tasks = getattr(repo, "collection", None)
        if tasks is not None:
            tasks.update_many({**(match or {}), "source_ref": dedupe_ref, "status": {"$in": sorted(_ACTIVE)}},
                              {"$set": {"status": "COMPLETED", "completed_at": utc_now_iso(),
                                        "completed_by": current_user.get("user_id"), "completion_notes": note}})
    except Exception as exc:  # noqa: BLE001
        logger.warning("[RETURNS] task %s not closed: %s", dedupe_ref, exc)


def _own_recovered(stored: Dict[str, Any], recovered: Dict[str, Any]) -> bool:
    """The record that is there is the one THIS answer just wrote: its insert
    landed and only the acknowledgement was lost (who answered, and when).
    Its writer finishes its steps; anyone else's record is only read."""
    mine = stored.get("recovered")
    return (isinstance(mine, dict) and mine.get("by") == recovered.get("by")
            and mine.get("at") == recovered.get("at"))


def _audit_complete(rec: Dict[str, Any]) -> bool:
    """D84: ONE RETURN_RECORD_COMPLETED audit row per record Needs completing
    wrote, under a fixed id (who answered, what, when: the record's own
    ``recovered``), written by the answer that wrote the record or by the next
    press / read of it. False: not confirmed."""
    answer = rec.get("recovered") if isinstance(rec.get("recovered"), dict) else {}
    return _audit_once(f"return_completed:{rec.get('return_id')}", {
        "action": "RETURN_RECORD_COMPLETED", "entity_type": "return", "entity_id": rec.get("return_id"),
        "store_id": rec.get("store_id"), "user_id": answer.get("by"), "details": answer,
        "created_at": answer.get("at")})


def _audit_complete_or_503(rec: Dict[str, Any]) -> None:
    """D84: the audit row before the success answer, or an error that says
    press again (the record is there: the next press writes only the row)."""
    if not _audit_complete(rec):
        raise HTTPException(status_code=503, detail=RECORD_AUDIT_AGAIN_MESSAGE)
    _mark_audited(rec.get("return_id"))


_MONEY_MOVED = ("Money moved on this return (store credit, or the counter finished its refund), so it "
                "cannot be marked as nothing paid. Answer whether the cash part was paid.")


def _fence_void_move(row: Dict[str, Any]) -> None:
    """D85: a VOID credit line's balance move could still land late (a
    stalled press) and be healed beside a NOTHING_PAID record. THE fence on
    the customer decides (customers.fence_credit_move): fenced only while it
    has not landed -- from then on it never can. Landed first: 409, the money
    moved. Unknown: 503."""
    from .customers import fence_credit_move

    landed = fence_credit_move(get_customer_repository(), row.get("customer_id"), row.get("entry_id"))
    if landed is None:
        raise HTTPException(status_code=503, detail=(
            "Could not mark this return as nothing paid just now - nothing was changed. Try again."))
    if landed:
        raise HTTPException(status_code=409, detail=_MONEY_MOVED)


def _take_from_the_press(return_id: str, order_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """D85: "Nothing was paid" and the counter press it takes over can never
    both land. Two writes, each on the key the press itself writes through:

    1. the press's credit line id ('<return id>:credit') is taken by a
       FENCED row (insert on _id) -- a press stalled before its credit finds
       it there and issues nothing (customers._post_ledger_credit); a live
       credit line already there means money moved or is settling (409); a
       VOID one (never landed) is past its posting and stays the line;
    2. the hold is marked taken (NOTHING_PAID_MARK) in one compare-and-set
       that also requires no money out -- every later fence of the press
       (fence_bill_hold: its unit claim, its credit, its cash money-out mark)
       refuses; a press whose money-out mark landed first wins (409, the
       fence row is taken back).

    Returns the hold as taken (its final facts), {} when it is gone (its
    owner gave everything back before releasing it), or raises. A lost
    acknowledgement is read back; anything unknown is 503 with nothing
    given back."""
    ledger = _ledger_coll()
    eid = f"{return_id}:credit"
    if ledger is not None:
        try:
            ledger.insert_one({"_id": eid, "entry_id": eid, "type": scl.FENCED, "return_id": return_id,
                               "applied": False, "fenced_at": utc_now_iso(), "reason": "nothing was paid"})
        except Exception as exc:  # noqa: BLE001 -- the press's line, our own fence, or no answer
            try:
                row = ledger.find_one({"entry_id": eid})
            except Exception:  # noqa: BLE001
                row = None
            if row is None:
                logger.error("[RETURNS] fence for %s not confirmed: %s", return_id, exc)
                raise HTTPException(status_code=503, detail=(
                    "Could not mark this return as nothing paid just now - nothing was changed. Try again."))
            # A VOID line (the reconciler found its credit never landed) is the
            # press's own, already past its posting: it fences it as well.
            if row.get("type") == "VOID":
                _fence_void_move(row)
            if row.get("type") not in (scl.FENCED, "VOID"):
                if row.get("type") == "ISSUING":
                    raise HTTPException(status_code=409, detail=(
                        "This return's store credit is still being confirmed - it settles by itself within 10 "
                        "minutes. Complete the record then."))
                raise HTTPException(status_code=409, detail=_MONEY_MOVED)
    repo = get_order_repository()
    if not order_id or repo is None or not callable(getattr(repo, "update_if", None)):
        return None
    for _ in range(8):
        try:
            order = repo.read_or_raise(order_id) or {}
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=503, detail="Could not read this bill - nothing was changed. Try again.") from exc
        holds = dict(order.get("refund_holds") or {})
        mine = holds.get(return_id)
        if mine is None:
            return {}
        if mine.get("money_out") or mine.get("doc"):
            # The press's money-out mark landed first: it owns the return.
            if ledger is not None:
                try:
                    ledger.delete_one({"_id": eid, "type": scl.FENCED})
                except Exception as exc:  # noqa: BLE001 -- a stray fence on a cash return moves nothing
                    logger.warning("[RETURNS] fence of %s not taken back: %s", return_id, exc)
            raise HTTPException(status_code=409, detail=_MONEY_MOVED)
        if mine.get(NOTHING_PAID_MARK):
            return mine
        if ledger is not None:
            # The give-back marks the press already stamped on its hold go onto
            # the fence BEFORE the hold is taken (the version below proves none
            # landed since): every owner then reads one set (_step_store).
            marks = {k: v for k, v in mine.items() if any(k == st or k.startswith(f"{st}_") for st in GIVE_BACK_STEPS)}
            if marks:
                try:
                    ledger.update_one({"_id": eid, "type": scl.FENCED}, {"$set": marks})
                except Exception as exc:  # noqa: BLE001 -- nothing taken yet: retryable
                    raise HTTPException(status_code=503, detail=(
                        "Could not mark this return as nothing paid just now - nothing was changed. "
                        "Try again.")) from exc
        holds[return_id] = {**mine, NOTHING_PAID_MARK: True}
        if repo.update_if(order_id, {"refund_holds_v": order.get("refund_holds_v")},
                          {"refund_holds": holds, "refund_holds_v": int(order.get("refund_holds_v") or 0) + 1}):
            return holds[return_id]
    raise HTTPException(status_code=503, detail="This bill is busy - nothing was changed. Try again.")


def _complete_nothing_paid(return_id, line, order, hold, store_id, recovered, current_user):
    """Nothing moved: the press is taken over first (_take_from_the_press,
    D85), then a tombstone doc (status NOTHING_PAID, no money, the lines and
    number it gives back) is written under a fixed _id, then its steps run,
    each ONCE (_nothing_paid_steps)."""
    coll = _returns_coll()
    spec = (line or {}).get("undo_on_void") or {}
    order_id = spec.get("order_id") or order.get("order_id")
    taken = _take_from_the_press(return_id, order_id)
    if taken == {} and line is None:
        # No credit line, and the hold is gone: the press gave its claims and
        # number back before it released it (a release follows every
        # give-back) -- stamped done on the fence, never repeated.
        store = _step_store(order_id, return_id)
        for step in ("claims_released", "number_written_off"):
            if _step_claim(store, step) is True:
                _step_done(store, step)
    elif taken:
        hold = taken
    lines = spec.get("lines") or hold.get("lines") or []
    number = (line or {}).get("note_number") or hold.get("note_number")
    now = recovered["at"]
    tomb = {"return_id": return_id, "order_id": order_id, "store_id": store_id, "status": "NOTHING_PAID",
            "net_refund": 0.0, "refund_amount": 0.0, "credit_amount": 0.0, "items": lines,
            "credit_note_number": number, "created_at": now, "created_by": current_user.get("user_id"),
            "audited": False, "recovered": dict(recovered, source="nothing paid")}
    try:
        # D95(1): the same insert-once; the counter's record already there
        # owns the return and nothing is given back here.
        stored = _insert_record(coll, tomb)
    except RecordUnknown as exc:
        raise HTTPException(status_code=503, detail="The record could not be saved - nothing changed. Try again.") from exc
    if stored is not None and not _own_recovered(stored, recovered):
        return _replayed(stored)
    released = _nothing_paid_steps(return_id, line, tomb, current_user)
    _audit_complete_or_503(tomb)
    if not released:
        return {**tomb, "hold_released": False, "message": NOTHING_PAID_PENDING}
    return {**tomb, "hold_released": True,
            "message": "Nothing was paid on this return: its units and the bill were released, "
                       "and its credit-note number was written off."}


# D59: said only while the hold is still kept (a step another pass claimed is
# younger than the reconciler's timeout, or a step did not finish): never
# "released" before it is.
NOTHING_PAID_PENDING = (
    "Nothing was paid on this return, and that is recorded. Its release is PENDING: a step is still "
    "being finished, so its units and the bill stay held for now. IMS finishes it by itself; press "
    "Complete record again later to check.")


def _nothing_paid_steps(return_id: str, line: Optional[Dict[str, Any]], tomb: Dict[str, Any],
                        current_user) -> bool:
    """The give-backs of a nothing-paid return on THE one set of marks
    (_give_back): a step the counter or the reconciler already did is not done
    again; one they claimed but lost is finished here, once. The hold is
    released only when every step is done (the release is idempotent, so a
    replay finishes a lost one); then the VOID line settles. True only when
    the hold is released (or there was no bill to hold)."""
    order_id, store_id = tomb.get("order_id"), tomb.get("store_id")
    acts: Dict[str, Any] = {"claims_released": lambda: _release_lines(order_id, tomb.get("items") or [])}
    number = tomb.get("credit_note_number")
    if number:
        acts["number_written_off"] = lambda: _record_unused_credit_note(
            number, {"order_id": order_id, "store_id": store_id}, return_id, current_user,
            "return finished with nothing paid")
    if not _give_back(order_id, return_id, store_id, acts, finisher=True, sole_owner=False):
        return False  # the hold stays: the return stays in Needs completing
    store = _step_store(order_id, return_id)
    if order_id:
        if _release_order_refund(order_id, return_id):
            if line is not None and store not in (None, STEP_ERROR):
                _step_claim(store, "hold_released")
                _step_done(store, "hold_released")
        else:
            _step_lost(store, return_id, "hold_released", {"order_id": order_id}, store_id)
            return False
    if line is not None:
        try:
            # Settled only while no step is claimed-but-unstamped (the same
            # rule as customers._finish_void).
            _ledger_coll().update_one({"entry_id": line["entry_id"], "type": "VOID", "$nor": [
                {name: True, f"{name}_done": {"$ne": True}} for name in GIVE_BACK_STEPS]},
                {"$set": {"void_settled": True}})
        except Exception as exc:  # noqa: BLE001
            logger.error("[RETURNS] void %s not marked settled: %s", line.get("entry_id"), exc)
    return True


GIVE_BACK_STEPS = ("claims_released", "hold_released", "number_written_off")


@router.post("/{return_id}/restock")
async def retry_restock(
    return_id: str = Path(..., description="Return ID"),
    current_user: dict = Depends(require_roles(*_RETURN_ROLES)),
):
    """'Update stock' (Returns > History): run the stock step of a return
    whose units never made it back to stock, or finish one that stopped part
    way (_run_stock_step -- the one claim, return slots and closing stamp the
    counter press, the Needs completing panel and the hourly sweep use too).
    Idempotent and race-safe: one piece is one stock row however many times,
    and by however many workers, it is run. No money moves here.

    A record completed in Returns > Needs completing is refused here (403):
    its retry is the panel's, for Accounts and Admin (decision D7).
    """
    # The retrier's own counter: where an online order's goods were handed back.
    answer = _retry_restock(return_id, current_user, current_user.get("active_store_id"))
    await _announce_set_aside(answer.pop("set_aside_units", None), None, current_user)
    return answer


# The slot a unit carries now, and every slot it ever carried (P1-A).
_RETURN_SLOT_INDEXES = ("uniq_stock_unit_return_slot", "uniq_stock_unit_return_slots")
RETURN_SLOT_INDEX_MESSAGE = (
    "The Retry stock step is paused: the database check that keeps one returned piece to "
    "one stock record is not installed. Nothing was changed. Tell head office.")


def _return_slot_index_ok() -> bool:
    """Is uniq_stock_unit_return_slot on the stock? It IS the D45(a)
    guarantee (_return_slot_keys): without it a stalled retry and its taker
    can both move one piece. ensure_indexes builds it fail-soft, so every
    door that reaches a return's stock write checks first and refuses when
    it is missing or cannot be read: the stock step before every claim
    (_run_stock_step), the counter press before its first write (D82), and
    the Shopify refund doors (D82(2), shopify_refund._restock_booked). An
    in-memory double (no pymongo collection) runs in one process and has no
    index to check."""
    from pymongo.collection import Collection

    try:
        # No stock repository (no database): nothing can be written, nothing
        # can double. One that cannot even be built is unknown: refused below.
        stock_repo = get_stock_repository()
        coll = getattr(stock_repo, "collection", None)
        if stock_repo is None or not isinstance(coll, Collection):
            return True
        names = coll.index_information() or {}
        ok = all(n in names for n in _RETURN_SLOT_INDEXES)
    except Exception:  # noqa: BLE001
        ok = False
    if not ok:
        logger.critical("[RETURNS] return stock write REFUSED: a unique index of %s "
                        "is missing (or unreadable) on stock_units -- rebuild it (ensure_indexes)",
                        ", ".join(_RETURN_SLOT_INDEXES))
    return ok


# --------------------------------------------------------------------------- #
# THE STOCK STEP of a return's record (D122): every state, who opens it, who
# closes it, and what finishes it when the closing write is lost or the worker
# dies. The finisher is always IMS -- a press or the hourly sweep running the
# SAME code on the SAME return slots -- never a person adding a unit.
#
# Marks on the returns record: A = restock_applied, P = stock_pending (a
# counter record's "step open" flag: its History label, button and task),
# I = restock_in_progress with restock_started_at (renewed before every unit
# write) and T = restock_claim (the holder's token), C = restock_completed_at
# (the closing stamp).
# Marks on the stock rows: every unit a return moves carries its return slot
# "<return>|back|<product>|<n>" (put back on the shelf: a flip of the bill's
# SOLD unit, or a mint) or "<return>|aside|<product>|<n>" (set aside:
# QUARANTINED) in return_slot + return_slots, unique in the database
# (uniq_stock_unit_return_slot / _slots), with returned_by_return_id (flip)
# or source_id (mint). A flip also matches only a unit still SOLD on THIS
# bill. So a write whose slot is used changes nothing -- also after the unit
# was sold again -- whoever makes it and however late (D122(2)). The slots a
# return used are read from return_slots, the history: a unit sold again and
# returned by another return keeps this return's slot used (_slots_of).
# Marks on the order line (a Shopify refund only, D129): its booking --
# returned_qty and restocked_refunds.<refund> -- under a token naming the run,
# its units, the line, the refund and the SLOT of each piece
# "<run>|<units>|<line>|<refund>|<slot>,<slot>" (shopify_refund.booking_token).
# The booking is the run's intent, written in the same write that counts it,
# and refused while any booking of the refund names one of its slots. Every
# Shopify door -- the confirm / AUTO post and its re-drive, Goods back, and
# this record's claimed step -- runs the ONE stock step
# shopify_refund.restock_refund; the run before it may have stopped between
# its booking and its unit write, and the next run TAKES OVER that booking
# (settle_bookings: its token replaced, same units, same slots) and places
# the pieces on those slots. Its door's own claim decides who runs next: the
# record's T (Update stock, the sweep), the refund's claim (the confirm's
# re-drive by its tick), the review row's Goods back mark (the next press
# after two minutes, or the hourly sweep: finish_stopped_goods_back).
# One native test per row: test_d122_stock_step_states_native,
# test_d122_return_slot_fence_native, test_d122_taken_over_step_native,
# test_d122_booked_pieces_native.
#
#  S0 nothing to place   A no  P no  I no   the record insert of a return with no stock line. The
#                                           press's own step finds nothing and stamps S4. Final
#                                           either way (no label, no button).
#  S1 open               A no  (P yes) I no opened: the record insert (the press, Needs completing,
#                                           a Shopify refund door that left its restock open); a
#                                           holder that could not place everything (its stamp
#                                           names what landed); a holder that gave the claim back;
#                                           a reopen (_reopen_by_booking).
#                                           closed: _claim_restock -> S2.
#                                           finisher, step never started (no T): the press's own
#                                           _finish_press right after its insert; 'Update stock' /
#                                           'Retry stock step'; on a COUNTER record nobody pressed
#                                           (its press died before its claim, or Needs completing
#                                           wrote it) the hourly sweep STARTS it 15 minutes after
#                                           the record (D130(1)). A Shopify-refund record's step
#                                           nobody started is never started by the sweep (D130(1):
#                                           its goods come back by post); its task names the re-run.
#                                           A confirm / AUTO post that says the goods are back
#                                           STARTED it: left open, it carries a token and its start
#                                           (shopify_refund._mark_step_started), so it is STOPPED.
#                                           finisher, step STOPPED (T, and no C since it started:
#                                           the stamp never landed and the claim was given back,
#                                           or the record was reopened): the next press, or the
#                                           hourly sweep (finish_stopped_stock_steps).
#                                           stamped 'not everything placed' (C after its start):
#                                           the person was told; it keeps ONE open blocked-restock
#                                           task (a sweep run that ends so keeps or reopens it
#                                           under a fixed id, D130(2)).
#  S2 claim held         A no  I yes T      opened: _claim_restock (one worker; token T).
#                                           closed: that worker's ONE closing stamp, matched on T
#                                           (_close_claim) -> S1 (not everything placed) or S4.
#                                           stamp landed, reply lost: sent again under T it matches
#                                           again and writes the same values -> the answer is the
#                                           stored record's (D122(4)).
#                                           stamp never landed: the claim is given back (-> S1,
#                                           stopped) or, if that fails too, ages -> S3.
#  S3 stopped part way   A no  I yes, old   the worker died, stalled, or its stamp never landed and
#                                           the claim aged (_STOCK_CLAIM_STALE_SECONDS).
#                                           finisher: IMS. The next 'Update stock' / 'Retry stock
#                                           step' press, or the hourly sweep for a record nobody
#                                           presses (a Shopify refund's too), takes the claim over
#                                           (_claim_restock, a new token) -> S2 and runs the step
#                                           again: what already moved is read from the stock rows
#                                           and credited; a piece is written only on a slot no row
#                                           holds. A Shopify refund's stopped worker may have left
#                                           a BOOKING with no unit behind it: its taker takes that
#                                           booking over and places its pieces on its slots; on a
#                                           historical order it raises the booking's stock-in task
#                                           under the booking's own fixed id (settle_bookings). The
#                                           old holder, if it wakes: it books nothing (_note_intent
#                                           misses on T), its next unit write hits a used slot or a
#                                           unit no longer SOLD on this bill (credited, nothing
#                                           changes), its stock-in task insert is refused by the
#                                           fixed id, its renew and its stamp miss on T, its
#                                           un-booking finds its token gone. No run takes back a
#                                           booking that names its slots once a unit write was
#                                           tried (nor a historical booking whose task is not
#                                           confirmed): the next run reads its slots or its task.
#                                           An 'in progress' with no T is an older version's: the
#                                           sweep leaves it; a person's press takes it over.
#  S4 done               A yes P no         'Already restocked'. Final: no claim is ever taken on
#                                           it again, so A is never written back to "no" -- except
#                                           a Shopify refund whose 'applied' rested on a booking a
#                                           stale retry then really took back (_reopen_by_booking
#                                           -> S1, stopped: the sweep finishes it).
#  blocked               S1 + its P1 task   IMS may not place the units yet (the order unreadable,
#                                           no physical shop for an online order, the slot indexes
#                                           missing: 503; on the Shopify confirm / AUTO post the
#                                           money posts and the stock waits, D130(3)). The task
#                                           names the cause and the re-run; never a hand entry.
#                                           Closing that task by hand -- Complete or Cancel -- is
#                                           refused once while the units are out (D122(5)), on a
#                                           Shopify-refund record too (D130(2)); the
#                                           refusal rewrites only an open step's task to name its
#                                           button, a standing block's keeps its own cause (D129(3)).
#  historical order      no stock rows      IMS adds none: the step books and raises ONE stock-in
#                                           task, once ever per counter return (a task under its
#                                           ref in any status is the task) and once per booking
#                                           of a Shopify refund, under the booking's fixed id
#                                           (shopify_refund.raise_stock_in_task, stock_in_task_id).
# --------------------------------------------------------------------------- #
# A claim older than this is a worker that stopped; a younger one is running
# (it renews before every unit write). The age decides only WHO CONTINUES --
# whether a write is safe is decided on the stock row (the slot).
_STOCK_CLAIM_STALE_SECONDS = 120


def _claim_restock(coll, return_id: str) -> Optional[Dict[str, Any]]:
    """THE atomic claim of a record's stock step -- the press right after its
    record has landed, 'Update stock', 'Retry stock step' and the sweep take
    the same one, so one worker at a time places its units. Taken while the
    step is open and unclaimed (S1), or TAKEN OVER from a holder that stopped
    (S3: its claim is older than _STOCK_CLAIM_STALE_SECONDS; compared in Python on
    parsed UTC, matched on the exact marks read). Each claim carries a new
    token: every later write of its holder to the record -- the renew, the
    release, the closing stamp -- lands only while the claim is still its
    own. None: the step is done, a live worker holds it, or the claim could
    not be written (nothing is placed here)."""
    take = {"$set": {"restock_in_progress": True, "restock_started_at": utc_now_iso(),
                     "restock_claim": uuid.uuid4().hex, "restock_booking_released": False}}
    open_step = {"return_id": return_id, "restock_applied": {"$ne": True}}
    try:
        claim = coll.find_one_and_update({**open_step, "restock_in_progress": {"$ne": True}}, take,
                                         return_document=ReturnDocument.AFTER)
        if claim is None:
            held = coll.find_one({**open_step, "restock_in_progress": True},
                                 {"restock_started_at": 1, "restock_claim": 1})
            if held is not None and _step_stale(held.get("restock_started_at"), _STOCK_CLAIM_STALE_SECONDS):
                claim = coll.find_one_and_update(
                    {**open_step, "restock_in_progress": True,
                     "restock_started_at": held.get("restock_started_at"),
                     "restock_claim": held.get("restock_claim")},
                    take, return_document=ReturnDocument.AFTER)
        return claim
    except Exception as exc:  # noqa: BLE001
        logger.warning("[RETURNS] restock claim of %s failed: %s", return_id, exc)
        return None


def _close_claim(coll, mine: Dict[str, Any], sets: Dict[str, Any]) -> bool:
    """THE closing stamp of a stock claim: ``sets`` plus the claim given back,
    matched on the holder's token (``mine``). True: the stamp is on the
    record. False: the claim was taken over -- nothing was written. D122(4):
    a stamp that landed with its reply lost is sent again and matches again
    (the token stays on the record, the values are the same), so it reads as
    closed, never as stopped. RAISES when neither try got an answer."""
    stamp = {"$set": {**sets, "restock_in_progress": False}}
    last: Optional[Exception] = None
    for _ in range(2):
        try:
            return bool(getattr(coll.update_one(mine, stamp), "matched_count", 1))
        except Exception as exc:  # noqa: BLE001
            last = exc
            logger.warning("[RETURNS] closing stamp of %s got no answer: %s", mine.get("return_id"), exc)
    raise last  # type: ignore[misc]


def _run_stock_step(coll, return_id: str, current_user: dict, processing_store_id: Optional[str],
                    order: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """THE stock step of a return's record, for every finisher (the state
    table above): claim it, place each unit once on its return slot
    (_retry_claimed), stamp the result. Returns the door's answer -- also
    when the step is not this caller's to run (done, or held by a live
    worker). RAISES 503 when the slot indexes are missing (nothing is
    claimed), _ClaimLost when it was taken over while it ran, and whatever
    else failed after giving the claim back (D43: a record is never left
    reading "in progress" by a worker that knows it stopped)."""
    if not _return_slot_index_ok():
        raise HTTPException(status_code=503, detail=RETURN_SLOT_INDEX_MESSAGE)
    claim = _claim_restock(coll, return_id)
    if claim is None:
        # Done, held by a live worker, or no such return. Distinguish by reading.
        try:
            doc = coll.find_one({"return_id": return_id}, {"_id": 0})
        except Exception as exc:  # noqa: BLE001
            logger.warning("[RETURNS] restock retry lookup failed: %s", exc)
            raise HTTPException(status_code=503, detail=RETURN_UNREADABLE_MESSAGE) from exc
        if not doc:
            raise HTTPException(status_code=404, detail="Return not found")
        return {
            "return_id": return_id,
            "restock_applied": bool(doc.get("restock_applied")),
            "restock_stock_ids": doc.get("restock_stock_ids", []),
            "message": "Already restocked" if doc.get("restock_applied") else "Restock in progress - retry shortly",
        }
    mine = {"return_id": return_id, "restock_claim": claim.get("restock_claim")}

    def _renew() -> None:
        # Every unit write of this worker first renews its claim, and only
        # while the claim is still its own (the token): a worker that stalled
        # past a takeover writes no further unit (_ClaimLost). This decides
        # who continues; the slot on the stock row decides what is safe.
        res = coll.update_one(mine, {"$set": {"restock_started_at": utc_now_iso()}})
        if not getattr(res, "matched_count", 1):
            raise _ClaimLost(return_id)

    fence = _RESTOCK_FENCE.set(_renew)
    try:
        return _retry_claimed(coll, mine, claim, current_user, processing_store_id, order=order)
    except _ClaimLost:
        logger.warning("[RETURNS] stock step of %s stopped: its claim was taken over", return_id)
        raise
    except Exception:
        # The claim goes back whatever failed (a line that cannot be read, an
        # unreadable stock answer): the record keeps its button.
        try:
            coll.update_one(mine, {"$set": {"restock_in_progress": False}})
        except Exception:  # noqa: BLE001
            logger.error("[RETURNS] restock claim of %s NOT released", return_id)
        raise
    finally:
        _RESTOCK_FENCE.reset(fence)


def _retry_restock(return_id: str, current_user: dict, processing_store_id: Optional[str],
                   panel: bool = False) -> Dict[str, Any]:
    """retry_restock's work, for both of its doors. `processing_store_id`: the
    physical shop an ONLINE order's units go back to when the order names none
    (_resolve_restock_store) -- the store door's own counter; never the shop
    of a head-office user who was not where the goods were handed back.

    `panel`: the Needs completing door (Accounts / Admin, decision D7). A
    record completed there is retried THERE only; the store door refuses it."""
    coll = _returns_coll()
    if coll is None:
        raise HTTPException(status_code=503, detail=RETURN_UNREADABLE_MESSAGE)
    # Another shop's return is never claimed, restocked or described: the
    # same 404 as GET /returns/{id}, before any flag or unit moves. A read
    # that failed is said (503), never "not found".
    try:
        owner = coll.find_one({"return_id": return_id},
                              {"_id": 0, "store_id": 1, "recovered": 1, "status": 1})
    except Exception as exc:  # noqa: BLE001
        logger.warning("[RETURNS] restock retry lookup failed: %s", exc)
        raise HTTPException(status_code=503, detail=RETURN_UNREADABLE_MESSAGE) from exc
    in_reach_or_404(owner, current_user, "Return not found")
    if owner.get("recovered") and not panel:
        raise HTTPException(status_code=403, detail=(
            "This return was completed in Returns > Needs completing: its Retry stock step is there, "
            "for Accounts and Admin."))
    if owner.get("status") == "NOTHING_PAID":
        raise HTTPException(status_code=409, detail=(
            "Nothing was paid on this return and its goods were never taken back: it has no stock step."))
    try:
        return _run_stock_step(coll, return_id, current_user, processing_store_id)
    except _ClaimLost:
        raise HTTPException(status_code=409, detail=(
            "Another Retry stock step took this return over while this one was waiting, so this one "
            "stopped and moved nothing more. Refresh the return to see its stock step."))


def _reopen_by_booking(coll: Any, return_id: str, write: Any) -> None:
    """A Shopify refund's retry whose units did not all land, and whose claim
    was taken over meanwhile (`write`, its own record write, matched
    nothing). Its booking may already have made the taker save 'applied' on
    it (restock_applied_by_booking: the taker found this refund's mark on
    the order and restocked less for it). The un-booked pieces are out of
    stock, so that record is reopened: the Retry stock step stays (D7), and
    the next retry books them again. A taker still running keeps its claim
    -- its own landed pieces still reach the record -- and is told instead
    (restock_booking_released): it reopens what it saves on a booking
    (_reopen_if_released). Called only for a retry that really took a
    booking back (`unbooked`, shopify_refund._release_unlanded): one whose
    booking its taker had already settled (shopify_refund.settle_bookings) changed
    nothing the taker could have rested on. Never a unit moved here: the bookings keep every
    door from putting a piece back twice. The reopen is stamped as a start
    with no closing stamp after it, so the record reads as a step that
    stopped part way and the hourly sweep runs it again
    (finish_stopped_stock_steps) -- its task was closed by the 'applied' it
    no longer has, and a Shopify refund's record has no label in History.

    ORDER MATTERS: the flag first, then the reopen. The taker's save and its
    _reopen_if_released can land between the two writes; flag-first, every
    interleaving ends reopened (a save before the flag is caught by the
    reopen, a save after it by the taker's own check). Reopen-first, a save
    between them matched neither and the record stayed 'applied' with the
    piece SOLD (#1413 round 9 review)."""
    if getattr(write, "matched_count", 1):
        return
    coll.update_one(
        {"return_id": return_id, "restock_in_progress": True},
        {"$set": {"restock_booking_released": True}})
    coll.update_one(
        {"return_id": return_id, "restock_applied_by_booking": True},
        {"$set": {"restock_applied": False, "restock_applied_by_booking": False,
                  "restock_started_at": utc_now_iso()}})


def _reopen_if_released(coll: Any, return_id: str) -> None:
    """A taker that saved 'applied' on a booking a stale retry released while
    it ran (_reopen_by_booking's flag): reopened, as that retry would have."""
    coll.update_one(
        {"return_id": return_id, "restock_booking_released": True,
         "restock_applied_by_booking": True, "restock_in_progress": False},
        {"$set": {"restock_applied": False, "restock_applied_by_booking": False,
                  "restock_booking_released": False, "restock_started_at": utc_now_iso()}})


def _note_intent(coll: Any, mine: Dict[str, Any]) -> None:
    """A Shopify refund's claimed stock step, right BEFORE it books its
    pieces on their order lines (shopify_refund.restock_refund): its claim
    is renewed, matched on its token. So a worker that was taken over books
    nothing (_ClaimLost). What it books names its run and its slots on the
    order line itself (shopify_refund.booking_token), for whoever runs next
    (shopify_refund.settle_bookings)."""
    res = coll.update_one(mine, {"$set": {"restock_started_at": utc_now_iso()}})
    if not getattr(res, "matched_count", 1):
        raise _ClaimLost(mine["return_id"])


def _retry_lines(doc: Dict[str, Any], order: Optional[Dict[str, Any]]) -> List[ReturnLine]:
    """A return's lines for its stock step. No money moves here, so a line
    with no price reads Rs 0. A record Needs completing REBUILT (_rebuilt)
    keeps only the bill line, product and quantity (complete_return_record):
    its piece is its bill line's (line_stock_product_id, the press's rule;
    a removed line's too, _with_removed_lines), and a piece whose condition
    was not kept is SET ASIDE for the manager to check, never put on sale
    blind (decision, the D6 rule for a piece nobody has looked at)."""
    rebuilt = _rebuilt(doc)
    by_item = _order_line_index(order)["by_item"]
    out: List[ReturnLine] = []
    for it in doc.get("items") or []:
        if not isinstance(it, dict):
            continue
        fields = set(ReturnLine.model_fields)
        data = {k: v for k, v in it.items() if k in fields and v is not None}
        data.setdefault("unit_price", 0.0)
        orig = by_item.get(str(it.get("order_item_id") or it.get("item_id") or ""))
        data["product_id"] = _piece_product(it, orig, rebuilt, order)
        if rebuilt:
            data["sku"] = data.get("sku") or str((orig or {}).get("sku") or "")
            data["product_name"] = data.get("product_name") or str((orig or {}).get("product_name") or "")
            data["condition"] = it.get("condition") or "OPENED"
        out.append(ReturnLine(**data))
    return out


def _retry_claimed(coll: Any, mine: Dict[str, Any], claim: Dict[str, Any], current_user: dict,
                   processing_store_id: Optional[str], order: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The stock step once its claim is held (_run_stock_step). `mine`: the
    record while the claim is still this worker's -- the filter of every
    write to it. `order`: the bill, when the caller (the press) already read
    it. An online order's units go back to the counter the goods were handed
    in at when the record kept it (the press's), else `processing_store_id`."""
    return_id = mine["return_id"]
    processing_store_id = claim.get("processing_store_id") or processing_store_id
    # We hold the claim. Already-restocked units are tracked in restock_stock_ids
    # on the doc; we re-run plan_restock fresh, then mark sold+commit.
    existing_ids = list(claim.get("restock_stock_ids") or [])

    # F9: the order is the ONLY record of which physical shop shipped each unit.
    # Load it ONCE here and hand it to the router, so this door runs on VERIFIED
    # routing evidence exactly like the Shopify confirm door does. With its
    # removed lines: a removed line's own unit comes first too (D43).
    claim_store = claim.get("store_id")
    claim_order_id = claim.get("order_id")
    retry_order = _with_removed_lines(order if order is not None else _load_order_for_restock(claim_order_id))
    lines = _retry_lines(claim, retry_order)

    # THIS DOOR IS THE RECOVERY PATH. _raise_restock_blocked_task and the refund
    # -review banner both send the operator here, so it must hold the SAME rule
    # as the confirm door: without the order we cannot verify its historical
    # flag, claimed units, or shipping shops. Even a physical billing shop is
    # not evidence that IMS ever held stock for this sale. Refuse rather than
    # minting an imported order's frame, and keep the return retryable.
    if retry_order is None:
        logger.error(
            "[RETURNS] restock retry BLOCKED for %s: order %s could not be read "
            "at store %s. Its stock history and unit claims cannot be verified. "
            "Nothing restocked; the return stays retryable.",
            return_id,
            claim_order_id,
            claim_store,
        )
        blocked_units = [
            {
                "product_id": ln.product_id,
                "sku": getattr(ln, "sku", "") or "",
                "product_name": getattr(ln, "product_name", "") or "",
            }
            for ln in lines
        ]
        _raise_restock_blocked_task(
            return_id,
            claim_order_id,
            claim_store,
            blocked_units,
            processing_store_id,
            unread="the order",
            historical=claim.get("historical") if isinstance(claim.get("historical"), bool) else None,
            order_number=claim.get("order_number"),
            refund_id=claim.get("shopify_refund_id"),
        )
        blocked_update = {
            "restocked": _merge_restocked(claim.get("restocked"),
                                          _restock_intent_rows(blocked_units)),
            "restock_applied": False,
            "restock_stock_ids": existing_ids,
            "restock_in_progress": False,
            "restock_store_id": None,
            "restock_store_ids": [],
            "restock_store_redirected_from": claim_store,
            "restock_store_reason": _RESTOCK_ROUTE_UNRESOLVED,
        }
        try:
            coll.update_one(mine, {"$set": blocked_update})
        except Exception as exc:  # noqa: BLE001
            logger.warning("[RETURNS] blocked-retry persist failed: %s", exc)
        return {
            "return_id": return_id,
            "restock_applied": False,
            "restock_stock_ids": existing_ids,
            "restock_store_id": None,
            "restock_store_ids": [],
            "message": (
                "Could not restock: the original order could not be read, so "
                "its stock history could not be verified. Nothing was added "
                "to any shop's stock. Restock stays pending -- retry once the "
                "order loads. Add nothing by hand before that retry."
            ),
        }

    # A Shopify refund's restock is the one stock step every door of it runs
    # (shopify_refund.restock_refund): the bookings another run left with no
    # unit behind them settled, the SAME cap, each piece on its return slot.
    refund_id = claim.get("shopify_refund_id")

    def _restock(retry_lines, already_back=None, moved_ids=None, slot_keys=None):
        return _restock_good_items(
            retry_lines,
            claim_store,
            return_id,
            order_id=claim_order_id,
            already_applied=False,
            user_id=current_user.get("user_id"),
            # F9: same online-store redirect as the create path -- a retry must
            # never be the door that mints a phantom unit on BV/WO-ONLINE-01.
            processing_store_id=processing_store_id,
            # VERIFIED evidence (non-None was checked above).
            order=retry_order,
            already_back=already_back,
            moved_ids=moved_ids,
            slot_keys=slot_keys,
        )

    set_aside: List[Dict[str, Any]] = []
    aside_ok = True
    by_booking = False
    # Did this run take a booking of its own back off an order line? Unknown
    # (a booked restock that raised) reads as yes: a reopen is the safe side.
    unbooked = False
    # What the STOCK says this return already moved (a worker that died
    # before its stamp left it on the rows only): kept on the record too.
    back_ids: set = set()
    aside_ids: set = set()
    try:
        if refund_id and retry_order is not None:
            # None: another door just put the units back -- nothing left to do.
            # A mark of this refund already on the order (read before this
            # retry booked anything) made the cap restock less for it. Either
            # way the record's 'applied' rests on a booking this retry did not
            # land: if it was a stale retry of this record whose writes then
            # failed, that retry reopens the record (_reopen_by_booking).
            from ..services.shopify_refund import StockUnreadable, restock_refund

            unbooked = True
            try:
                restock_result = restock_refund(
                    retry_order, lines, str(refund_id), return_id,
                    lambda ls, keys: _restock(ls, slot_keys=keys),
                    processing_store_id=processing_store_id, owner=mine.get("restock_claim"),
                    # Before it books a line: its claim renewed (_ClaimLost
                    # when it was taken over: it books nothing).
                    before_booking=lambda _keys: _note_intent(coll, mine))
            except StockUnreadable:
                coll.update_one(mine, {"$set": {"restock_in_progress": False}})
                return {
                    "return_id": return_id,
                    "restock_applied": False,
                    "restock_stock_ids": existing_ids,
                    "message": "Could not read the stock just now - nothing was restocked. Retry shortly.",
                }
            by_booking = restock_result is None or bool(restock_result.get("booked_before"))
            restock_result = restock_result or {"applied": True}
            unbooked = bool(restock_result.get("unbooked"))
            try:
                # The record names every unit the stock says this return put
                # back -- a worker that died before its stamp left them on
                # the rows only. Fail-soft: the stock rows are the truth.
                repo = get_stock_repository()
                back_ids = {str(u.get("stock_id") or u.get("_id")) for u in (
                    _own_moved_units(repo, return_id) if repo is not None else [])
                    if _slots_of(u, return_id, "back")}
            except Exception as exc:  # noqa: BLE001
                logger.warning("[RETURNS] units of %s not read back for its record: %s", return_id, exc)
        else:
            # Only the units still out: re-run, the units an earlier attempt
            # put back went again -- no SOLD unit of the bill was left for
            # them, so each was minted a second time. "Earlier" is read from
            # the stock as well as the doc (D43): a press that died before
            # its doc was saved, or a rebuilt record, keeps no restocked rows.
            moved_back, moved_aside, back_ids, aside_ids = _units_moved_by_return(return_id)
            back_ids, aside_ids = _with_recorded_ids(claim, back_ids, aside_ids)
            if not (retry_order or {}).get("historical"):
                # A piece to set aside (damaged, opened, or -- on a rebuilt
                # record -- its condition not kept) still reading SOLD. A
                # blind rebuilt record's pieces include the ones its press
                # already put back (_condition_not_kept): never a second unit.
                blind = _condition_not_kept(claim)
                set_aside, aside_ok = _quarantine_damaged_units(
                    lines, claim_order_id, retry_order, return_id, current_user.get("user_id"),
                    already_aside=_plus(moved_aside, moved_back) if blind else moved_aside,
                    moved_ids=aside_ids | back_ids if blind else aside_ids)
            restock_result = _restock(lines, _back_since_record(
                return_id, claim, _landed_units(claim.get("restocked")), moved_back, back_ids), back_ids)
        if restock_result.get("claim_lost"):
            # Taken over mid-loop (D79): the pieces it landed stayed booked
            # (_restock_booked read them); it stops here with 409.
            raise _ClaimLost(return_id)
    except Exception as exc:  # noqa: BLE001
        # Even on failure we MUST release the in-progress flag so a future
        # retry isn't deadlocked.
        logger.warning("[RETURNS] restock retry stock writes failed: %s", exc)
        try:
            released = coll.update_one(mine, {"$set": {"restock_in_progress": False}})
            if refund_id and unbooked:
                _reopen_by_booking(coll, return_id, released)
        except Exception:  # noqa: BLE001
            pass
        if isinstance(exc, _ClaimLost):
            # Taken over (D79): its release missed on the token (the taker's
            # claim stands) and a booking it un-did reopened the taker's
            # record (_reopen_by_booking) -- the caller answers 409.
            raise
        raise HTTPException(status_code=500, detail="Restock retry failed")

    # Merge stock_ids: any units we already had (from a partial earlier run)
    # plus what we just produced, deduped while preserving order.
    new_ids = list(restock_result.get("restock_stock_ids", []))
    merged_ids: List[str] = []
    seen: set = set()
    for sid in existing_ids + sorted(back_ids) + new_ids:
        if sid and sid not in seen:
            seen.add(sid)
            merged_ids.append(sid)

    update = {
        # MERGED: the units an earlier attempt put back stay on the doc.
        "restocked": _merge_restocked(claim.get("restocked"),
                                      restock_result.get("restocked", [])),
        # A piece whose set-aside failed keeps the step open (D7).
        "restock_applied": bool(restock_result.get("applied")) and aside_ok,
        "restock_stock_ids": merged_ids,
        "restock_in_progress": False,
        "restock_completed_at": utc_now_iso(),
        # F9 audit stamp (mirrors the create path).
        "restock_store_id": restock_result.get("restock_store_id"),
        "restock_store_ids": restock_result.get("restock_store_ids", []),
        "restock_store_redirected_from": restock_result.get(
            "restock_store_redirected_from"
        ),
        "restock_store_reason": restock_result.get("restock_store_reason"),
    }
    aside_all = list(dict.fromkeys([*(claim.get("quarantined_stock_ids") or []), *sorted(aside_ids),
                                    *(row["stock_id"] for row in set_aside)]))
    if aside_all:
        update["quarantined_stock_ids"] = aside_all
    if refund_id:
        update["restock_applied_by_booking"] = by_booking
    if "stock_pending" in claim:
        # A counter return's record says whether its stock step is still open
        # (its History label, its button and its task follow this flag).
        update["stock_pending"] = not update["restock_applied"]
    try:
        closed = _close_claim(coll, mine, update)
    except Exception as exc:  # noqa: BLE001
        # Neither try got an answer. The stock rows are the truth
        # (_units_moved_by_return): the next run credits what moved and moves
        # nothing twice. The claim is given back if it can be; if not, it ages
        # and the next press or the sweep takes it over (S3).
        logger.warning("[RETURNS] restock retry persist failed: %s", exc)
        try:
            coll.update_one(mine, {"$set": {"restock_in_progress": False}})
        except Exception:  # noqa: BLE001
            logger.error("[RETURNS] restock claim of %s NOT released", return_id)
        raise HTTPException(status_code=503, detail=(
            "IMS could not save the result of this stock step. Press Update stock again in a few "
            "minutes: a unit already placed is never placed twice. Do not add units by hand.")) from exc
    try:
        if refund_id and not update["restock_applied"] and not closed and unbooked:
            from types import SimpleNamespace

            _reopen_by_booking(coll, return_id, SimpleNamespace(matched_count=0))
        if by_booking and update["restock_applied"]:
            _reopen_if_released(coll, return_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[RETURNS] booking reopen of %s failed: %s", return_id, exc)
    if not closed:
        # Its stamp missed on the token -- another finisher took the return
        # over while this one ran. Never "Restock applied" for a stamp that
        # did not land (nor a Shopify write-back of it): its taker answers.
        raise _ClaimLost(return_id)

    # A successful retry raised the shelf count exactly like the create path
    # did, so Shopify has to hear about it too. Without this the online path --
    # which now routinely DEFERS recovery to this endpoint -- leaves the
    # recovered frame sellable in-shop but invisible online. Fail-soft.
    restocked_rows = restock_result.get("restocked") or []
    if restock_result.get("applied") and restocked_rows:
        try:
            from ..services.online_stock_writeback import writeback_after_restock

            retry_skus = [
                r.get("sku")
                for r in restocked_rows
                if isinstance(r, dict) and r.get("sku")
            ]
            writeback_after_restock(None, retry_skus, update["restock_store_id"])
        except Exception as exc:  # noqa: BLE001
            logger.debug("[RETURNS] retry write-back skipped: %s", exc)

    if update["restock_applied"]:
        # The step the blocked-restock task asked for is done.
        _close_task(f"return_restock_blocked:{return_id}", current_user, "Restocked: the units are back in stock.")
    booked_earlier = False
    if refund_id and retry_order is not None and retry_order.get("historical"):
        from ..services.shopify_refund import _booked_for

        booked_earlier = _booked_for(retry_order, str(refund_id))
    return {
        "return_id": return_id,
        "restock_applied": update["restock_applied"],
        "restock_stock_ids": update["restock_stock_ids"],
        "restock_store_id": update["restock_store_id"],
        "restock_store_ids": update["restock_store_ids"],
        "stock_in_task": restock_result.get("stock_in_task"),
        # What happened: a historical order's frame is booked, never put back
        # in stock -- by this retry (its task) or by the Shopify door that
        # booked it first (its task, its booking on the line).
        "message": (
            "Booked. This order predates IMS stock: its stock-in task was raised earlier and is "
            "already closed - add nothing more"
            if restock_result.get("stock_in_task_closed")
            else "Booked. This order predates IMS stock: a task asks the shop's store "
            "manager to add the frame(s) through stock-in"
            if restock_result.get("stock_in_task") or (update["restock_applied"] and booked_earlier)
            else "Restock applied"
            if update["restock_applied"]
            else "Nothing booked: the stock-in task could not be saved - retry shortly"
            if restock_result.get("reason") == "stock_in_task_not_saved"
            else "Restock partial - retry again"
        ),
        # What the record now says of the step (the press's answer reads it).
        "restocked": update["restocked"],
        "restock_store_redirected_from": update["restock_store_redirected_from"],
        "restock_store_reason": update["restock_store_reason"],
        "stock_pending": not update["restock_applied"],
        "quarantined_stock_ids": [row["stock_id"] for row in set_aside],
        # For the caller's task-agent follow-up (_announce_set_aside); popped
        # before the answer is sent.
        "set_aside_units": set_aside,
        "stock_note": " ".join(part for part in (
            _new_label_note(restocked_rows),
            f"{len(set_aside)} piece(s) set aside in Quarantine for the store manager to check "
            "(damaged, opened, or its condition was not kept): not on sale until the manager decides."
            if set_aside else "") if part),
    }


@router.post("/{return_id}/complete-record/restock")
async def retry_completed_record_restock(
    return_id: str = Path(..., description="Return ID"),
    current_user: dict = Depends(require_roles(*_COMPLETE_RECORD_ROLES)),
):
    """Returns > Needs completing > Retry stock step (decision D7, 2026-11-11):
    Accounts / Admin re-run the restock of a record they completed there --
    the ONE action for its pieces still out of stock, never a hand entry. It
    is the store's retry (_retry_restock: its claim, its units-still-out rule,
    its store scope), for a completed record only: an ordinary return is not
    theirs, and the store door refuses a completed one. A REBUILT record is
    retried too (decision D43): each line's own unit first (a removed line's
    included), never another SOLD unit of the product, never a mint for a
    unit already back, the claim given back on any failure. An online order's units go back to the shop the press itself
    resolved (kept on the record), never to the presser's own shop."""
    coll = _returns_coll()
    try:
        doc = (coll.find_one({"return_id": return_id}, {"_id": 0, "recovered": 1, "restock_store_id": 1})
               if coll is not None else None)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="Could not read the returns - try again.") from exc
    if not (doc or {}).get("recovered"):
        raise HTTPException(status_code=404, detail="Return not found")
    answer = _retry_restock(return_id, current_user, doc.get("restock_store_id"), panel=True)
    await _announce_set_aside(answer.pop("set_aside_units", None), None, current_user)
    return answer


# ============================================================================
# REFUND AN ADVANCE + CANCEL (owner 2026-10-23)
# ============================================================================
# A not-yet-delivered order that took an advance could only be plain-cancelled
# (the advance kept, no refund) -- and create_return cannot refund it: a return
# refunds the LINES' value, capped at what was paid, so a Rs 1,000 advance on a
# Rs 5,000 order is refused. This door refunds exactly the money taken, then
# cancels the order through the ONE cancel door (stock back on the shelf,
# loyalty earn clawed back, redeemed points restored).
#
# Owner rulings 2026-10-23:
#   * ACCOUNTANT / ADMIN / SUPERADMIN only (not store managers): that IS the
#     approval the refund rule demands.
#   * Cash / UPI / card / bank go back the way they came; loyalty points come
#     back through the cancel; an advance paid by store credit, gift voucher
#     or EMI goes back ALWAYS AS STORE CREDIT to the bill's own customer.
#   * An INVOICED order gets a credit note for the WHOLE invoice (GST fully
#     reversed, the shop's normal credit-note series) while only the advance
#     actually paid is refunded.
_ADVANCE_REFUND_ROLES = ("ACCOUNTANT", "ADMIN")  # SUPERADMIN auto-passes
_ADVANCE_BACK_SAME_WAY = _REFUND_CASH_IN + ("LOYALTY",)
_ADVANCE_BACK_AS_CREDIT = ("STORE_CREDIT", "GIFT_VOUCHER", "EMI")


class AdvanceRefundRequest(BaseModel):
    order_id: str
    reason: str = Field(..., min_length=10, max_length=500)
    # Where a CASH part is handed back from (required when there is one): the
    # shop's own drawer (Day-End nets it off that drawer, with a cash_count
    # block) or HQ (recorded beside the refund, never netted off a drawer).
    cash_paid_from: Optional[Literal["STORE_DRAWER", "HQ"]] = None


# A claim older than this with no refund record behind it is a press that
# crashed mid-way; a younger one is a press still running.
# ponytail: a fixed window; a press never takes this long -- make it a policy
# key if one ever does.
_STALE_CLAIM_SECONDS = 120


def _advance_legs(order: Dict[str, Any]) -> Dict[str, float]:
    """The money taken on an order, per tender. A CREDIT leg is a pay-later
    promise, not money, so it is never refunded."""
    legs: Dict[str, float] = {}
    for p in order.get("payments") or []:
        method = canonicalize_tender(p.get("method"))
        if method == "CREDIT":
            continue
        legs[method] = round(legs.get(method, 0.0) + float(p.get("amount") or 0), 2)
    return {m: a for m, a in legs.items() if a > 0}


_HANDED_OVER = "Goods already handed over - use a normal return."


def _goods_handed_over(order: Dict[str, Any]) -> bool:
    """True when any of the order's goods already left the shop: a workshop
    job DELIVERED (a job going out through the pickup scan never moves the
    order, which stays READY), or a line marked delivered. An advance refund
    would pay the money back for goods the customer has. FAILS CLOSED: an
    unreadable jobs collection raises 503."""
    for it in order.get("items") or []:
        if isinstance(it, dict) and (
            str(it.get("status") or "").upper() == "DELIVERED" or it.get("delivered_at")
        ):
            return True
    from ..dependencies import get_workshop_repository
    from .shipping import _live_shipment_for_order

    try:
        # A live courier booking is a handover too (shipping never moves a
        # counter order's status): THE shipping rule, read strictly.
        if _live_shipment_for_order(order.get("order_id"), strict=True) is not None:
            return True
    except Exception as exc:  # noqa: BLE001
        logger.error("[RETURNS] shipments unreadable for %s: %s", order.get("order_id"), exc)
        raise HTTPException(status_code=503, detail="Could not check whether the goods were handed over - try again.")
    jobs = getattr(get_workshop_repository(), "collection", None)
    if jobs is None:
        return False  # no workshop store at all (DB-less mode): no job can exist
    try:
        return jobs.find_one({"order_id": order.get("order_id"), "status": "DELIVERED"}) is not None
    except Exception as exc:  # noqa: BLE001
        logger.error("[RETURNS] workshop jobs unreadable for %s: %s", order.get("order_id"), exc)
        raise HTTPException(status_code=503, detail="Could not check whether the goods were handed over - try again.")


def _order_has_other_credit_note(order: Dict[str, Any]) -> bool:
    """True when a credit note with no returns doc behind it (a superadmin
    post-invoice correction, admin_edit CREDIT_NOTE mode) already reverses part
    of this order: refunding the whole advance on top paid the customer twice
    and reversed that tax twice. Fails CLOSED (503).

    The superadmin door's claim marker counts while its press may still be
    posting; a marker older than any press can run with no note row behind it
    (the press died) is cleared here -- the lock heals itself."""
    from .customers import PENDING, PENDING_TIMEOUT_SECONDS

    ledger = _ledger_coll()
    if ledger is None:
        return bool(order.get("post_invoice_credit_note_at"))
    try:
        has_row = ledger.find_one({"order_id": order.get("order_id"),
                                   "type": {"$in": [scl.CREDIT_NOTE_TYPE, PENDING]}}) is not None
    except Exception as exc:  # noqa: BLE001
        logger.error("[RETURNS] credit notes unreadable for %s: %s", order.get("order_id"), exc)
        raise HTTPException(status_code=503, detail="Could not check the order's credit notes - try again.")
    marker = order.get("post_invoice_credit_note_at")
    if has_row or not marker:
        return has_row
    from api.utils.event_time import parse_event_utc_naive

    at = parse_event_utc_naive(marker)
    age = (datetime.now(timezone.utc).replace(tzinfo=None) - at).total_seconds() if at else None
    if age is not None and age > PENDING_TIMEOUT_SECONDS:
        repo = get_order_repository()
        if repo is not None and repo.update_if(order.get("order_id"), {"post_invoice_credit_note_at": marker},
                                               {"post_invoice_credit_note_at": None}):
            logger.warning("[RETURNS] stale superadmin credit-note marker cleared on %s", order.get("order_id"))
            return False
    return True


def release_stale_advance_claim(order: Dict[str, Any]) -> Dict[str, Any]:
    """THE stale-claim free: a refund-door claim whose press died before it
    wrote its record (no record stamped, no returns doc, older than a press can
    run) is released by one compare-and-set, so it never locks the order's
    handover or a superadmin credit note forever. Returns the order as it now
    stands (unchanged when the claim is live)."""
    rid = (order or {}).get("advance_refund_id")
    if not rid or order.get("advance_refund_record") or not _advance_claim_is_stale(order):
        return order
    coll = _returns_coll()
    repo = get_order_repository()
    if coll is None or repo is None or coll.find_one({"return_id": rid}) is not None:
        return order
    order_id = order.get("order_id")
    if repo.update_if(order_id, {"advance_refund_id": rid, "advance_refund_record": None},
                      {"advance_refund_id": None, "advance_refund_at": None}):
        logger.warning("[RETURNS] stale refund claim %s released on %s", rid, order_id)
        return repo.find_by_id(order_id) or order
    return order


def _bill_month_locked(order: Dict[str, Any]) -> Optional[Tuple[int, str]]:
    """The bill's month in the books: a cancel takes its revenue out of that
    month, so a closed (locked) month is never rewritten from the advance door.
    (status, reason) when locked -- or when the lock cannot be read (fails
    CLOSED, 503) -- else None."""
    from ..utils.ist import ist_date_str_from_stored

    db = _get_db()
    day = ist_date_str_from_stored(order.get("created_at")) if order.get("created_at") else ""
    if db is None or len(day or "") < 10:
        return None
    try:
        y, m = int(day[:4]), int(day[5:7])
        locked = db.get_collection("period_locks").find_one({"month": m, "year": y}) is not None
    except Exception as exc:  # noqa: BLE001
        logger.error("[RETURNS] period lock unreadable for %s: %s", order.get("order_id"), exc)
        return 503, "Could not check whether the bill's month is closed - try again."
    if locked:
        return 423, (f"Accounting period {m:02d}/{y} is locked and this bill belongs to it, so its "
                     "advance cannot be refunded from here. Unlock the period in Finance first, or "
                     "ask an admin.")
    return None


S34_UNREADABLE = "This invoice's date cannot be read, so its credit-note deadline (section 34) cannot be checked. Ask an admin."


def _credit_note_window_closed(order: Dict[str, Any]) -> Optional[str]:
    """Section 34 CGST, THE rule for every door that issues a credit note on
    an invoice (a counter return, the advance refund, a superadmin credit
    note): it must be issued by 30 November after the end of the invoice's
    financial year. The reason when that day has passed -- or when the
    invoice's date cannot be read (fails CLOSED) -- else None."""
    from datetime import date as _date

    from ..utils.ist import ist_date_str_from_stored, ist_today

    values = [v for v in (order.get("invoice_date"), order.get("created_at")) if v]
    if not values:
        return None  # no date on the order at all (never a stored IMS order): nothing to check
    for value in values:
        day = ist_date_str_from_stored(value)
        try:
            y, m = int(day[:4]), int(day[5:7])
            _date(y, m, 1)
            break
        except (TypeError, ValueError):
            continue
    else:
        return S34_UNREADABLE
    fy_end_year = y + 1 if m >= 4 else y
    if ist_today() > _date(fy_end_year, 11, 30):
        return (f"The credit-note window for this invoice closed on 30 Nov {fy_end_year} "
                "(section 34). Ask an admin and the CA how to settle it.")
    return None


def _advance_refund_plan(order: Dict[str, Any]) -> Dict[str, Any]:
    """What the door would do for this order, or why it cannot: the ONE
    reading the Orders screen's button shows and the POST enforces."""
    from .orders.release import CANCELLABLE_STATUSES

    status = order.get("status")
    if status not in CANCELLABLE_STATUSES:
        return {"ok": False, "reason": (
            f"This order is {status}. Only an order not yet delivered can have its "
            "advance refunded; use a normal return for a delivered order.")}
    if _goods_handed_over(order):
        return {"ok": False, "reason": _HANDED_OVER, "status_code": 409}
    if str(order.get("channel") or "").strip().upper() == "ONLINE" or order.get("shopify_order_id"):
        return {"ok": False, "reason": (
            "This is an online order: Shopify took the money, so it is refunded "
            "on Shopify (Online Store > Refund reviews).")}
    if _order_has_other_credit_note(order):
        return {"ok": False, "reason": (
            "This order already has a credit note against it (a correction after "
            "the invoice). Ask an admin to settle it.")}
    locked = _bill_month_locked(order)
    if locked:
        return {"ok": False, "status_code": locked[0], "reason": locked[1]}
    if order.get("invoice_number"):
        closed = _credit_note_window_closed(order)
        if closed:
            return {"ok": False, "reason": closed}
        if order.get("irn") or order.get("einvoice_irn"):
            return {"ok": False, "reason": (
                "This invoice was reported to the e-invoice portal (IRN), so its "
                "credit note must be reported there too, which this button cannot "
                "do yet. Ask an admin.")}
    legs = _advance_legs(order)
    other = sorted(m for m in legs if m not in _ADVANCE_BACK_SAME_WAY + _ADVANCE_BACK_AS_CREDIT)
    if other:
        return {"ok": False, "reason": (
            f"This advance was paid partly by {', '.join(other)}, which cannot be "
            "given back here. Nothing was recorded.")}
    total = round(sum(legs.values()), 2)
    if total <= 0.01:
        return {"ok": False, "reason": "No money was taken on this order - cancel it normally."}
    if abs(total - float(order.get("amount_paid") or 0)) > 0.01:
        return {"ok": False, "reason": (
            "The payments on this order do not add up to its amount paid, so "
            "nothing was recorded. Ask an admin to check the order.")}
    credit = round(sum(a for m, a in legs.items() if m in _ADVANCE_BACK_AS_CREDIT), 2)
    customer_id = str(order.get("customer_id") or "")
    if credit > 0 and (not customer_id or customer_id.startswith("walkin-")):
        return {"ok": False, "reason": (
            "Part of this advance must go back as store credit, but the bill has "
            "no customer account to hold it.")}
    tenders = [{"method": m, "amount": a} for m, a in legs.items() if m in _ADVANCE_BACK_SAME_WAY]
    if credit > 0:
        tenders.append({"method": "STORE_CREDIT", "amount": credit})
    return {"ok": True, "total": total, "credit": credit, "refund_tenders": tenders,
            "invoice_number": order.get("invoice_number") or None}


def _credit_back_advance(order: Dict[str, Any], amount: float, return_id: str,
                         current_user: dict) -> Optional[Dict[str, Any]]:
    """Give the store-credit / voucher / EMI part of an advance back as store
    credit to the bill's own customer. ADJUSTED, not ISSUED: the GST returns
    read every ISSUED row as a credit note, and this is money going back, not
    a second tax reversal (an invoiced order's one credit note is the return
    doc).

    Posted through THE posting door (customers.post_ledger_credit) under the
    fixed id '<refund id>:credit', so the next press resumes whatever a crash
    left and the balance moves exactly once (its guard). None when it could
    not be posted -- the caller answers 'press again'."""
    from .customers import _current_credit_balance as _authoritative_balance

    entry_id = f"{return_id}:credit"
    coll = _ledger_coll()
    repo = get_customer_repository()
    customers = getattr(repo, "collection", None)
    if coll is None or customers is None:
        return None
    customer_id = str(order.get("customer_id") or "")

    def _row():
        row = coll.find_one({"_id": entry_id})
        if row:
            row = dict(row)
            row.pop("_id", None)
        return row

    def _claim_holds() -> bool:
        """Only the press that holds the order's claim may credit: a press
        whose claim was freed (it stalled past the 2-minute free) must not."""
        orders = get_order_repository()
        held = (orders.find_by_id(order.get("order_id")) or {}).get("advance_refund_id") if orders else None
        return held == return_id

    entry = _row()
    if entry is not None and entry.get("applied"):
        return entry
    if not _claim_holds():
        return None
    if entry is None:
        try:
            doc = repo.find_by_id(customer_id)
            entry = scl.make_entry(
                customer_id=customer_id,
                entry_type=scl.ADJUSTED,
                amount=amount,
                # balance_after is the audit trail's reading; the balance
                # itself moves by the guarded $inc (post_ledger_credit).
                current_balance=_authoritative_balance(customer_id, doc),
                reason=f"Advance on order {order.get('order_number') or order.get('order_id')} refunded as store credit",
                ref=return_id,
                store_id=order.get("store_id"),
                user_id=current_user.get("user_id"),
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("[RETURNS] advance store credit not built for %s: %s", return_id, exc)
            return None
        entry.update({"entry_id": entry_id, "order_id": order.get("order_id"), "source": "ADVANCE_REFUND"})
    from .customers import POSTED, post_ledger_credit

    if post_ledger_credit(repo, entry, ledger=coll) != POSTED:
        return None
    return _row() or {**entry, "type": scl.ADJUSTED, "applied": True}


def _advance_claim_is_stale(order: Dict[str, Any]) -> bool:
    """True when the order's advance-refund claim is older than a press can
    run (or carries no time at all)."""
    from api.utils.event_time import parse_event_utc_naive

    at = parse_event_utc_naive(order.get("advance_refund_at"))
    if at is None:
        return True
    age = (datetime.now(timezone.utc).replace(tzinfo=None) - at).total_seconds()
    return age > _STALE_CLAIM_SECONDS


def _record_unused_credit_note(number: str, order: Dict[str, Any], return_id: str,
                               current_user: dict, why: str) -> bool:
    """A credit-note serial taken but never issued: write it off in the audit
    trail so the C series has no silent gap (Rule 53 -- every serial accounted
    for, as admin_edit does for an unused invoice). True only when the
    write-off row was recorded (the give-back steps stamp it done then)."""
    logger.error("[RETURNS] credit note %s UNUSED (refund %s)", number, return_id)
    try:
        from ..dependencies import get_audit_repository

        audit = get_audit_repository()
        if audit is not None:
            return audit.create({
                "action": "CREDIT_NOTE_NUMBER_UNUSED",
                "entity_type": "order",
                "entity_id": order.get("order_id"),
                "store_id": order.get("store_id"),
                "user_id": current_user.get("user_id"),
                "details": {"unused_credit_note_number": number, "refund_id": return_id, "reason": why},
                "created_at": utc_now_iso(),
            }) is not None
    except Exception as exc:  # noqa: BLE001
        logger.error("[RETURNS] unused credit note %s not audited: %s", number, exc)
    return False


def _whole_invoice_credit_note(order: Dict[str, Any], order_id: str):
    """(priced_lines, gst_view, gross) for a credit note over the WHOLE
    invoice -- every line at its full quantity, priced by THE return pricing
    so the note reverses exactly the tax the invoice charged. Lines carry
    restock=False: the cancel puts the stock back, not this note."""
    lines = []
    for it in order.get("items") or []:
        if not isinstance(it, dict):
            continue
        lines.append(ReturnLine(
            order_item_id=str(it.get("item_id") or it.get("id") or "") or None,
            product_id=it.get("product_id"),
            product_name=str(it.get("product_name") or ""),
            sku=str(it.get("sku") or ""),
            return_qty=_line_purchased_qty(it),
            unit_price=float(it.get("unit_price") or 0),
            gst_rate=it.get("gst_rate"),
            restock=False,
        ))
    priced_lines, gross, _round_off = _price_return(lines, order, order_id)
    view = engine.gst_breakup_lines(priced_lines)
    items = [it for it in order.get("items") or [] if isinstance(it, dict)]
    try:
        if items and all(it.get("taxable_value") is not None and it.get("tax_amount") is not None
                         for it in items):
            # The invoice's OWN tax, line by line: backing it out of a rebuilt
            # per-unit price drifted by a paisa or two from what was filed.
            by_rate: Dict[str, Dict[str, float]] = {}
            for it in items:
                b = by_rate.setdefault(str(float(it.get("gst_rate") or 0)),
                                       {"gross": 0.0, "taxable": 0.0, "tax": 0.0})
                b["taxable"] = round(b["taxable"] + float(it["taxable_value"]), 2)
                b["tax"] = round(b["tax"] + float(it["tax_amount"]), 2)
                b["gross"] = round(b["taxable"] + b["tax"], 2)
            taxable = round(sum(b["taxable"] for b in by_rate.values()), 2)
            tax = round(sum(b["tax"] for b in by_rate.values()), 2)
            view = {**view, "taxable": taxable, "tax": tax, "gross": round(taxable + tax, 2),
                    "by_rate": by_rate}
            gross = round(taxable + tax + float(order.get("round_off") or 0), 2)
    except (TypeError, ValueError):
        pass  # a legacy line without usable stamps: the rebuilt figures stand
    return priced_lines, view, gross


def _finish_advance_refund(repo, coll, doc: Dict[str, Any], current_user: dict) -> Dict[str, Any]:
    """Take a PENDING advance-refund doc to COMPLETED, one idempotent step at a
    time, so a press that crashed part-way is ROLLED FORWARD by the next press
    (never rolled back -- the customer may already have spent the credit):

      1. the credit-note number (invoiced orders): the one stamped on the
         order's claim if a press already took it, else a fresh one, stamped on
         the claim FIRST (compare-and-set) -- of two presses one number wins,
         the loser's is written off as unused; then on the doc;
      2. the store credit (idempotent row + guarded balance);
      3. the ORDER stamped (advance_refund_status, the note, payment REFUNDED,
         nothing owed) -- a required step: the GST returns keep the invoice
         only while this stamp says COMPLETED, so the doc is never COMPLETED
         (its note filed) without it;
      4. COMPLETED on the doc.

    Raises HTTPException 503 when a step cannot be written: everything done so
    far stays, and the next press continues from there."""
    order_id = doc["order_id"]
    return_id = doc["return_id"]
    order = repo.find_by_id(order_id) or {}
    if order.get("advance_refund_id") != return_id:
        raise HTTPException(status_code=409, detail="This order changed - reload it and check.")
    press_again = "Part of the refund could not be recorded just now. Press the button again to finish it."
    # The record is this press's too (a re-press finishing a record whose own
    # press died before stamping it): the stale-claim free conditions on it.
    repo.update_if(order_id, {"advance_refund_id": return_id, "advance_refund_record": None},
                   {"advance_refund_record": return_id})

    number = doc.get("credit_note_number")
    if doc.get("invoice_number") and not number:
        number = order.get("advance_refund_credit_note")
        if not number:
            if order.get("advance_refund_cn_minting_at") and not _advance_claim_is_stale(
                {"advance_refund_at": order.get("advance_refund_cn_minting_at")}
            ):
                # Another press is numbering THIS refund right now: never write
                # its number off from here.
                raise HTTPException(
                    status_code=409,
                    detail="This refund is being numbered right now - wait a minute and press again.",
                )
            # An earlier press began numbering and never stamped a number: it
            # may have taken a serial (named when it recorded it). Written off
            # for the CA only once THIS press's number is stamped -- the slow
            # press can then never win, so the write-off is never a phantom.
            earlier = (
                order.get("advance_refund_cn_minted")
                or "(unknown - taken at %s)" % order.get("advance_refund_cn_minting_at")
            ) if order.get("advance_refund_cn_minting_at") else None
            repo.update_if(order_id, {"advance_refund_id": return_id},
                           {"advance_refund_cn_minting_at": utc_now_iso(), "advance_refund_cn_minted": None})
            try:
                fresh = next_document_number(_get_db(), doc.get("store_id"), "C")
            except Exception as exc:
                # The mint refused (or failed): no serial to account for --
                # clear the marker so the next press writes nothing off.
                repo.update_if(order_id, {"advance_refund_id": return_id}, {"advance_refund_cn_minting_at": None})
                if not isinstance(exc, InvoiceNumberError):
                    logger.error("[RETURNS] credit note numbering failed for %s: %s", return_id, exc)
                    raise HTTPException(status_code=503, detail=press_again) from exc
                raise HTTPException(
                    status_code=400,
                    detail=f"The credit note cannot be numbered: {exc}. Fix the shop's invoice series, then press again.",
                ) from exc
            try:
                # The serial on record first, so a crash before the stamp
                # leaves a NAMED number for the next press to write off.
                repo.update_if(order_id, {"advance_refund_id": return_id}, {"advance_refund_cn_minted": fresh})
                won = repo.update_if(order_id, {"advance_refund_id": return_id, "advance_refund_credit_note": None},
                                     {"advance_refund_credit_note": fresh, "advance_refund_cn_minting_at": None,
                                      "advance_refund_cn_minted": None})
            except Exception as exc:  # noqa: BLE001 -- the minting marker stays: the next press writes it off
                logger.error("[RETURNS] credit note %s not stamped on order %s: %s", fresh, order_id, exc)
                raise HTTPException(status_code=503, detail=press_again)
            if won:
                number = fresh
                if earlier and earlier != fresh:
                    _record_unused_credit_note(earlier, order, return_id, current_user,
                                               "a press stopped between numbering and stamping")
            else:
                _record_unused_credit_note(fresh, order, return_id, current_user, "another press numbered it first")
                number = (repo.find_by_id(order_id) or {}).get("advance_refund_credit_note")
                if not number:
                    raise HTTPException(status_code=503, detail=press_again)
        try:
            coll.update_one({"return_id": return_id}, {"$set": {"credit_note_number": number}})
        except Exception as exc:  # noqa: BLE001
            logger.error("[RETURNS] credit note %s not stamped on %s: %s", number, return_id, exc)
            raise HTTPException(status_code=503, detail=press_again)

    credit = float(doc.get("credit_amount") or 0)
    credit_entry = doc.get("credit_entry")
    if credit > 0:
        credit_entry = _credit_back_advance(order, credit, return_id, current_user)
        if credit_entry is None:
            raise HTTPException(status_code=503, detail=press_again)

    try:
        stamped = repo.update_if(order_id, {"advance_refund_id": return_id}, {
            "advance_refund_status": "COMPLETED",
            "advance_refund_credit_note": number,
            "payment_status": "REFUNDED",
            "balance_due": 0.0,
        })
    except Exception as exc:  # noqa: BLE001
        logger.error("[RETURNS] order %s not stamped for refund %s: %s", order_id, return_id, exc)
        stamped = False
    if not stamped:
        raise HTTPException(status_code=503, detail=press_again)
    completed_at = utc_now_iso()
    try:
        coll.update_one(
            {"return_id": return_id, "status": "PENDING"},
            {"$set": {"status": "COMPLETED", "credit_entry": credit_entry,
                      "completed_at": completed_at, "created_at": completed_at}},
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("[RETURNS] advance refund %s not completed: %s", return_id, exc)
        raise HTTPException(status_code=503, detail=press_again)
    return {**doc, "status": "COMPLETED", "credit_note_number": number, "credit_entry": credit_entry,
            "completed_at": completed_at, "created_at": completed_at}


def _place_cash_legs(tenders: List[Dict[str, Any]], cash_paid_from: Optional[str],
                     store_id: Optional[str]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """THE rule for paying a customer cash outside the counter's own refund
    (the advance refund, "Cash owed - now paid"): from the shop's drawer
    (netted at Day-End, with a cash_count block like every counter refund;
    refused once today's Day-End is counted) or by HQ (recorded on a
    paid_outside_drawer leg, never netted). Returns (drawer-netted legs,
    paid-outside-drawer legs). 400 when the source of the cash is not said."""
    cash = round(sum(float(t["amount"]) for t in tenders if t["method"] == "CASH"), 2)
    if cash <= 0:
        return tenders, []
    if cash_paid_from is None:
        raise HTTPException(
            status_code=400,
            detail="Say whether the cash is paid from the shop's drawer or by HQ. Nothing was recorded.",
        )
    if cash_paid_from == "STORE_DRAWER" and _drawer_closed_today(store_id):
        raise HTTPException(
            status_code=409,
            detail=("Today's Day-End for this shop is already counted, so cash cannot "
                    "come out of its drawer now. Choose 'paid by HQ', or reopen the "
                    "Day-End first. Nothing was recorded."),
        )
    if cash_paid_from == "HQ":
        return ([t for t in tenders if t["method"] != "CASH"],
                [{"method": "CASH", "amount": cash, "paid_from": "HQ"}])
    return ([{**t, "cash_count": cash_denom.not_captured_block(cash_denom.rupees_to_paisa(t["amount"]))}
             if t["method"] == "CASH" else t for t in tenders], [])


def _drawer_closed_today(store_id: Optional[str]) -> bool:
    """True when the shop's Day-End for today is already submitted or locked:
    a drawer refund would land in a day that was counted. Fails CLOSED."""
    from ..services import eod_tally
    from ..utils.ist import ist_today

    coll = eod_tally._sessions_coll(_get_db())
    if coll is None:
        return False
    try:
        drawer = coll.find_one({"store_id": store_id, "session_date": ist_today().isoformat(),
                                "status": {"$in": [eod_tally.STATUS_BLIND_SUBMITTED,
                                                   eod_tally.STATUS_LOCKED]}})
    except Exception as exc:  # noqa: BLE001
        logger.error("[RETURNS] Day-End state unreadable for %s: %s", store_id, exc)
        raise HTTPException(status_code=503, detail="Could not check today's Day-End - try again.")
    if drawer is not None:
        # D110: every reader of a till drawer pays the audit row or manager
        # task it still owes (never raises; nothing owed, nothing written).
        eod_tally.settle_followup(coll, {"_id": drawer.get("_id")}, drawer)
    return drawer is not None


@router.post("/advance-refund", status_code=201)
async def refund_advance_and_cancel(
    body: AdvanceRefundRequest = Body(...),
    current_user: dict = Depends(require_roles(*_ADVANCE_REFUND_ROLES)),
):
    """Refund the advance on a not-yet-delivered order, then cancel it."""
    db = _get_db()
    if db is not None:
        from .finance import check_period_locked
        from ..utils.ist import ist_today

        check_period_locked(db, ist_today())

    repo = get_order_repository()
    order = repo.find_by_id(body.order_id) if repo is not None else None
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    order_id = order.get("order_id") or body.order_id
    store_id = order.get("store_id")
    if not can_access_store_scoped(store_id, current_user):
        raise HTTPException(status_code=403, detail="No access to the store this order belongs to.")
    coll = _returns_coll()
    if coll is None:
        raise HTTPException(status_code=503, detail="Returns store unavailable - nothing was recorded.")

    from .orders.cancel import cancel_order_core

    async def _cancel() -> Optional[Any]:
        # Never a 500 after the refund is recorded: any failure is reported as
        # "cancel pending - press again" beside the refund that stands.
        try:
            out = await cancel_order_core(order_id, body.reason, current_user) or {}
            failed = [what for flag, what in (("loyalty_reversal_failed", "the loyalty points"),
                                              ("stock_release_failed", "the stock"))
                      if out.get(flag)]
            if failed:
                return f"the order is cancelled but {' and '.join(failed)} could not be put back yet"
            return None
        except HTTPException as exc:
            logger.error("[RETURNS] advance refunded on %s but cancel failed: %s", order_id, exc.detail)
            return exc.detail
        except Exception as exc:  # noqa: BLE001
            logger.error("[RETURNS] advance refunded on %s but cancel crashed: %s", order_id, exc)
            return "the cancel could not run just now"

    def _respond(doc: Dict[str, Any], cancel_error, again: bool) -> Dict[str, Any]:
        total = float(doc.get("net_refund") or 0)
        done = "The advance was already refunded" if again else f"Refund of Rs {total:,.2f} recorded"
        return {
            "return_id": doc.get("return_id"),
            "order_id": order_id,
            "refund_amount": 0.0 if again else total,
            "refund_tenders": doc.get("refund_tenders"),
            "credit_note_number": doc.get("credit_note_number"),
            "order_status": (repo.find_by_id(order_id) or order).get("status") if cancel_error else "CANCELLED",
            "cancel_error": cancel_error,
            "message": (
                f"{done} and the order cancelled."
                if not cancel_error
                else f"{done}. Cancel pending: {cancel_error}. Press the button again to finish the cancel."
            ),
        }

    # Pressed again: finish what an earlier press started (roll FORWARD).
    done_id = order.get("advance_refund_id")
    if done_id:
        if order.get("status") == "CANCELLED":
            # A cancel whose points / stock undo did not finish: run it again
            # (the cancel door's own retry; both undos are idempotent).
            doc = coll.find_one({"return_id": done_id, "status": "COMPLETED"})
            if doc is not None and (order.get("loyalty_reversal_failed")
                                    or order.get("cancel_stock_release_failed")
                                    or "cancel_stock_released" not in order):
                return _respond(doc, await _cancel(), again=True)
            raise HTTPException(status_code=400, detail="This advance is already refunded and the order cancelled.")
        doc = coll.find_one({"return_id": done_id})
        if doc is None:
            # A claim with no refund record: a press still running, or one that
            # crashed before writing anything else -- free the order.
            if not _advance_claim_is_stale(order):
                raise HTTPException(
                    status_code=409,
                    detail="This refund is being recorded right now - wait a minute and reload.",
                )
            # THE stale-claim free (one compare-and-set on the record stamp: a
            # press that stamped first wins; a press freed first fails its
            # stamp and stops before any money -- the two never interleave).
            freed = release_stale_advance_claim(order)
            if freed.get("advance_refund_id") is None:
                order = freed
            else:
                order = repo.find_by_id(order_id) or {}
                doc = coll.find_one({"return_id": done_id})
                if doc is None:
                    raise HTTPException(
                        status_code=409,
                        detail="This refund is being recorded right now - wait a minute and reload.",
                    )
        if doc is not None:
            locked = _bill_month_locked(order)
            if locked:
                raise HTTPException(status_code=locked[0], detail=locked[1])
            if (doc.get("status") == "PENDING"
                    and any(t.get("method") == "CASH" for t in doc.get("refund_tenders") or [])
                    and _drawer_closed_today(store_id)):
                raise HTTPException(
                    status_code=409,
                    detail=("Today's Day-End for this shop is already counted, so the drawer cash of "
                            "this unfinished refund cannot be paid now. Reopen the Day-End first."),
                )
            # Finish whatever is not done: a PENDING record, or a COMPLETED one
            # whose order stamp did not land (a crash between the two).
            # "Already refunded" only when an EARLIER press completed it: the
            # press that completes it now reports the real amount to hand back.
            was_done = doc.get("status") == "COMPLETED" and str(
                order.get("advance_refund_status") or "").upper() == "COMPLETED"
            if not was_done:
                doc = _finish_advance_refund(repo, coll, doc, current_user)
            return _respond(doc, await _cancel(), again=was_done)

    # An earlier press freed after 2 minutes may have written its PENDING
    # record late: its finish refuses without the claim, so it wrote nothing
    # else -- void it rather than let it block every later refund.
    # Only one OLDER than a press can run and not the order's current claim: a
    # press that claimed a moment ago is writing its own record right now.
    from datetime import timedelta as _td

    _cutoff = (datetime.now(timezone.utc) - _td(seconds=_STALE_CLAIM_SECONDS)).isoformat()
    _held = (repo.find_by_id(order_id) or {}).get("advance_refund_id")
    # Never one that already moved money or took a note: its credit row
    # ('<id>:credit') or credit-note number means it stays, and the refund
    # below is refused ("ask an admin") -- voiding it and refunding again
    # would pay the advance back twice. Unreadable ledger: void nothing.
    _ledger = _ledger_coll()
    if _ledger is not None:
        for _stale in coll.find(
            {"order_id": order_id, "advance_refund": True, "status": "PENDING",
             "return_id": {"$ne": _held}, "created_at": {"$lt": _cutoff}}
        ):
            _rid = _stale.get("return_id")
            if _stale.get("credit_note_number") or _ledger.find_one({"_id": f"{_rid}:credit"}):
                continue
            coll.update_one(
                {"return_id": _rid, "status": "PENDING"},
                {"$set": {"status": "VOIDED", "voided_reason": "a later press found it without its claim"}},
            )
    # One reservation with every other door that gives money back on this
    # bill (#1397 round 7): the shared refund hold and the credit lock
    # (bill_money_door) from the plan to the finished refund.
    return_id = generate_return_id()
    with bill_money_door(_get_db(), getattr(repo, "collection", None), order_id, f"{ADVANCE_HOLD_PREFIX}{return_id}",
                         float(order.get("amount_paid") or 0), door="advance") as _fence:
        plan = _advance_refund_plan(order)
        if not plan["ok"]:
            raise HTTPException(status_code=plan.get("status_code", 400), detail=plan["reason"])
        if coll.count_documents({"order_id": order_id, "status": {"$ne": "VOIDED"}}):
            raise HTTPException(
                status_code=400,
                detail="This order already has a return against it. Ask an admin to settle it.",
            )
        total, credit, refund_tenders = plan["total"], plan["credit"], plan["refund_tenders"]
        status = order.get("status")

        # Cash: from the shop's drawer or from HQ (THE rule, _place_cash_legs).
        cash = round(sum(t["amount"] for t in refund_tenders if t["method"] == "CASH"), 2)
        refund_tenders, paid_outside_drawer = _place_cash_legs(refund_tenders, body.cash_paid_from, store_id)

        # A credit note for the WHOLE invoice (invoiced orders only).
        priced_lines: List[Dict[str, Any]] = []
        gst_view: Dict[str, Any] = {"taxable": 0.0, "tax": 0.0}
        note_value = 0.0
        if plan["invoice_number"]:
            priced_lines, gst_view, note_value = _whole_invoice_credit_note(order, order_id)

        # One refund per order, even under a double tap: claim the order first --
        # only while its status AND the money on it are what was read, so a payment
        # landing mid-refund makes this refuse instead of refunding a stale amount.
        # D79: first the fence -- the hold is still this press's and kept from here.
        _fence()
        # D85(2): ...and only while this door's own hold is still on the bill:
        # a door that stopped here and was cleared (_advance_doors_stopped)
        # claims nothing when it wakes.
        _own_hold = ({f"refund_holds.{ADVANCE_HOLD_PREFIX}{return_id}": {"$exists": True}}
                     if getattr(repo, "collection", None) is not None else {})
        if not repo.update_if(
            order_id,
            # ...and the invoice state the plan read: an invoice minted in
            # between would mean a refund with no credit note for it.
            {**_own_hold,
             "status": status, "advance_refund_id": None, "amount_paid": order.get("amount_paid"),
             "invoice_number": order.get("invoice_number"),
             # An e-invoice landing mid-refund would need an e-invoice credit note.
             "irn": order.get("irn"),
             # A superadmin credit note claims the order the same way (admin_edit).
             "post_invoice_credit_note_at": None},
            {"advance_refund_id": return_id, "advance_refund_at": utc_now_iso(), "advance_refund_record": None},
        ):
            raise HTTPException(
                status_code=409,
                detail="This order changed or is already being refunded - reload it and check.",
            )

        def _unclaim():
            repo.update_if(order_id, {"advance_refund_id": return_id},
                           {"advance_refund_id": None, "advance_refund_at": None, "advance_refund_record": None})

        # A counter return reserves its units on the order BEFORE it writes its
        # doc, and refuses once it sees advance_refund_id (create_return); a
        # payment landing in the same instant changes amount_paid (its write is a
        # compare-and-set on advance_refund_id too). Re-read after our claim: if
        # either got in first, back out with nothing written.
        fresh = repo.find_by_id(order_id) or {}
        try:
            handed_over = _goods_handed_over(fresh)
            other_note = _order_has_other_credit_note(fresh)
        except HTTPException:
            _unclaim()
            raise
        if other_note:
            _unclaim()
            raise HTTPException(status_code=409, detail=(
                "This order already has a credit note against it (a correction after the "
                "invoice). Nothing was refunded. Ask an admin to settle it."))
        if handed_over:
            _unclaim()
            raise HTTPException(status_code=409, detail=_HANDED_OVER)
        if (
            coll.count_documents({"order_id": order_id, "status": {"$ne": "VOIDED"}})
            or any(float((it or {}).get("returned_qty") or 0) > 0 for it in fresh.get("items") or [])
            or abs(float(fresh.get("amount_paid") or 0) - float(order.get("amount_paid") or 0)) > 0.005
            or (fresh.get("invoice_number") or None) != (order.get("invoice_number") or None)
        ):
            _unclaim()
            raise HTTPException(
                status_code=409,
                detail="This order changed while the refund started (a return or a payment) - nothing was refunded. Reload and check.",
            )

        actor_name = current_user.get("full_name", current_user.get("username", ""))
        now = utc_now_iso()
        doc: Dict[str, Any] = {
            "return_id": return_id,
            "order_id": order_id,
            "order_number": order.get("order_number"),
            "historical": bool(order.get("historical")),
            "customer_id": order.get("customer_id"),
            "customer_name": order.get("customer_name") or "",
            "store_id": store_id,
            "return_type": "RETURN",
            "advance_refund": True,
            # Invoiced: the whole invoice's lines and tax (THE credit note GSTR-1
            # / 3B read from returns.gst_breakup). Not invoiced: no tax was charged.
            "items": priced_lines,
            "returned_value": note_value or total,
            "gross_refund": note_value or total,
            "credit_note_value": note_value or None,
            "restocking_fee": 0.0,
            # The money actually given back: the advance, never the invoice value.
            "net_refund": total,
            "gst_breakup": gst_view,
            "credit_note_number": None,
            "invoice_number": plan["invoice_number"],
            "refund_amount": total,
            "refund_method": (refund_tenders or paid_outside_drawer)[0]["method"],
            # Drawer truth: the Day-End readers net these legs off -- only the
            # cash handed back from this shop's own drawer is among them.
            "refund_tenders": refund_tenders,
            "drawer_auto_netted": not paid_outside_drawer,
            "cash_paid_from": body.cash_paid_from if cash > 0 else None,
            "paid_outside_drawer": paid_outside_drawer or None,
            "credit_amount": credit or None,
            "credit_entry": None,
            # PENDING until every part is written (_finish_advance_refund): every
            # money / GST reader reads COMPLETED only, and a crash part-way is
            # finished by the next press, never rolled back.
            "status": "PENDING",
            "reason_summary": body.reason,
            "refund_approval_by": current_user.get("user_id"),
            "refund_approval_by_name": actor_name,
            "refund_approval_status": "APPROVED",
            "created_by": current_user.get("user_id"),
            "created_by_name": actor_name,
            # created_at is re-dated to the COMPLETION time when the refund
            # completes (_finish_advance_refund): Day-End and the GST period read
            # created_at, and a refund belongs to the day it went through.
            "created_at": now,
            "claimed_at": now,
        }
        try:
            coll.insert_one(dict(doc))
        except Exception as exc:  # noqa: BLE001
            logger.error("[RETURNS] advance refund %s not saved: %s", return_id, exc)
            _unclaim()  # nothing else was written yet
            raise HTTPException(
                status_code=503, detail="The refund could not be saved - nothing was recorded. Try again."
            )
        # Stamp the record on the order while the claim is still ours -- the
        # same single write the stale-claim free conditions on. Lost (the claim
        # was freed meanwhile): stop here, before any credit or note; the record
        # wrote nothing else and is voided later.
        if not repo.update_if(order_id, {"advance_refund_id": return_id}, {"advance_refund_record": return_id}):
            raise HTTPException(
                status_code=409,
                detail="This refund's claim was released meanwhile - nothing was refunded. Reload and check.",
            )

        doc = _finish_advance_refund(repo, coll, doc, current_user)

    try:
        from ..dependencies import get_audit_repository

        audit = get_audit_repository()
        if audit is not None:
            audit.create({
                "action": "ADVANCE_REFUNDED",
                "entity_type": "return",
                "entity_id": return_id,
                "store_id": store_id,
                "user_id": current_user.get("user_id"),
                "details": {"order_id": order_id, "refund_tenders": refund_tenders,
                            "paid_outside_drawer": paid_outside_drawer or None,
                            "credit_note_number": doc.get("credit_note_number"), "reason": body.reason},
                "created_at": now,
            })
    except Exception as exc:  # noqa: BLE001
        logger.warning("[RETURNS] advance refund audit skipped: %s", exc)

    # Cancel through the ONE cancel door; the refund above lets it pass the
    # money gate. A cancel failure leaves the refund standing and says so --
    # pressing the button again finishes the cancel (branch above).
    return _respond(doc, await _cancel(), again=False)


@router.get("/advance-refund/{order_id}")
async def advance_refund_preview(
    order_id: str,
    current_user: dict = Depends(require_roles(*_ADVANCE_REFUND_ROLES)),
):
    """What 'Refund advance and cancel' would give back on this order, or why
    it cannot -- the Orders screen's confirm dialog. No side effects."""
    repo = get_order_repository()
    order = repo.find_by_id(order_id) if repo is not None else None
    if not order or not can_access_store_scoped(order.get("store_id"), current_user):
        raise HTTPException(status_code=404, detail="Order not found")
    coll = _returns_coll()
    done_id = order.get("advance_refund_id")
    doc = coll.find_one({"return_id": done_id}) if (done_id and coll is not None) else None
    if doc is not None and order.get("status") != "CANCELLED":
        if doc.get("status") == "COMPLETED":
            return {"ok": True, "action": "finish_cancel", "total": 0.0, "refund_tenders": [],
                    "reason": "The advance is already refunded; the order still needs cancelling."}
        if doc.get("status") == "PENDING":
            tenders = list(doc.get("refund_tenders") or []) + list(doc.get("paid_outside_drawer") or [])
            return {"ok": True, "action": "finish_refund", "total": float(doc.get("net_refund") or 0),
                    "refund_tenders": tenders, "has_cash": any(t.get("method") == "CASH" for t in tenders),
                    "reason": ("A refund was started but not finished. Pressing the button finishes it "
                               "and cancels the order; hand the money back once it says recorded.")}
    plan = _advance_refund_plan(order)
    if plan["ok"]:
        plan["action"] = "refund_and_cancel"
        plan["has_cash"] = any(t["method"] == "CASH" for t in plan["refund_tenders"])
        if coll is not None and coll.count_documents(
            {"order_id": order.get("order_id") or order_id, "status": {"$nin": ["VOIDED", "PENDING"]}}
        ):
            plan = {"ok": False, "reason": "This order already has a return against it. Ask an admin to settle it."}
    return plan
