"""
IMS 2.0 - Shopify online-order ingestion (IMS = GST invoice system-of-record)
=============================================================================
Council B10 (owner-approved). Shopify CANNOT issue an India-GST-compliant tax
invoice, so for every online order placed on the seller's OWN store
(bettervision.in, Shopify), IMS becomes the invoice document-of-record:

  * Shopify's order confirmation is treated as a RECEIPT.
  * IMS mints the GST TAX INVOICE -- consecutive serial per (store, FY),
    per-line HSN + taxable + tax, IGST vs CGST+SGST chosen by place of supply
    (buyer DELIVERY state vs the supplying store/entity GSTIN state) -- exactly
    the rule the offline POS already uses (orders.py _build_invoice_gst_split).

This module is a PURE, GATED, NETWORK-FREE pipeline: it operates on a Shopify
order payload dict (the webhook body that the signed `/webhooks/shopify`
receiver already verified + persisted). It makes NO live Shopify call. With no
DB / no integration configured it SIMULATES and never crashes.

NO TCS / NO GSTR-8: bettervision.in is the seller's own D2C store, not an
e-commerce marketplace facilitating other people's goods, so Section 52 TCS /
GSTR-8 does not apply. We deliberately build no TCS logic here.

Idempotency (a replayed webhook must NEVER create a second order or double-count
revenue) is enforced at TWO layers:

  1. Shopify ORDER id -- a guarded `find_one` on `orders.shopify_order_id`. If an
     IMS order already exists for this Shopify order, we return it unchanged.
  2. Shopify WEBHOOK id (X-Shopify-Webhook-Id) -- recorded in
     `shopify_webhook_dedupe` with a unique `_id`; a replay of the same delivery
     short-circuits before any work. Best-effort (TTL-expired), the order-id
     guard is the hard backstop.

The created IMS order doc is tagged `channel="ONLINE"` so finance / P&L can
count it exactly once and tell online from in-store revenue.
"""

from __future__ import annotations

import logging
import math
import uuid
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Shopify product_type / title -> IMS GST category hint.
# Shopify line items don't carry an HSN, and the buyer's payload can't be
# trusted for tax nature, so we resolve the rate in priority order:
#   1. the matching IMS product master (by SKU) -> its real hsn_code + category
#      (authoritative -- that's the same SKU the catalog/POS bills)
#   2. a category hint mapped from Shopify product_type
#   3. the optical-dominant DEFAULT inside resolve_gst_rate (5%)
# The hint keys below are matched case-insensitively as substrings so
# "Sunglasses", "SUNGLASS", "Polarized Sunglasses" all map to SUNGLASS (18%).
# ---------------------------------------------------------------------------
_PRODUCT_TYPE_HINTS = [
    ("sunglass", "SUNGLASS"),
    ("frame", "FRAME"),
    ("contact", "CONTACT_LENS"),
    ("reading", "READING_GLASSES"),
    ("lens", "OPTICAL_LENS"),
    ("watch", "WATCH"),
    ("accessor", "ACCESSORIES"),
    ("case", "ACCESSORIES"),
    ("solution", "ACCESSORIES"),
]

_DEDUPE_COLLECTION = "shopify_webhook_dedupe"
# 30-day TTL on the webhook-id dedupe rows -- well past Shopify's ~48h retry
# window, so a legitimate late retry is still caught, but the collection
# can't grow unbounded.
_DEDUPE_TTL_SECONDS = 30 * 24 * 3600


# ============================================================================
# Order-shape guard -- THE single classifier for "may this payload be booked
# as an IMS order?", shared by ingest_shopify_order and online_order_mapper.
# ============================================================================
# Lives here (the lower layer) so both callers import ONE definition and the
# two layers can never contradict each other. A previous fix put the guard in
# the mapper only, which left the same shape bookable one layer down for any
# caller that bypasses the mapper -- scripts/import_shopify_order_history.py
# is such a caller, on the path that booked Rs 23.1L.
#
# WHY A SHAPE GUARD AT ALL. The Shopify topic is read from the UNSIGNED
# X-Shopify-Topic header, so a captured, validly-signed body can be relabelled
# as orders/create and routed here. Booking a non-order payload mints a
# phantom IMS order and burns a consecutive GST tax invoice serial on it, and
# none of the three idempotency layers fire because that id was never booked.
#
# WHY A POSITIVE SHAPE TEST, not just "does it name a parent". The first cut
# refused only payloads carrying a top-level `order_id`. That covers refunds,
# fulfillments and transactions -- but NOT checkouts, which carry `id` +
# `line_items` and NO `order_id`, because a checkout PRECEDES the order and so
# has no parent to name. checkouts/create and checkouts/update are live
# subscribed topics, and a checkout-shaped payload was proven to book a real
# order and consume invoice serial INV/BV-ONLINE-01/26-27/0001.

# Fields ONLY a real Order carries. Every entry here must be a field a
# checkout / draft order can NEVER have -- otherwise the positive test below
# degrades into "does it look vaguely like an order", and the only thing left
# standing between a checkout and a booked order is the negative checkout-marker
# rules, which is exactly the weaker design this test replaced.
#
# `name` was in this tuple and has been REMOVED: checkouts and draft orders both
# carry `name`, so a checkout that happened to lack BOTH checkout markers
# (no abandoned_checkout_url, no cart_token) passed the positive test on `name`
# alone and booked a phantom order that burned a GST invoice serial. Nothing on
# any real-order path depends on `name`: Shopify orders/* webhook bodies always
# carry order_number + financial_status + order_status_url, and the historical
# importer selects orders BY financial_status
# (scripts/import_shopify_order_history.py:36) so it cannot produce a body
# without one. Do not re-add `name` here.
_ORDER_MARKERS = ("order_number", "financial_status", "order_status_url")

# Fields that identify an abandoned-checkout payload.
_CHECKOUT_MARKERS = ("abandoned_checkout_url",)


def order_payload_refusal(
    payload: Dict[str, Any], *, booking: bool = True
) -> Optional[str]:
    """Return a refusal reason when `payload` must NOT be booked as an order.

    Returns None when the payload is order-shaped and may proceed.

    `booking=False` applies only the identity rule (a payload naming a parent
    order can never be booked under its own id) and skips the create-shape
    rules, so a legitimate status-only sync of an order we already hold -- a
    partial orders/updated body with no line_items -- is not refused.

    Reasons are stable strings; callers surface them verbatim:
      "child_resource_payload" -- names a parent order (refund/fulfillment/...)
      "checkout_payload"       -- an abandoned checkout, not an order
      "not_order_shaped"       -- carries no order marker at all
    """
    payload = payload if isinstance(payload, dict) else {}

    # 1. Explicit parent reference -> this payload's `id` is a CHILD id.
    #    Always applied: it decides which id we would resolve.
    parent = str(payload.get("order_id") or "").strip()
    if parent:
        return "child_resource_payload"

    if not booking:
        return None

    # 2. Checkout markers. These run FIRST only so an obvious checkout gets the
    #    precise "checkout_payload" reason instead of the generic one. They are
    #    a diagnosis aid, NOT the thing that stops a checkout being booked --
    #    rule 3 is. A checkout carrying neither marker still gets refused, and
    #    that must stay true: these two rules assume cart_token and
    #    abandoned_checkout_url are always present, and Shopify does not promise
    #    that.
    if any(payload.get(marker) for marker in _CHECKOUT_MARKERS):
        return "checkout_payload"
    if (
        payload.get("token")
        and payload.get("cart_token")
        and not payload.get("order_number")
    ):
        return "checkout_payload"

    # 3. Positive assertion, and the LOAD-BEARING rule: a real order carries at
    #    least one order marker. This is what catches the repo's own checkout
    #    fixture (id + token + line_items), a checkout carrying neither checkout
    #    marker, and a draft order (id + name + line_items, no order_number).
    if not any(payload.get(marker) for marker in _ORDER_MARKERS):
        return "not_order_shaped"

    return None


def _category_hint_from_shopify(line: Dict[str, Any]) -> str:
    """Best-effort IMS GST category from a Shopify line item's product_type /
    title. Returns '' when nothing matches (resolve_gst_rate then applies the
    optical-dominant default)."""
    haystack = " ".join(
        str(line.get(k) or "")
        for k in ("product_type", "title", "name", "variant_title")
    ).lower()
    for needle, category in _PRODUCT_TYPE_HINTS:
        if needle in haystack:
            return category
    return ""


def _resolve_line_tax_basis(line: Dict[str, Any], product_repo) -> Dict[str, Any]:
    """Resolve (hsn_code, category, gst_rate) for one Shopify line item.

    Authoritative path: match the IMS product master by SKU -> use its stored
    hsn_code + category. Fallback: a category hint from Shopify product_type.
    resolve_gst_rate() layers the SUPERADMIN-editable HSN->GST master over the
    static GST 2.0 table and never raises.
    """
    from . import stock_value
    from .gst_rates import resolve_gst_rate

    hsn: Optional[str] = None
    category = ""
    ims_product_id: Optional[str] = None
    cost_at_sale: Optional[float] = None

    sku = str(line.get("sku") or "").strip()
    if sku and product_repo is not None:
        try:
            prod = product_repo.find_by_sku(sku)
            if prod:
                hsn = prod.get("hsn_code") or prod.get("hsn") or None
                category = prod.get("category") or ""
                # Capture the IMS product_id (join via SKU) so the online-sale
                # stock decrement can FIFO-claim the right serialized units.
                ims_product_id = prod.get("product_id") or prod.get("id")
                # S4: freeze the cost the piece leaves the books at (THE
                # average), as POS does -- the COGS readers and a later
                # bill's true-up (product_cost._variance) read it.
                cost_at_sale = stock_value.average_cost(prod) or None
        except Exception:  # noqa: BLE001 - product lookup is best-effort
            pass

    if not hsn and not category:
        category = _category_hint_from_shopify(line)

    rate = resolve_gst_rate(hsn_code=hsn, category=category)
    return {
        "hsn_code": hsn,
        "category": category,
        "gst_rate": rate,
        "ims_product_id": ims_product_id,
        "cost_at_sale": cost_at_sale,
    }


def _f(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _paise(value: Any) -> int:
    """Rupees (Shopify sends money as strings) -> integer paise, exact
    (Decimal, half-up), so totals compare to the paisa. Unreadable or
    non-finite -> 0."""
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return 0
    if not d.is_finite():
        return 0
    return int((d * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _sum_paise(rows: Any, key: str = "amount") -> int:
    return sum(_paise(r.get(key)) for r in rows or [] if isinstance(r, dict))


def _discount_paise(line: Dict[str, Any]) -> int:
    """A line's (or shipping line's) discount: its discount_allocations --
    where Shopify puts discount codes and automatic discounts -- else the
    legacy total_discount. Never both: when allocations exist total_discount
    is either 0.00 or the same money again."""
    allocs = line.get("discount_allocations")
    if allocs:
        return _sum_paise(allocs)
    return _paise(line.get("total_discount"))


def _added_tax_paise(payload: Dict[str, Any], line: Dict[str, Any]) -> int:
    """Tax Shopify charged ON TOP of a line's price -- only when the store is
    explicitly NOT 'prices include tax'. It is money the buyer paid, so it is
    part of the GST-inclusive amount IMS bills (IMS then extracts its OWN GST
    from it by HSN, as for every online line)."""
    if payload.get("taxes_included") is False:
        return _sum_paise(line.get("tax_lines"), "price")
    return 0


def _shipping_line(
    payload: Dict[str, Any], goods: List[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """The shipping Shopify charged, as ONE invoice line (None when nothing
    is charged -- no shipping, or a free-shipping code took it all). The line
    carries its own discount (discount_amount).

    Shipping the seller charges with the goods is part of the value of that
    supply (CGST s.15) and a composite supply is taxed at the PRINCIPAL
    supply's rate (s.8(a)), so the line takes the HSN + GST rate of the
    biggest goods line. ponytail: principal = highest-value line; if the CA
    rules otherwise for a mixed 5%/18% basket, change it here only. Only its
    HSN + rate are taken: the line's category is SHIPPING, so it is never
    Rx-held as a lens or counted as frame/lens revenue."""
    disc_p = gross_p = 0
    titles: List[str] = []
    for sl in payload.get("shipping_lines") or []:
        if not isinstance(sl, dict):
            continue
        d = _discount_paise(sl)
        disc_p += d
        gross_p += max(_paise(sl.get("price")) - d, 0) + _added_tax_paise(payload, sl)
        if sl.get("title"):
            titles.append(str(sl["title"]))
    if gross_p <= 0 or not goods:
        return None
    principal = max(goods, key=lambda i: _f(i.get("item_total")))
    rate = principal.get("gst_rate") or 0.0
    gross = gross_p / 100
    taxable = round(gross / (1.0 + rate / 100.0), 2)
    return {
        "item_id": str(uuid.uuid4()),
        "item_type": "SHIPPING",
        "product_id": None,
        "product_name": "Shipping charges"
        + (f" ({', '.join(titles)})" if titles else ""),
        "sku": "",
        "quantity": 1,
        "unit_price": round(gross + disc_p / 100, 2),
        "discount_percent": 0.0,
        "discount_amount": disc_p / 100,
        "item_total": gross,
        "category": "SHIPPING",
        "hsn_code": principal.get("hsn_code"),
        "gst_rate": rate,
        "taxable_value": taxable,
        "tax_amount": round(gross - taxable, 2),
        # No IMS product: nothing is claimed from stock, routed or Rx-held.
        "ims_product_id": None,
    }


def _with_shipping(
    payload: Dict[str, Any], items: List[Dict[str, Any]]
) -> Tuple[List[Dict[str, Any]], float]:
    """THE order lines IMS bills for a Shopify order: the mapped goods lines
    plus the shipping line, and the order's total discount -- the discounts
    the invoice LINES carry, so the two always agree (a free-shipping code
    leaves no line, so no discount). One rule for the booking and the history
    import's dry run (scripts/import_shopify_order_history.py)."""
    lines = items + [s for s in [_shipping_line(payload, items)] if s]
    return lines, round(sum(_f(i.get("discount_amount")) for i in lines), 2)


_ADDRESS_FIELDS = (
    "name", "first_name", "last_name", "company", "address1", "address2",
    "city", "province", "province_code", "zip", "country", "country_code", "phone",
)


def _shipping_address(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The delivery address the buyer typed at checkout, kept on the order
    (shown, printed on the invoice, handed to the courier). None when
    Shopify sent none (a pickup / digital order)."""
    addr = payload.get("shipping_address")
    if not isinstance(addr, dict):
        return None
    out = {
        k: str(addr[k]).strip() for k in _ADDRESS_FIELDS if addr.get(k) not in (None, "")
    }
    return out or None


def _totals_check(
    payload: Dict[str, Any], grand_total: float, *, current: bool = False,
    historical: bool = False,
) -> Dict[str, Any]:
    """THE check that the IMS invoice is what Shopify charged: Shopify's total
    against the booked grand_total, to the paisa. MISMATCH is flagged on the
    order and tasked to an admin (never silently accepted); a body with no
    total (never a real order) is UNCHECKED. Shopify's own discount /
    shipping / tax figures ride along so the admin sees where it differs.
    Shopify's total is its current_total_price, which follows edits: the
    booking (an order first seen after an edit, when the create webhook was
    missed) and an edit's re-check (online_order_mapper) read the same rule.
    It also nets refunds of lines or shipping, so the money such a refund sent
    back is added back (IMS answers it with a credit note, shopify_refund) and
    it is never read as an edit; a refund that moved no money is not added
    back. Nor is a refund with no line or shipping (an edit's refund owed, a
    goodwill amount): IMS books no credit note for it and current_total_price
    does not net it, so the edit it pays back still reads a MISMATCH. A body
    without current_total_price is checked on total_price, except by the
    re-check (`current`): such a body says nothing about edits. So is a
    cancelled body or a history import (`historical`): their current figures
    net the cancel or the refunds, which IMS answers with credit notes, not
    edits."""
    pre, raw, refunded = "current_", payload.get("current_total_price"), 0.0
    if historical or payload.get("cancelled_at") or raw is None or str(raw).strip() == "":
        if current:
            return {"status": "UNCHECKED"}
        pre, raw = "", payload.get("total_price")
    else:
        from .shopify_refund import _money_back_on_shopify, _shipping_refunded

        refunded = sum(
            _money_back_on_shopify(r)[0]
            for r in payload.get("refunds") or [] if isinstance(r, dict) and (
                any(isinstance(rl, dict) and _f(rl.get("quantity")) > 0
                    for rl in r.get("refund_line_items") or [])
                or _shipping_refunded(r) > 0))
    if raw is None or str(raw).strip() == "":
        return {"status": "UNCHECKED"}
    shopify_p = _paise(raw) + _paise(refunded)
    ims_p = _paise(grand_total)
    ship_set = (payload.get("total_shipping_price_set") or {}).get("shop_money") or {}
    return {
        "status": "MATCH" if shopify_p == ims_p else "MISMATCH",
        "shopify_total": shopify_p / 100,
        "ims_total": ims_p / 100,
        "difference": (shopify_p - ims_p) / 100,
        "shopify_discounts": _paise(payload.get(pre + "total_discounts")) / 100,
        "shopify_shipping": (
            _paise(ship_set.get("amount"))
            if ship_set.get("amount") is not None
            else _sum_paise(payload.get("shipping_lines"), "price")
        ) / 100,
        "shopify_tax": _paise(payload.get(pre + "total_tax")) / 100,
        "taxes_included": payload.get("taxes_included"),
    }


def _raise_total_mismatch_task(db, order: Dict[str, Any]) -> None:
    """ONE admin task per order whose IMS total differs from what Shopify
    charged (dedupe_ref). The invoice stands as booked; an admin decides.

    The order insert and this task are two writes (no transactions on prod),
    so the order is stamped task_raised once the task exists: a replay of an
    order whose creator stopped in between raises it then (_booking_unsettled),
    and never again after an admin has closed it. Assigned to an admin (any
    shop: the online store has none of its own). Fail-soft: the paid order is
    already booked."""
    check = order.get("shopify_totals_check") or {}
    if check.get("status") != "MISMATCH" or check.get("task_raised"):
        return
    order_id = order.get("order_id")
    order_ref = order.get("order_number") or order.get("shopify_order_id")
    try:
        from ..dependencies import get_task_repository
        from .task_triggers import _person_holding, create_system_task, task_on_worklist

        repo = get_task_repository()
        ref = f"online_total_mismatch:{order_id}"
        # ONE id per mismatch EPISODE (this order, the episode number the
        # re-check gives an unbroken run of one pair of totals, that pair),
        # the insert-once rule (D128(1)): two sweeps at once raise it once,
        # the database refusing the copy. A later mismatch is a new episode
        # with its own id, even a pair seen before, so it is never swallowed
        # by a closed old task (online_order_mapper._edit_recheck).
        task_id = (
            f"TSK-TMM-{order_id}-E{int(check.get('episode') or 0)}"
            f"-{_paise(check.get('shopify_total'))}-{_paise(check.get('ims_total'))}"
        )
        created = create_system_task(
            repo,
            task_id=task_id,
            title=f"Online order {order_ref}: IMS total differs from what Shopify charged",
            description=(
                f"Shopify charged Rs {check['shopify_total']:.2f}; the IMS invoice is "
                f"Rs {check['ims_total']:.2f} (difference Rs {check['difference']:.2f}). "
                f"Shopify reports discounts Rs {check['shopify_discounts']:.2f}, "
                f"shipping Rs {check['shopify_shipping']:.2f}, tax "
                f"Rs {check['shopify_tax']:.2f}. Check the order before it ships "
                "or is filed."
            ),
            priority="P1",
            category="ONLINE_ORDER",
            store_id=order.get("store_id"),
            dedupe_ref=ref,
            assigned_to=_person_holding("ADMIN", None, any_store=True),
            extra={"link": "/online-store/orders", "payload": {"order_id": order_id}},
        )
        # Refused as a duplicate = the task exists: stamp it all the same so
        # the sweep stops feeding (never an endless retry). Stamped ONLY on
        # the episode handled here: a raiser working from an old read must
        # not mark a newer episode (written meanwhile, its own raise failed)
        # as alerted -- that stamp matches nothing and the sweep raises it.
        if task_on_worklist(repo, created, ref, task_id):
            episode = int(check.get("episode") or 0)
            db.get_collection("orders").update_one(
                {
                    "order_id": order_id,
                    "shopify_totals_check.status": "MISMATCH",
                    "shopify_totals_check.episode": episode if episode else {"$in": [None, 0]},
                    "shopify_totals_check.shopify_total": check.get("shopify_total"),
                    "shopify_totals_check.ims_total": check.get("ims_total"),
                },
                {"$set": {"shopify_totals_check.task_raised": True}},
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "[SHOPIFY_INGEST] total-mismatch task skipped for %s: %s", order_id, exc
        )


def _delivery_state(payload: Dict[str, Any]) -> str:
    """The buyer's place-of-supply state for an online order: the SHIPPING
    address province/code (delivery), falling back to billing. Returns the raw
    province string / code; orders._invoice_state_code normalizes it to a
    2-digit GST code."""
    for key in ("shipping_address", "billing_address"):
        addr = payload.get(key)
        if isinstance(addr, dict):
            cand = (
                addr.get("province_code") or addr.get("province") or addr.get("state")
            )
            if cand:
                return str(cand)
    return ""


def _map_line_items(payload: Dict[str, Any], product_repo) -> List[Dict[str, Any]]:
    """Map Shopify line_items -> IMS order item dicts with per-line HSN + GST
    rate + taxable + tax. Online prices are GST-INCLUSIVE (Shopify shows the
    all-in price the customer paid), so we extract tax from within the line
    gross: taxable = gross/(1+rate); tax = gross - taxable -- identical to the
    POS inclusive mode (orders._compute_per_category_gst)."""
    items: List[Dict[str, Any]] = []
    for line in payload.get("line_items") or []:
        if not isinstance(line, dict):
            continue
        qty = _f(line.get("quantity"), 1.0) or 1.0
        unit_price = _f(line.get("price"))
        # What the buyer PAID for this line, in exact paise (Website 1): the
        # list price less its discount -- a discount CODE reaches the line as
        # discount_allocations while total_discount stays 0.00, so reading
        # total_discount alone billed the full list price -- plus any tax
        # Shopify added ON TOP (a store not set to "prices include tax").
        disc_p = _discount_paise(line)
        gross_p = max(int(round(_paise(line.get("price")) * qty)) - disc_p, 0)
        gross_p += _added_tax_paise(payload, line)
        line_discount = disc_p / 100
        line_gross = gross_p / 100

        basis = _resolve_line_tax_basis(line, product_repo)
        rate = basis["gst_rate"]
        # Inclusive extraction (online price already includes GST).
        taxable = round(line_gross / (1.0 + rate / 100.0), 2)
        tax = round(line_gross - taxable, 2)

        # Carry any Rx powers the online channel captured (Shopify line-item
        # properties / a PIM mapping may attach sph/cyl/add/axis to a lens line).
        # These feed the clinical FLAG & HOLD evaluation; absent on a plain
        # frame/sunglass line, where they stay None.
        rx_powers = _extract_line_rx(line)

        items.append(
            {
                "item_id": str(uuid.uuid4()),
                "item_type": basis["category"] or "FRAME",
                "product_id": str(line.get("product_id") or "") or None,
                "product_name": line.get("title") or line.get("name") or "",
                "sku": line.get("sku") or "",
                "quantity": int(qty) if qty == int(qty) else qty,
                "unit_price": unit_price,
                "discount_percent": 0.0,
                "discount_amount": line_discount,
                "item_total": line_gross,
                "category": basis["category"],
                "hsn_code": basis["hsn_code"],
                "gst_rate": rate,
                "taxable_value": taxable,
                "tax_amount": tax,
                # IMS product_id (resolved via SKU) -- the join key the online
                # stock decrement claims serialized units by (the Shopify
                # product_id below is NOT the IMS one).
                "ims_product_id": basis.get("ims_product_id"),
                # S4: the IMS product's average at sale (None: no cost yet).
                "cost_at_sale": basis.get("cost_at_sale"),
                # Shopify identifiers kept for traceability / future reconcile.
                "shopify_product_id": str(line.get("product_id") or "") or None,
                "shopify_line_item_id": line.get("id"),
                "shopify_variant_id": line.get("variant_id"),
                # Clinical FLAG & HOLD inputs (None on non-lens lines).
                "prescription_id": _line_rx_id(line),
                "sph": rx_powers.get("sph"),
                "cyl": rx_powers.get("cyl"),
                "add": rx_powers.get("add"),
                "axis": rx_powers.get("axis"),
            }
        )
    return items


def _line_rx_id(line: Dict[str, Any]) -> Optional[str]:
    """Pull a prescription id off a Shopify line item, from the common spots a
    PIM / app maps it: a top-level field, or a line-item `properties` entry
    (Shopify's standard custom-attribute container)."""
    direct = line.get("prescription_id") or line.get("prescriptionId") or line.get("rx_id")
    if direct:
        return str(direct).strip() or None
    for prop in line.get("properties") or []:
        if isinstance(prop, dict):
            name = str(prop.get("name") or "").strip().lower().replace(" ", "_")
            if name in ("prescription_id", "prescriptionid", "rx_id", "rx"):
                val = str(prop.get("value") or "").strip()
                if val:
                    return val
    return None


def _extract_line_rx(line: Dict[str, Any]) -> Dict[str, Any]:
    """Extract sph/cyl/add/axis powers from a Shopify line item -- from top-level
    keys or from the line-item `properties` custom attributes. Returns a dict with
    None for any power not present (a plain frame line yields all-None)."""
    out: Dict[str, Any] = {"sph": None, "cyl": None, "add": None, "axis": None}
    for k in out:
        if line.get(k) not in (None, ""):
            out[k] = line.get(k)
    for prop in line.get("properties") or []:
        if not isinstance(prop, dict):
            continue
        name = str(prop.get("name") or "").strip().lower().replace(" ", "_")
        if name in out and out[name] in (None, "") and prop.get("value") not in (None, ""):
            out[name] = prop.get("value")
    return out


def _online_store_id(payload: Dict[str, Any]) -> str:
    """The ONLINE billing bucket (configurable via the shopify integration
    config `online_store_id`; defaults to a stable virtual store). Since
    multi-location PR 5 a live order is billed by its SHIPPING SHOP
    (online_fulfillment_route.route_order); this bucket bills only a
    historical import and an order no shop could be found for (route NONE,
    which claims nothing and is held under SELLER_UNKNOWN)."""
    import os

    return (
        str(payload.get("_ims_online_store_id") or "").strip()
        or os.getenv("ONLINE_STORE_ID", "").strip()
        or "BV-ONLINE-01"
    )


def _gst_buyer(payload: Dict[str, Any]) -> Dict[str, str]:
    """The BUYER side of an online order's GST split -- the delivery state
    (the place of supply) and the buyer's GSTIN -- persisted on the order as
    ``gst_buyer`` so the check that a lifted seller hold leaves the booked
    tax heads standing (online_fulfillment_route.seller_change) reads exactly
    what the booking read."""
    cust = payload.get("customer") if isinstance(payload.get("customer"), dict) else {}
    return {
        "state": _delivery_state(payload),
        "gstin": str(payload.get("customer_gstin") or (cust.get("gstin") if cust else "") or ""),
    }


def _seller_gst_fields(
    items: List[Dict[str, Any]],
    store_doc: Optional[Dict[str, Any]],
    buyer: Dict[str, Any],
) -> Dict[str, Any]:
    """The seller-dependent GST fields of an online order -- place of supply
    (the buyer's delivery state) and, ONLY on a successful split, interstate /
    tax_summary / tax_totals -- from THE place-of-supply split the offline POS
    uses. ONE rule for the booking and the check that a lifted seller hold
    leaves the booked tax heads standing (online_fulfillment_route
    .seller_change). ``buyer`` is ``_gst_buyer``'s dict.

    OS-008 follow-up (P2): on a FAILED split the three keys are OMITTED, not
    defaulted to interstate=False / empty tax -- a real bool False would
    isinstance-win at all seven finance/GST read sites forever, freezing the
    order into a wrong intra-state (CGST/SGST) classification and locking out
    both the state-map fallback and the later customer-state healing."""
    buyer_state = str((buyer or {}).get("state") or "")
    # A customer-shaped dict carrying the buyer's delivery state, so the shared
    # splitter resolves the place of supply.
    customer_shim = {
        "gstin": (buyer or {}).get("gstin") or "",
        "billing_address": {"state": buyer_state, "state_code": buyer_state},
        "state": buyer_state,
    }
    gst_split: Dict[str, Any] = {}
    try:
        from ..routers.orders import _build_invoice_gst_split

        gst_split = _build_invoice_gst_split(items, store_doc, customer_shim) or {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("[SHOPIFY_INGEST] gst split failed (continuing): %s", exc)
    out: Dict[str, Any] = {
        "place_of_supply": gst_split.get("place_of_supply", buyer_state),
        "place_of_supply_assumed": gst_split.get("place_of_supply_assumed", False),
    }
    if gst_split:
        out.update(
            interstate=gst_split.get("interstate", False),
            tax_summary=gst_split.get("rows", []),
            tax_totals=gst_split.get("totals", {}),
        )
    return out


def claim_plan(items: List[Dict[str, Any]], route: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    """THE plan of a routed online order's claim: ``{shop: [line with
    product_id = its IMS product and quantity = what that shop claims]}``.
    One shop claims every line (route.store_id), unless Shopify split the
    order: then each leg's lines at the shop that ships that leg. Lines with
    no IMS match are left out (not our serialized stock); a route that named
    no shop plans nothing."""
    lines = [
        {**it, "product_id": it.get("ims_product_id")}
        for it in items or []
        if it.get("ims_product_id")
    ]
    plan: Dict[str, List[Dict[str, Any]]] = {}
    if route.get("split"):
        by_line = {str(it.get("shopify_line_item_id")): it for it in lines}
        for r in route["split"]:
            line = by_line.get(str(r.get("line_item_id")))
            if line:  # a line IMS does not stock ships without a claim
                plan.setdefault(r["store_id"], []).append({**line, "quantity": r["qty"]})
    elif lines and route.get("store_id"):
        plan[route["store_id"]] = lines
    return plan


def _claim_online_units(
    db,
    order_id: str,
    order_ref: str,
    items: List[Dict[str, Any]],
    route: Dict[str, Any],
    held: Optional[Dict[str, Dict[str, int]]] = None,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """THE claim of a routed online order's serialized units -- the booking's
    and the Re-map re-route's (online_fulfillment_route.reroute_held_order).
    Returns (breakdown rows {product_id, store_id, qty}, the shops that
    claimed). Never raises: Shopify already took payment. ``held``
    (``{shop: {product_id: n}}``, Re-map only) is the units the order still
    holds SOLD where the plan wants them: they count as claimed and are never
    swapped for another unit, and only a shop that claims a NEW unit is
    tasked to ship (a shop already told, which may have packed it, is not
    told again).

    ONE shop per order (Q2): route_order already moved the order to a shop
    that covers every line when the assigned one was short -- unless Shopify
    itself split it, when each leg's lines are claimed at the shop that ships
    that leg (the units Shopify committed there). Lines with no IMS match are
    skipped -- not our serialized stock. A route that named NO shop (NONE)
    claims nothing and records no stock miss: nothing was ever to be claimed,
    and its SELLER_UNKNOWN hold (with its own task) owns the order -- an
    'oversell' record there sent a human to clear a hold no invoice can
    follow.

    FAIL LOUD on an under-claim: the invoice stands (Shopify took payment)
    but a unit could not be decremented -- an oversell needing operator
    action, recorded at the SHORT shop (a split leg's own shop, not the
    billing one) and named, so the sync-health tile + Sentry surface it."""
    breakdown: List[Dict[str, Any]] = []
    fulfillment_store = route.get("store_id")
    # _mark_units_sold claims by IMS product_id: claim_plan maps each line's
    # resolved ims_product_id onto product_id (the Shopify one is NOT IMS's).
    plan = claim_plan(items, route)
    if not plan:
        return breakdown, []
    try:
        expected = sum(int(ln.get("quantity") or 1) for lines in plan.values() for ln in lines)
        claimed = 0
        short: List[str] = []  # the shops that could not claim their own part
        gaps: Dict[str, int] = {}  # how many units each of them is short
        new: List[str] = []  # the shops that claimed a unit now
        for shop, lines in plan.items():
            have = dict((held or {}).get(shop) or {})
            todo: List[Dict[str, Any]] = []
            for ln in lines:
                q = int(ln.get("quantity") or 1)
                kept = min(have.get(ln["product_id"], 0), q)
                have[ln["product_id"]] = have.get(ln["product_id"], 0) - kept
                if kept:
                    claimed += kept
                    breakdown.append({"product_id": ln["product_id"], "store_id": shop, "qty": kept})
                if q > kept:
                    todo.append({**ln, "quantity": q - kept})
            n, rows = _claim_units_at(db, order_id, todo, shop)
            claimed += n
            breakdown.extend(rows)
            if n:
                new.append(shop)
            gap = sum(int(ln.get("quantity") or 1) for ln in todo) - n
            if gap > 0:
                short.append(shop)
                gaps[shop] = gap
        if new:
            from .online_fulfillment_route import fallback_store_id

            _raise_fallback_ship_tasks(
                db,
                order_id,
                order_ref,
                [r for r in breakdown if r["store_id"] in new],
                fallback_store_id() or "",
            )
        # A PRE-ORDER line with no unit is not an oversell (owner 2026-10-19:
        # only a Pre-order page sells at 0 stock): it waits for stock.
        waiting = _preorder_shortfall(db, plan, breakdown) if claimed < expected else []
        missed = claimed + sum(w["qty"] for w in waiting) < expected
        if waiting:
            # The oversell is named at the shops short of something OTHER
            # than a pre-order.
            for w in waiting:
                gaps[w["store_id"]] = gaps.get(w["store_id"], 0) - w["qty"]
            short = [s for s in short if gaps.get(s, 0) > 0]
        if missed:
            # ponytail: one task per order -- a split short at two shops
            # tasks the first and names both.
            _record_stock_miss(
                db,
                order_id,
                (short or [fulfillment_store])[0],
                "under_claim",
                {
                    "expected": expected - sum(w["qty"] for w in waiting),
                    "claimed": claimed,
                    "stores_tried": list(plan),
                    "short_stores": short,
                    "route": route.get("reason"),
                },
            )
        # THE end of a pre-order wait, for every claim (the booking, Re-map,
        # clear-hold's claim_the_missing): a shop no longer waiting has its
        # task closed; nothing waiting any more ends the wait.
        _settle_preorder_wait(db, order_id, waiting, _line_shortfall(plan, breakdown))
        if waiting:
            _record_preorder_wait(db, order_id, order_ref, waiting, hold=not missed)
    except Exception as exc:  # noqa: BLE001
        _record_stock_miss(db, order_id, fulfillment_store, "exception", str(exc))
    return breakdown, sorted({str(r["store_id"]) for r in breakdown})


def _claim_units_at(
    db,
    order_id: str,
    decrement_items: List[Dict[str, Any]],
    store_id: Optional[str],
):
    """Claim an online order's sold units at ONE shop -- the shipping shop
    online_fulfillment_route.route_order chose, or one leg of an order
    Shopify itself split (multi-location PR 5; the per-line cross-shop
    fallback that split an order over any shop holding stock is gone). Returns
    (claimed_total, breakdown rows {product_id, store_id, qty}). Reuses the
    atomic FIFO claim in orders._mark_units_sold, so two concurrent orders
    can never grab the same unit.

    An ONLINE (pooled, stockless) store is never claimed against: any
    AVAILABLE unit there is a phantom, and claiming it would fake a
    fulfilment nobody can ship. Nothing is claimed and the under-claim guard
    fires LOUDLY instead."""
    from ..routers.orders import _mark_units_sold
    from .stores_util import is_online_store

    breakdown: List[Dict[str, Any]] = []
    claimed_total = 0
    if not store_id or is_online_store(db, store_id):
        return 0, breakdown
    for line in decrement_items:
        pid = line.get("product_id") or ""
        qty = int(line.get("quantity") or 1)
        if not pid or qty < 1:
            continue
        marked = _mark_units_sold(order_id, [{**line, "quantity": qty}], store_id)
        if marked:
            claimed_total += len(marked)
            breakdown.append({"product_id": pid, "store_id": store_id, "qty": len(marked)})
    return claimed_total, breakdown


def _raise_fallback_ship_tasks(
    db,
    order_id: str,
    order_ref: str,
    breakdown: List[Dict[str, Any]],
    preferred: str,
) -> None:
    """One task per store that claimed units, other than ``preferred`` (the
    ONLINE_FULFILLMENT_STORE_ID dispatch default, which watches the online
    orders screen anyway), so its staff know to ship them (deduped per
    order+store). Since PR 5 that is the shop Shopify routed the order to, or
    the shop IMS moved it to. Fail-soft side channel."""
    stores = sorted(
        {
            str(r["store_id"])
            for r in breakdown
            if r.get("store_id") and str(r["store_id"]) != (preferred or "")
        }
    )
    if not stores:
        return
    try:
        from ..dependencies import get_task_repository
        from .task_triggers import create_system_task

        repo = get_task_repository()
        for s in stores:
            lines = [r for r in breakdown if str(r.get("store_id")) == s]
            units = sum(int(r.get("qty") or 0) for r in lines)
            create_system_task(
                repo,
                title=f"Online order {order_ref}: ship {units} unit(s) from your store",
                description=(
                    f"{units} unit(s) of this paid online order were allocated to "
                    "your store to ship. Pack and hand them to dispatch. "
                    "Products: "
                    + ", ".join(str(r.get("product_id")) for r in lines)
                ),
                priority="P2",
                category="ONLINE_ORDER",
                store_id=s,
                dedupe_ref=f"online_fallback_ship:{order_id}:{s}",
                extra={"link": "/orders", "payload": {"order_id": order_id}},
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "[SHOPIFY_INGEST] fallback ship task skipped for %s: %s", order_id, exc
        )


def _line_shortfall(
    plan: Dict[str, List[Dict[str, Any]]], breakdown: List[Dict[str, Any]]
) -> Dict[Tuple[str, str], int]:
    """{(shop, product_id): units the route wants there minus units claimed
    there} for every line the plan routes (0 = whole)."""
    out: Dict[Tuple[str, str], int] = {}
    for shop, lines in plan.items():
        for ln in lines:
            key = (str(shop), str(ln["product_id"]))
            out[key] = out.get(key, 0) + int(ln.get("quantity") or 1)
    for r in breakdown:
        key = (str(r["store_id"]), str(r["product_id"]))
        if key in out:
            out[key] -= int(r.get("qty") or 0)
    return out


def _preorder_shortfall(
    db, plan: Dict[str, List[Dict[str, Any]]], breakdown: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """The units of PRE-ORDER products the claim could not find, per shop the
    route sent that line to: [{product_id, sku, qty, ship_days, store_id}].
    The page is the model's -- read off the LEAD (variant_of) behind the
    SUPERADMIN gate, as the push reads it (web_page_type.effective_page_type).
    Any other product's shortfall stays an oversell."""
    from .web_page_type import PRE_ORDER, effective_page_type, lead_attributes, pages_enabled, ship_days_of

    short = {k: q for k, q in _line_shortfall(plan, breakdown).items() if q > 0}
    if not short or not pages_enabled(db):
        return []
    products = db.get_collection("products") if hasattr(db, "get_collection") else db["products"]
    spines = {
        str(d.get("product_id")): d
        for d in products.find(
            {"product_id": {"$in": sorted({pid for _s, pid in short})}},
            {"product_id": 1, "sku": 1, "attributes": 1, "variant_of": 1},
        )
    }
    pages = lead_attributes(db, spines)
    out: List[Dict[str, Any]] = []
    for (shop, pid), qty in sorted(short.items()):
        page = {"attributes": pages.get(pid) or {}}
        if effective_page_type(db, page, enabled=True) == PRE_ORDER:
            out.append({"product_id": pid, "sku": (spines.get(pid) or {}).get("sku"), "qty": qty,
                        "ship_days": ship_days_of(page), "store_id": shop})
    return out


# A pre-order waiting for stock rides the stock hold (the ship transitions
# refuse it) under its own text; clear-hold claims the units once they are
# in (online_fulfillment_route.claim_the_missing, keyed on stock_miss_reason).
# Nothing reserves a unit meanwhile: the till can sell it, so clear the hold
# the moment it is received.
PREORDER_WAIT_REASON = (
    "Pre-order awaiting stock - clear the hold as soon as the units are "
    "received (that claims them for this order)."
)


def _preorder_task_ref(order_id: Any, store_id: Any) -> str:
    return f"online_preorder:{order_id}:{store_id}"


def _record_preorder_wait(db, order_id, order_ref, waiting, *, hold=True) -> None:
    """A paid online PRE-ORDER whose units are not in yet: NOT an oversell (no
    online_stock_miss row, no ERROR, no P1). The order carries
    ``preorder_awaiting_stock`` (the lines, each at the shop its route sent
    it to) and -- unless a real stock miss already holds it (``hold`` False)
    -- the stock hold under PREORDER_WAIT_REASON; one task per shop tells it
    to get the units in. Fail-soft: the booking already stands."""
    logger.info("[SHOPIFY_INGEST] pre-order awaiting stock order=%s lines=%s", order_id, waiting)
    try:
        orders = db.get_collection("orders") if hasattr(db, "get_collection") else db["orders"]
        order = orders.find_one({"order_id": order_id}) or {}
        mark: Dict[str, Any] = {"preorder_awaiting_stock": waiting}
        if hold:
            mark.update({"fulfillment_hold": True, "stock_miss_reason": PREORDER_WAIT_REASON})
            if order.get("stock_hold_reason") in (
                None,
                "",
                (order.get("fulfillment_route") or {}).get("hold_reason"),
            ):
                mark["stock_hold_reason"] = PREORDER_WAIT_REASON
        orders.update_one({"order_id": order_id}, {"$set": mark})
    except Exception as exc:  # noqa: BLE001
        logger.warning("[SHOPIFY_INGEST] pre-order mark skipped for %s: %s", order_id, exc)
    try:
        from ..dependencies import get_task_repository
        from .task_triggers import create_system_task

        repo = get_task_repository()
        for shop in sorted({w["store_id"] for w in waiting}):
            lines = [w for w in waiting if w["store_id"] == shop]
            days = max((w.get("ship_days") or 0) for w in lines)
            what = ", ".join(f"{w['qty']} x {w.get('sku') or w['product_id']}" for w in lines)
            create_system_task(
                repo,
                title=f"Pre-order {order_ref}: get the stock in",
                description=(
                    f"Online pre-order {order_ref} is paid; its units are not in stock at "
                    f"this shop yet: {what}."
                    + (f" The customer was told it ships in about {days} days." if days else "")
                    + " Order or transfer them in, and clear the order's hold AS SOON AS "
                    "they are received -- that claims them for this order (until then "
                    "nothing keeps the till from selling them)."
                ),
                priority="P2",
                category="ONLINE_ORDER",
                store_id=shop,
                dedupe_ref=_preorder_task_ref(order_id, shop),
                extra={"link": "/orders", "payload": {"order_id": order_id}},
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[SHOPIFY_INGEST] pre-order task skipped for %s: %s", order_id, exc)


def _settle_preorder_wait(
    db, order_id: Any, waiting: List[Dict[str, Any]], shortfall: Dict[Tuple[str, str], int]
) -> None:
    """After a claim, before its wait is recorded: each shop the order WAS
    waiting at that this claim no longer waits at gets its task closed, the
    note saying what happened, per product (``shortfall``: _line_shortfall of
    this claim) -- every product still routed here and nothing short:
    claimed; every product now waiting at, or filled by, another shop: moved
    (Re-map); else no longer a pre-order (the page changed, or page types
    were switched off: a normal order now, an oversell if short).
    Nothing waiting any more drops ``preorder_awaiting_stock``. Touches no
    hold field (clear-hold and Re-map condition their writes on those).
    Fail-soft."""
    try:
        orders = db.get_collection("orders") if hasattr(db, "get_collection") else db["orders"]
        before = (orders.find_one({"order_id": order_id}) or {}).get("preorder_awaiting_stock") or []
        if not before:
            return
        from .online_fulfillment_route import _close_tasks

        still = {str(w["product_id"]) for w in waiting}

        def _elsewhere(shop: str, pid: str) -> bool:
            # Only once this shop is no longer routed for it: a split's other
            # shop filling ITS share says nothing about this shop's.
            return (shop, pid) not in shortfall and (pid in still or any(
                s != shop and p == pid and q <= 0 for (s, p), q in shortfall.items()
            ))

        for shop in sorted({str(w.get("store_id")) for w in before} - {str(w["store_id"]) for w in waiting}):
            pids = {str(w.get("product_id")) for w in before if str(w.get("store_id")) == shop}
            if all(shortfall.get((shop, pid), 1) <= 0 for pid in pids):
                note = "The pre-order's units are claimed."
            elif all(_elsewhere(shop, pid) for pid in pids):
                note = "This pre-order now waits at, or was filled by, another shop."
            else:
                note = ("No longer a pre-order (its website page changed, or page types were "
                        "switched off): it is handled as a normal order now.")
            _close_tasks([_preorder_task_ref(order_id, shop)], note)
        if not waiting:
            orders.update_one({"order_id": order_id}, {"$unset": {"preorder_awaiting_stock": ""}})
    except Exception as exc:  # noqa: BLE001
        logger.warning("[SHOPIFY_INGEST] pre-order settle skipped for %s: %s", order_id, exc)


def end_preorder_wait(db, order_id: Any, note: str) -> None:
    """The pre-order wait is over -- its units claimed (clear-hold), or the
    order cancelled / refunded: ``preorder_awaiting_stock`` goes and each
    shop's pre-order task is closed. Fail-soft."""
    try:
        orders = db.get_collection("orders") if hasattr(db, "get_collection") else db["orders"]
        order = orders.find_one({"order_id": order_id}) or {}
        waiting = order.get("preorder_awaiting_stock") or []
        if not waiting:
            return
        orders.update_one({"order_id": order_id}, {"$unset": {"preorder_awaiting_stock": ""}})
        from .online_fulfillment_route import _close_tasks

        _close_tasks(sorted({_preorder_task_ref(order_id, w.get("store_id")) for w in waiting}), note)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[SHOPIFY_INGEST] pre-order close skipped for %s: %s", order_id, exc)


# The stock miss's hold text, and its own marker on the order (stock_miss_reason).
STOCK_MISS_REASON = (
    "Stock could not be claimed for this paid online order "
    "(oversell) - resolve stock, then clear the hold."
)


def _record_stock_miss(db, order_id, store_id, reason, detail=None) -> None:
    """Fail-LOUD record of an online stock-decrement miss (an oversell: a paid
    online order whose physical units could not all be claimed). Logs at ERROR
    (so Sentry captures it), writes an `online_stock_miss` doc for the
    sync-health tile, puts the order on FULFILLMENT HOLD (the same flag the
    Rx flag-and-hold stamps -- the orders screens already badge it and the
    lifecycle transitions already refuse a held order), and raises ONE system
    task to the fulfilling store so a human is told TODAY -- a store does not
    open the sync page. The order itself still books: Shopify took payment
    (owner: never lose the sale). Itself fully fail-soft -- recording the miss
    must never raise out of ingestion (the invoice is already booked).
    reason: 'under_claim' | 'exception'."""
    logger.error(
        "[SHOPIFY_INGEST] ONLINE STOCK MISS order=%s store=%s reason=%s detail=%s",
        order_id,
        store_id,
        reason,
        detail,
    )
    if db is None:
        return
    try:
        coll = (
            db.get_collection("online_stock_miss")
            if hasattr(db, "get_collection")
            else db["online_stock_miss"]
        )
        if coll is not None:
            coll.insert_one(
                {
                    "order_id": order_id,
                    "store_id": store_id,
                    "reason": reason,
                    "detail": detail,
                    "resolved": False,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "[SHOPIFY_INGEST] could not record stock miss for %s: %s", order_id, exc
        )

    # FLAG-AND-HOLD (house shape, owner 2026-06-30): fulfillment_hold is the
    # one flag every orders surface reads (FE: rx_pending || fulfillment_hold)
    # and the ready/shipped/delivered transitions reject while it is set. The
    # stock hold owns its OWN reason field (stock_hold_reason) -- it must not
    # ride rx_hold_reason: that field is clinical Rx detail, and a stock miss
    # labelled "Rx hold" sent staff chasing a prescription that was never the
    # problem (orders.order_hold_kinds tells the two apart; it also still
    # recognises legacy orders whose stock reason landed in rx_hold_reason).
    # clear-rx-hold releases it after the stock is resolved. The miss ALWAYS
    # leaves its own marker (stock_miss_reason): clear-hold of a fixed seller
    # hold releases only the seller part while it stands. The reason field
    # is taken over only from the route's own pending-move / fulfillment-order
    # text (a move lifts exactly that text, so it must never lift a stock
    # miss): the seller check's hold keeps its reason -- it names what blocks
    # the invoice, and clear-rx-hold refuses to release it while it stands.
    order = None
    try:
        orders = (
            db.get_collection("orders") if hasattr(db, "get_collection") else db["orders"]
        )
        if orders is not None:
            order = orders.find_one({"order_id": order_id})
            hold_set: Dict[str, Any] = {
                "fulfillment_hold": True,
                "stock_miss_reason": STOCK_MISS_REASON,
            }
            if (order or {}).get("stock_hold_reason") in (
                None,
                "",
                ((order or {}).get("fulfillment_route") or {}).get("hold_reason"),
            ):
                hold_set["stock_hold_reason"] = STOCK_MISS_REASON
            orders.update_one({"order_id": order_id}, {"$set": hold_set})
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "[SHOPIFY_INGEST] stock-miss hold skipped for %s: %s", order_id, exc
        )

    raise_stock_miss_task(
        order_id, (order or {}).get("order_number") or order_id, store_id, reason, detail
    )


def raise_stock_miss_task(order_id, order_ref, store_id, reason, detail=None) -> None:
    """THE stock-miss task: ONE per order (dedupe_ref), store-scoped to the
    SHORT shop and best-effort assigned to its STORE_MANAGER; an
    unassigned/unacked task climbs the escalation ladder on its own. Raised
    by _record_stock_miss, and by a Re-map whose claim is short at another
    shop than the one already tasked. Fail-soft."""
    try:
        from ..dependencies import get_task_repository, get_user_repository
        from .task_triggers import create_system_task

        assigned = None
        try:
            user_repo = get_user_repository()
            if user_repo is not None and store_id:
                managers = user_repo.find_by_role("STORE_MANAGER", store_id) or []
                if managers:
                    assigned = managers[0].get("user_id")
        except Exception:  # noqa: BLE001
            assigned = None

        expected = claimed = None
        short_at: List[str] = []
        if isinstance(detail, dict):
            expected = detail.get("expected")
            claimed = detail.get("claimed")
            short_at = [str(s) for s in detail.get("short_stores") or []]
        units_bit = (
            f" Units: {claimed} of {expected} claimed."
            if expected is not None
            else ""
        ) + (f" Short at: {', '.join(short_at)}." if short_at else "")
        create_system_task(
            get_task_repository(),
            title=f"Online order {order_ref}: PAID but stock could not be claimed",
            description=(
                f"Online order {order_ref} is paid (the invoice is booked) but "
                f"its physical units could not all be claimed from stock "
                f"({reason}).{units_bit} The order is on fulfillment hold. "
                "Find or arrange the goods, then have an admin clear the hold "
                "before dispatch."
            ),
            priority="P1",
            category="ONLINE_ORDER",
            store_id=store_id,
            dedupe_ref=f"online_stock_miss:{order_id}",
            assigned_to=assigned,
            extra={"link": "/orders", "payload": {"order_id": order_id, "reason": reason}},
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "[SHOPIFY_INGEST] stock-miss task skipped for %s: %s", order_id, exc
        )


def _webhook_already_seen(db, webhook_id: Optional[str]) -> bool:
    """Layer-2 dedupe: record + detect a replayed X-Shopify-Webhook-Id.

    Returns True if this exact webhook delivery was already ingested. Uses an
    insert against a unique `_id`; a DuplicateKeyError means "seen before".
    Best-effort: any DB error returns False (the order-id guard still protects
    against a double-create), so a flaky dedupe collection never blocks a real
    order or crashes ingestion.
    """
    if not webhook_id or db is None:
        return False
    try:
        coll = db.get_collection(_DEDUPE_COLLECTION)
    except Exception:  # noqa: BLE001
        return False
    if coll is None:
        return False
    try:
        coll.create_index("created_at", expireAfterSeconds=_DEDUPE_TTL_SECONDS)
    except Exception:  # noqa: BLE001
        pass
    try:
        coll.insert_one(
            {
                "_id": f"shopify:{webhook_id}",
                "webhook_id": webhook_id,
                "created_at": datetime.now(timezone.utc),
            }
        )
        return False
    except Exception as exc:  # noqa: BLE001
        # DuplicateKeyError (or e11000) => replay. Any other error: treat as
        # not-seen and let the order-id guard decide.
        msg = str(exc).lower()
        if "duplicate key" in msg or "e11000" in msg:
            return True
        return False


def _booking_unsettled(db, existing: Dict[str, Any], historical: bool) -> Dict[str, Any]:
    """SF03: a replay of a booked order whose creator stopped between the insert
    and its stamped stock claim finishes that claim
    (online_fulfillment_route.finish_crashed_booking). {}: settled. Else
    {"booking_unsettled": why}, merged into the replay's answer: every caller
    goes on exactly as before (a duplicate mid-claim is normal), and the
    webhook drain reads the flag as NOT DONE, so the inbox retries it."""
    if historical or existing.get("is_test"):  # a test order claims nothing (ruling 27)
        return {}
    # A creator that stopped between the order insert and its total-mismatch
    # task: raise it now (a no-op once the order is stamped task_raised).
    _raise_total_mismatch_task(db, existing)
    from .online_fulfillment_route import finish_crashed_booking

    unstamped = "fulfillment_breakdown" not in existing and bool(existing.get("fulfillment_route"))
    why = finish_crashed_booking(db, existing)
    if why:
        return {"booking_unsettled": why}
    if unstamped:
        try:
            now_doc = db.get_collection("orders").find_one({"order_id": existing.get("order_id")}) or {}
        except Exception:  # noqa: BLE001
            now_doc = {}
        if "fulfillment_breakdown" in now_doc:
            # This replay finished the claim (finish_crashed_booking).
            return {"booking_recovered": True}
    return {}


# ---------------------------------------------------------------------------
# HISTORICAL import support (scripts/import_shopify_order_history.py).
# A historical import replays the FULL Shopify order history as settled IMS
# orders so finance / GST / reports see the online back-catalogue. It reuses
# THIS exact create path (line mapping + inclusive GST split + place-of-supply
# machinery) but, via `historical=True`, MUST NOT fire any live side effect:
# no Rx flag-and-hold, no stock decrement, no oversell write-back, no task
# creation, no loyalty earn, no messaging -- and no fresh per-FY invoice serial
# (a back-dated order can never consume the CURRENT financial year's consecutive
# sequence -- CGST Rule 46(b)). The order lands in a terminal status with its
# real Shopify order date preserved. Default False -> the live webhook path is
# byte-identical to before.
# ---------------------------------------------------------------------------

def _live_payment_fields(
    payload: Dict[str, Any], grand_total: float
) -> Dict[str, Any]:
    """amount_paid / balance_due / payment_status for a LIVE-ingested order,
    derived from the payload's financial_status (OS-007).

    The old create wrote amount_paid=grand_total for BOTH "paid" and
    "partially_paid" while balance_due stayed grand_total for anything not
    exactly "paid" -- a partially-paid order therefore booked amount_paid +
    balance_due == 2x grand_total (double-counted money) under an "UNPAID"
    chip. Now:

      * payment_status uses the ONE canonical vocabulary
        (utils.online_gst.PAYMENT_STATUS_MAP: paid->PAID,
        partially_paid->PARTIAL, ...), the same map _sync_existing_order_status
        applies on every later webhook -- so create and sync can never disagree.
      * amount_paid: "paid" -> grand_total; "partially_paid" -> grand_total
        minus Shopify's own total_outstanding (the order webhook carries no
        transactions[] list; total_outstanding is the payload's statement of
        what is still owed), clamped to [0, grand_total]. No parseable
        total_outstanding -> 0.0, the conservative minimum (an under-stated
        collection is repaired by the next orders/updated webhook; an
        over-stated one would fabricate collected money). Anything else
        (pending / authorized / voided / refunded) -> 0.0, the prior behaviour.
      * balance_due is ALWAYS grand_total - amount_paid, so the two fields can
        never again sum past the order value.
    """
    fin = str(payload.get("financial_status") or "").strip().lower()
    grand = round(_f(grand_total), 2)

    try:
        from ..utils.online_gst import PAYMENT_STATUS_MAP as _pay_vocab
    except Exception:  # noqa: BLE001 -- a vocab import must never drop/misbook an order
        # Degraded fallback MIRRORS the full live vocabulary (utils.online_gst)
        # so a voided/refunded create still books CANCELLED/REFUNDED -- matching
        # what the sync path (_sync_existing_order_status) would book -- instead
        # of the UNPAID a two-entry paid/partial-only subset would have produced.
        _pay_vocab = {
            "paid": "PAID",
            "partially_paid": "PARTIAL",
            "authorized": "UNPAID",
            "pending": "UNPAID",
            "voided": "CANCELLED",
            "refunded": "REFUNDED",
            "partially_refunded": "PARTIAL_REFUND",
        }

    if fin == "paid":
        amount_paid = grand
    elif fin == "partially_paid":
        try:
            outstanding = float(payload.get("total_outstanding"))
        except (TypeError, ValueError):
            outstanding = None
        if outstanding is not None and not math.isfinite(outstanding):
            # "NaN"/"inf" strings parse to non-finite floats that pass every
            # round/min/max clamp (all comparisons are False) and would persist
            # NaN money into Mongo -- treat them exactly like a missing value.
            outstanding = None
        if outstanding is None:
            amount_paid = 0.0
        else:
            amount_paid = min(max(round(grand - outstanding, 2), 0.0), grand)
    else:
        amount_paid = 0.0

    return {
        "amount_paid": amount_paid,
        "balance_due": round(grand - amount_paid, 2),
        "payment_status": _pay_vocab.get(fin, "UNPAID"),
    }


def _synth_gateway_payment(
    amount: float, shopify_order_id: Any, received_at: datetime
) -> Dict[str, Any]:
    """One synthesized SETTLED gateway payment row for a LIVE-ingested online
    order (OS-030). Shopify collected the money at checkout, OUTSIDE the IMS
    till, but the order previously booked payments: [] -- so the Day-End tender
    columns and the GST cross-check's payments_collected (which sums
    order.payments[].amount) read zero against real online sales. Mirrors the
    POS payment-row shape (orders.py record_payment) and the historical
    import's settled row so every payments[] consumer treats it uniformly."""
    from api.utils.event_time import utc_event_iso
    return {
        "payment_id": str(uuid.uuid4()),
        "method": "SHOPIFY",
        "amount": round(_f(amount), 2),
        "reference": f"shopify:{shopify_order_id}",
        "status": "SETTLED",
        "settled_outside_ims": True,
        "received_by": "SYSTEM_SHOPIFY_WEBHOOK",
        "received_at": utc_event_iso(received_at),
    }


# Shopify financial_status -> IMS payment_status for a SETTLED historical order.
# NOTE: partially_paid -> PAID (not PARTIAL). A historical import books the sale as
# fully SETTLED (amount_paid == grand_total, balance_due == 0, one settled payment
# row) so it never fabricates a phantom years-old receivable; labeling it PARTIAL
# while balance_due == 0 was internally inconsistent (a PARTIAL implies an open
# balance). The tiny uncollected remainder is treated as collected/written off at
# import time. (partially_refunded / refunded describe REFUND state, not payment,
# and net via synthesized GST credit notes -- see _book_historical_refund_credit_notes.)
_HIST_PAYMENT_STATUS_MAP = {
    "paid": "PAID",
    "partially_paid": "PAID",
    "partially_refunded": "PARTIAL_REFUND",
    "refunded": "REFUNDED",
}

# Shopify fulfillment_status -> IMS fulfillment_status (historical assumes shipped).
_HIST_FULFILLMENT_MAP = {
    "fulfilled": "FULFILLED",
    "partial": "PARTIAL",
    "restocked": "RESTOCKED",
}


def _order_datetime(payload: Dict[str, Any]) -> datetime:
    """The real order timestamp for a HISTORICAL import: Shopify `created_at`
    (fallback `processed_at` / `updated_at`), parsed to an aware UTC datetime.
    Falls back to now() only when none is parseable, so a historical order never
    silently loses its accounting period. Never raises."""
    for key in ("created_at", "processed_at", "updated_at"):
        raw = payload.get(key)
        if not raw:
            continue
        try:
            s = str(raw).strip()
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:  # noqa: BLE001 -- unparseable date -> try the next key
            continue
    return datetime.now(timezone.utc)


def _to_naive_utc(raw: Any) -> Optional[datetime]:
    """Parse a Shopify ISO timestamp to a NAIVE-UTC datetime (tzinfo stripped),
    the exact shape orders persist `created_at` in so it compares apples-to-apples
    with every finance/GST datetime window. Returns None when unparseable."""
    if not raw:
        return None
    if isinstance(raw, datetime):
        return raw.astimezone(timezone.utc).replace(tzinfo=None) if raw.tzinfo else raw
    try:
        s = str(raw).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    except Exception:  # noqa: BLE001
        return None


def _historical_overrides(payload: Dict[str, Any], grand_total: float) -> Dict[str, Any]:
    """The order-doc fields a HISTORICAL import overlays on the shared create
    shape: a terminal lifecycle status, a SETTLED payment (Shopify collected the
    money at sale time -> no phantom receivable), NO Rx / fulfillment hold (long
    dispensed), and the traceability markers. Tax math is untouched (reused)."""
    fin = str(payload.get("financial_status") or "").strip().lower()
    ful = str(payload.get("fulfillment_status") or "").strip().lower()
    if payload.get("cancelled_at"):
        status = "CANCELLED"
    elif fin == "refunded":
        status = "REFUNDED"
    else:
        status = "DELIVERED"
    return {
        "status": status,
        "payment_status": _HIST_PAYMENT_STATUS_MAP.get(fin, "PAID"),
        "fulfillment_status": _HIST_FULFILLMENT_MAP.get(ful, "FULFILLED"),
        # Settled OUTSIDE IMS at sale time -> full amount paid, zero balance so AR /
        # cash reports are never polluted with a fake receivable for an old order.
        "amount_paid": grand_total,
        "balance_due": 0.0,
        # A years-old sale is long dispensed: never Rx-hold or fulfillment-hold it.
        "rx_pending": False,
        "rx_hold_reasons": [],
        "rx_hold_reason": "",
        "fulfillment_hold": False,
        # Reversible + traceable, and protects the imported status from a late
        # Shopify webhook (see _sync_existing_order_status historical guard).
        "historical": True,
        "import_source": "shopify_order_history",
        # A single SETTLED payment row: the money was collected OUTSIDE IMS at sale
        # time (Shopify), so /gst/cross-check payments_collected (which sums
        # order.payments[].amount) stays COHERENT with sales_grand for back-months
        # instead of reading ~0 against a large books figure. This mirrors real
        # accounting: the full sale was collected, and any refund is booked
        # SEPARATELY as a GST credit note (see _book_historical_refund_credit_notes),
        # exactly like a live sale followed by a later refund.
        "payments": [
            {
                "payment_id": str(uuid.uuid4()),
                "method": "SHOPIFY",
                "amount": round(float(grand_total), 2),
                "reference": f"shopify:{payload.get('id')}",
                "status": "SETTLED",
                "settled_outside_ims": True,
                "received_by": "SYSTEM_SHOPIFY_HISTORY_IMPORT",
                "received_at": _order_datetime(payload).astimezone(timezone.utc).isoformat(),
            }
        ],
    }


def _refund_credit_note_date_iso(refund: Dict[str, Any], order_payload: Dict[str, Any]) -> str:
    """The ISO-STRING date a synthesized historical credit note is stamped with:
    the refund's own processed_at / created_at (so the CDNR is reported in the
    period the refund was ISSUED -- correct GST credit-note timing), falling back to
    the order date. New strings include UTC explicitly while preserving the
    original refund instant and the existing STRING storage type."""
    from api.utils.event_time import utc_event_iso
    for raw in (refund.get("processed_at"), refund.get("created_at")):
        dt = _to_naive_utc(raw)
        if dt is not None:
            return utc_event_iso(dt)
    return (
        _order_datetime(order_payload).astimezone(timezone.utc).isoformat()
    )


def _ensure_unique_hist_cn_ref_index(db) -> None:
    """Concurrency backstop for the historical CN booking: a UNIQUE PARTIAL index
    on credit_note_ledger.ref scoped to THIS import's rows (historical=True).

    Closes the find-then-insert race between the create-branch booking and a
    concurrent duplicate-path heal (parallel apply runs / the E11000 loser): the
    racing loser's insert trips the index and is treated as a DUPLICATE, never
    booked twice.

    Deliberately NARROWER than an all-string-refs unique index: live writers can
    legitimately reuse a ref (the manual store-credit endpoint persists a
    caller-supplied body.ref -- customers.py), so a blanket unique index on ref
    would start rejecting live inserts. Historical CN refs
    ('SHOPIFY-HIST-REFUND-<refund id>') are unique by construction and every
    historical CN row stamps historical=True, so the partial filter pins exactly
    the racing writes. Idempotent + fail-soft: an index-build failure (e.g.
    unexpected pre-existing duplicate rows in prod) logs and skips. The
    booking never relies on it (PR #1423 review R2-A): each historical note's
    ledger row is inserted under its own ``_id`` (_hist_cn_ledger_id), so a
    second writer of the same refund is refused by Mongo's always-present
    ``_id`` index whether or not this one exists. The index stays for rows an
    older import wrote with a random ``_id``."""
    try:
        coll = db.get_collection("credit_note_ledger")
        if coll is None:
            return
        coll.create_index(
            "ref",
            name="uniq_hist_cn_ref",
            unique=True,
            partialFilterExpression={
                "ref": {"$type": "string"},
                "historical": True,
            },
        )
    except Exception as exc:  # noqa: BLE001 -- backstop only; never block booking
        logger.warning(
            "[SHOPIFY_INGEST] uniq_hist_cn_ref index ensure failed (continuing: "
            "each note's ledger row is insert-once on its own _id): %s",
            exc,
        )


def _hist_cn_ledger_id(refund_id: str) -> str:
    """The ``_id`` of a historical refund's credit-note ledger row: its
    idempotency ref ('SHOPIFY-HIST-REFUND-<refund id>'). INSERT-ONCE without
    any index of ours (PR #1423 review R2-A): two import runs that both passed
    the "is it booked" read can land only one row -- the second insert is a
    duplicate key on ``_id``, which every Mongo collection always has. The
    importer is the only writer of these rows."""
    from . import shopify_refund

    return shopify_refund._hist_refund_ref(refund_id)


def _hist_cn_note_number(refund_id: str) -> str:
    """Short DETERMINISTIC GSTN-legal note number (<=16 chars, charset [A-Z0-9-])
    for a synthesized historical credit note: 'CNH-' + the alphanumeric tail of
    the Shopify refund id. Stored in a DEDICATED field (``note_number``) that the
    GSTR-1 CDNR builder prefers -- the internal idempotency ``ref``
    ('SHOPIFY-HIST-REFUND-<id>') is NEVER changed."""
    tail = "".join(ch for ch in str(refund_id) if ch.isalnum())[-12:].upper()
    return f"CNH-{tail}" if tail else "CNH-0"


def _book_import_goods(
    db, order_doc: Dict[str, Any], refund_id: str, goods: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Decision D66: an imported refund note's goods lines give their cost
    back in the P&L, so each piece is booked back on its order line the way
    every other door books one -- the counter's own check
    (returns._units_already_back) and its atomic claim, with this refund's
    mark (returns._claim_returnable_qty). The goods lines kept are what the
    line's mark for THIS refund says, read back from the stored order after
    the claim: a piece the counter (or another refund) already took back is
    never given back a second time, and a re-run (the import's duplicate-path
    heal) books nothing twice -- the mark is per refund, so a claim already on
    the line matches no second time -- and stamps the same lines again.

    PR #1423 review D: an answer that cannot be read (the docs, the claim, the
    order read back) raises -- never "money only" taken as final: the caller
    leaves the note unstamped and reports it failed, and the next import run
    heals it from the mark."""
    from ..routers import returns as _r

    order_id = order_doc.get("order_id")
    orders = db.get_collection("orders")

    def _fresh():
        doc = orders.find_one({"order_id": order_id}, {"_id": 0, "items": 1})
        if doc is None:
            raise RuntimeError(f"order {order_id} not found")
        return _r._order_line_index(doc)

    def _mark(line) -> float:
        return float((line.get("restocked_refunds") or {}).get(str(refund_id)) or 0)

    idx = _fresh()
    want: Dict[str, list] = {}
    for g in goods:
        orig = (idx["by_item"].get(str(g.get("order_item_id")))
                or idx["by_product"].get(str(g.get("product_id"))))
        if orig is not None:
            key = str(orig.get("item_id") or orig.get("product_id"))
            row = want.setdefault(key, [orig, 0.0, []])
            row[1] += float(g.get("return_qty") or 0)
            row[2].append(g)
    for orig, qty, _lines in want.values():
        need = qty - _mark(orig)
        if need <= 0:
            continue
        back = _r._units_already_back(order_id, orig)
        if back is None:
            raise RuntimeError(f"returns of order {order_id} could not be read")
        keep = max(0.0, min(need, _r._line_purchased_qty(orig) - back[0]))
        if keep > 0:
            _r._claim_returnable_qty(order_id, orig, keep, refund_id, qty, uuid.uuid4().hex)
    idx = _fresh()
    kept: List[Dict[str, Any]] = []
    for key, (_orig, _qty, lines) in want.items():
        line = idx["by_item"].get(key) or idx["by_product"].get(key) or {}
        left = _mark(line)
        for g in lines:
            q = min(float(g.get("return_qty") or 0), left)
            left -= q
            if q > 0:
                kept.append({**g, "return_qty": q})
    return kept


def _book_historical_refund_credit_notes(
    db, payload: Dict[str, Any], order_doc: Dict[str, Any]
) -> Dict[str, Any]:
    """Synthesize GST CREDIT NOTES for a refunded / partially_refunded HISTORICAL
    order so the imported refund NETS the imported sale in GSTR-1 (CDNR) instead of
    leaving the full sale as overstated output tax + revenue.

    NO NEW TAX MATH -- every rupee of taxable/tax is recovered from the ORIGINAL
    order line and backed out through the SAME machinery the live Shopify-refund
    path uses (shopify_refund._build_return_lines -> returns._priced_return_lines ->
    returns_engine.gst_breakup_lines). The reversal is written to
    `credit_note_ledger` (the CDNR source reports.py reads) with:
      * created_at as an ISO STRING (the CDNR query + the ledger both use strings);
      * delta 0.0 / settlement EXTERNAL -- the money went back OUTSIDE IMS years ago,
        so the CDNR row is written for the GST reversal but NO redeemable store
        credit is minted (mirrors the live card-refund bump_balance=False shape);
      * a GSTN-legal ``note_number`` ('CNH-<id tail>', <=16 chars) for the CDNR
        filing (the internal ref stays the long idempotency key).

    AMOUNT RECONCILIATION (mirrors the live path's _shopify_refunded_amount +
    DISCREPANCY routing): the billed line gross may differ from what Shopify
    ACTUALLY refunded (partial / goodwill / restock-without-refund). When they
    disagree beyond _AMOUNT_EPS the credit note is PROPORTIONALLY SCALED to the
    actual refunded amount (pure arithmetic on the already-derived split -- no
    re-derived GST; ``billed_gross`` records the pre-scale figure), and a refund
    Shopify shows NO money for is reported as residual, never auto-posted. The
    billed gross is never silently over-posted.

    A minimal `returns` doc stamped with each Shopify refund id is written FIRST
    (_claim_returns_doc): it is this import's CLAIM of the refund, the same claim
    a live refund door takes, so the import and a webhook / accountant Confirm
    racing it book ONE credit note between them (PR #1423 review F-1423-G), and a
    FUTURE real refund webhook for the same refund is recognised as
    already-credited by shopify_refund._refund_already_processed. Order per
    refund: claim (written UNFINISHED) -> goods booked back on the order line
    -> ledger row -> the claim stamped finished (decision D103(1)). A run cut
    off anywhere in between leaves an unfinished claim: no reader takes it for
    a credited refund, a live door answers "held by the import" (never a
    silent duplicate), and the next run finishes it once and reports it
    (unfinished_claims_found / unfinished_claims_finished).

    Coverage: a `partially_refunded` order books one credit note per refund entry
    (from its refund_line_items). A fully `refunded` order with no per-line refund
    detail -- refunds[] missing OR every refund amount-only/unmappable (the normal
    Shopify shape for 'refund custom amount' / shipping-only refunds) -- reverses
    the WHOLE order (still via the reused pricing, reconciled against the total
    actually refunded, idempotent on the ``orderfull:<id>`` pseudo id) so a full
    refund can never book as full revenue. Amount-only refunds on a
    partially_refunded order are counted in `unmapped_refunds` (reported, never
    fabricated).

    Idempotent + fail-soft: an already-booked ref/refund-id is skipped; any error is
    swallowed (the order is already booked). Returns a small summary dict."""
    summary: Dict[str, Any] = {
        "credit_notes": 0,
        "gross": 0.0,
        "tax": 0.0,
        "unmapped_refunds": 0,
        # CN bookings that FAILED (pricing exception / ledger insert error) --
        # distinct from unmapped residuals: these are healable by a re-run (the
        # duplicate path re-invokes this idempotent function).
        "cn_failed": 0,
        "cn_failed_refund_ids": [],
        # Refunds whose CN was ALREADY booked (by a prior run or a concurrent
        # racer). Non-zero GATES OFF the whole-order fallback: the prior run's
        # per-refund booking decision and residual policy stand -- re-firing the
        # fallback would stack a whole-order CN on top of existing per-refund
        # CNs (reversal exceeding the invoice).
        "duplicate_refunds": 0,
        # Decision D103(1): claims of this import that an earlier run left
        # unfinished (it stopped between its claim and the "finished" stamp),
        # and how many of them this run finished.
        "unfinished_claims_found": 0,
        "unfinished_claims_finished": 0,
    }
    fin = str(payload.get("financial_status") or "").strip().lower()
    if fin not in ("refunded", "partially_refunded"):
        return summary

    refunds = payload.get("refunds")
    if not isinstance(refunds, list) or not refunds:
        # No per-refund detail. A FULL refund still must net the whole sale, so
        # synthesize a single whole-order reversal; a partial with no detail can't
        # be line-mapped -> report it as residual (never fabricate a split).
        if fin == "refunded":
            refunds = [
                {"id": f"orderfull:{payload.get('id')}", "_reverse_whole_order": True}
            ]
        else:
            summary["unmapped_refunds"] = 1
            return summary

    def _record_failed(refund: Dict[str, Any]) -> None:
        summary["cn_failed"] += 1
        rid = str(refund.get("id") or "?").strip() or "?"
        if len(summary["cn_failed_refund_ids"]) < 20:
            summary["cn_failed_refund_ids"].append(rid)

    def _all_failed() -> Dict[str, Any]:
        # Nothing could be booked (no ledger, no pricing machinery): every
        # refund is reported failed -- never an order that reads as having
        # nothing to reverse. The next import run books them.
        for refund in refunds:
            if isinstance(refund, dict):
                _record_failed(refund)
        return summary

    try:
        ledger = db.get_collection("credit_note_ledger")
    except Exception:  # noqa: BLE001
        ledger = None
    if ledger is None:
        return _all_failed()
    try:
        returns_coll = db.get_collection("returns")
    except Exception:  # noqa: BLE001
        returns_coll = None

    try:
        from ..routers.returns import ReturnLine, _priced_return_lines
        from . import returns_engine as engine
        from . import shopify_refund
    except Exception as exc:  # noqa: BLE001
        logger.warning("[SHOPIFY_INGEST] historical refund machinery import failed: %s", exc)
        return _all_failed()

    # The historical CN ref index is a backstop only (each note's ledger row is
    # insert-once on its own _id). The returns uniq_shopify_refund_id index is
    # NOT a backstop (PR #1423 review F-1423-G): it is what makes this import's
    # claim of a refund and a live refund door's claim of the same refund ONE
    # claim. If it cannot be confirmed nothing is booked (reported failed; the
    # next import run books it) -- a missing index must never be able to
    # double a GST reversal (the D82 rule).
    _ensure_unique_hist_cn_ref_index(db)
    try:
        shopify_refund._ensure_unique_refund_index(
            db, shopify_refund._RETURNS_COLLECTION, strict=True
        )
        claimable = returns_coll is not None
    except Exception as exc:  # noqa: BLE001
        claimable = False
        logger.warning(
            "[SHOPIFY_INGEST] uniq_shopify_refund_id on returns could not be confirmed "
            "-- no historical credit note is booked on order %s this run: %s",
            order_doc.get("order_id"), exc,
        )

    customer_id = order_doc.get("customer_id")
    billing_store = order_doc.get("store_id")
    order_items = [i for i in (order_doc.get("items") or []) if isinstance(i, dict)]
    unmapped_real_ids: List[str] = []

    def _claim_returns_doc(
        refund_id: str, gross: float, gst_view: Dict[str, Any], cn_date: str,
        covered_by: Optional[str] = None,
    ) -> Optional[str]:
        """THE claim of one Shopify refund, taken BEFORE anything is booked for
        it: the returns doc stamped with the refund id -- the same claim a live
        refund door takes (shopify_refund._post_locked), under the same
        uniq_shopify_refund_id index, so exactly one of them holds the refund.
        'new': inserted now. 'mine': this import's doc was already there (an
        earlier or a concurrent run, or this insert's reply was lost).
        'theirs': a live door's doc holds the refund -- it books it, the import
        books nothing. None: no answer (not claimable, the write refused, the
        read-back failed) -- nothing is booked; reported failed.

        Decision D103(1): the claim is written UNFINISHED -- status PENDING,
        credit_note_issued False, the state the live doors' own unfinished
        rule reads (shopify_refund._unfinished_claim) -- and is stamped
        finished (_finish_claim) only once the ledger row it stands for (its
        own ref, or `covered_by`) is stored. Until then no reader takes it
        for a credited refund (the P&L and the GST returns read COMPLETED
        returns), a live door never re-claims it (it is the import's:
        _claim_stale_refund_for_retry) and answers "held by the import", and
        the next import run finishes it. Finished, it makes a FUTURE webhook
        for this refund a duplicate."""
        if not claimable:
            return None
        try:
            doc = {
                "return_id": f"RET-HIST-{refund_id}",
                "shopify_refund_id": refund_id,
                "order_id": order_doc.get("order_id"),
                "order_number": order_doc.get("order_number"),
                "customer_id": customer_id,
                "store_id": billing_store,
                "return_type": "CREDIT_NOTE",
                "source": "shopify_order_history",
                "channel": "ONLINE",
                "returned_value": round(gross, 2),
                "gross_refund": round(gross, 2),
                "net_refund": round(gross, 2),
                "gst_breakup": gst_view,
                "credit_note_issued": False,
                "settled_externally": True,
                "status": "PENDING",
                "historical": True,
                "created_at": cn_date,
                # Decision D119: a worker still running the code before
                # this claim existed must not take it over as a dead run's
                # (it is "old" by its historical date) -- see the marker.
                "reprocessing_at": shopify_refund.IMPORT_CLAIM_MARKER,
            }
            if covered_by:
                doc["covered_by_ref"] = covered_by
            # Its own _id: one RET-HIST doc per refund across import runs (a
            # racing heal, a lost reply).
            doc["_id"] = doc["return_id"]
            returns_coll.insert_one(doc)
            return "new"
        except Exception:  # noqa: BLE001
            # A lost reply, another import run's insert, or a live door's
            # claim: whose doc holds the refund id decides. Never "landed"
            # because SOME doc is there (PR #1423 review F-1423-G).
            try:
                held = returns_coll.find_one({"shopify_refund_id": refund_id}, {"_id": 0, "return_id": 1})
            except Exception:  # noqa: BLE001
                return None
            if held is None:
                return None
            return "mine" if held.get("return_id") == f"RET-HIST-{refund_id}" else "theirs"

    # The refund ids whose claim a run before this one left unfinished.
    found_unfinished: set = set()

    def _finish_claim(refund_id: str) -> bool:
        """Stamp this import's claim of a refund FINISHED. Called only after
        the ledger row the claim stands for is known to be stored (decision
        D103(1)). False when the stamp could not be written: the claim stays
        unfinished, the caller reports the refund failed, and the next run
        stamps it (it books nothing: the row exists)."""
        try:
            res = returns_coll.update_one(
                {"return_id": f"RET-HIST-{refund_id}", "source": "shopify_order_history"},
                {"$set": {"credit_note_issued": True, "status": "COMPLETED"},
                 "$unset": {"reprocessing_at": ""}})  # the D119 marker: finished
            if getattr(res, "matched_count", 1) == 0:
                raise RuntimeError("no record to stamp")
        except Exception:  # noqa: BLE001
            logger.warning("[SHOPIFY_INGEST] historical refund %s: its record could not be stamped "
                           "finished -- reported failed, the next import run stamps it", refund_id)
            return False
        if refund_id in found_unfinished:
            found_unfinished.discard(refund_id)
            summary["unfinished_claims_finished"] += 1
        return True

    def _give_up_claims(refund_ids: List[str], cover_ref: str) -> None:
        """Delete this import's claims of refunds a whole-order note was to
        cover and never will: they stand for no note, and would only keep a
        live door from handling those refunds (decision D103(2))."""
        for rid in refund_ids:
            try:
                returns_coll.delete_one(
                    {"return_id": f"RET-HIST-{rid}", "covered_by_ref": cover_ref})
            except Exception:  # noqa: BLE001 -- the next run gives it up
                logger.warning("[SHOPIFY_INGEST] claim of refund %s not given up", rid)
            if rid in found_unfinished:  # never a booking: not one to finish
                found_unfinished.discard(rid)
                summary["unfinished_claims_found"] -= 1

    def _process(refund: Dict[str, Any]) -> str:
        """Book ONE refund's credit note. Returns 'booked' | 'duplicate' |
        'unmapped' | 'skipped' (idempotency, mapping and reconciliation applied)."""
        refund_id = str(refund.get("id") or "").strip()
        if not refund_id:
            return "skipped"
        ref = shopify_refund._hist_refund_ref(refund_id)

        # Idempotency: the ONE "is this refund booked" rule (a re-run of the
        # import, a webhook, the status sweep or a queued review row booked it).
        # Booked means its RET-HIST doc, FINISHED, and the ledger row the doc
        # stands for. Anything less is this import's own unfinished booking
        # and is finished here (heal), with no second ledger row:
        #   * the doc (the claim) unfinished or with no ledger row -- a run
        #     cut off after its claim (PR #1423 review F-1423-G: the claim is
        #     taken first; decision D103(1): it is stamped finished last);
        #   * a ledger row with no doc -- a run of an earlier version, which
        #     wrote the row first (PR #1423 review D).
        heal = has_row = False
        try:
            # strict: a read that fails is no answer -- never "not booked",
            # which would book a second note over one an older run stored.
            processed = shopify_refund._refund_already_processed(db, refund_id, strict=True)
        except Exception:  # noqa: BLE001
            logger.warning("[SHOPIFY_INGEST] historical refund %s: could not read whether it is "
                           "booked -- reported failed, the next import run books it", refund_id)
            return "skipped"
        if processed:
            try:
                has_row = ledger.find_one({"ref": ref}, {"_id": 1}) is not None
                held = (returns_coll.find_one({"shopify_refund_id": refund_id},
                                              {"_id": 0, "return_id": 1, "covered_by_ref": 1,
                                               "credit_note_issued": 1})
                        if returns_coll is not None else None)
                if held is not None and held.get("return_id") == f"RET-HIST-{refund_id}":
                    stands_for = held.get("covered_by_ref") or ref
                    unfinished = held.get("credit_note_issued") is not True
                    heal = unfinished or (
                        not has_row if stands_for == ref
                        else ledger.find_one({"ref": stands_for}, {"_id": 1}) is None)
                    if unfinished and refund_id not in found_unfinished:
                        found_unfinished.add(refund_id)
                        summary["unfinished_claims_found"] += 1
                else:
                    heal = (has_row and held is None and returns_coll is not None
                            and db.get_collection(shopify_refund._REVIEW_COLLECTION).find_one(
                                {"shopify_refund_id": refund_id,
                                 "status": {"$nin": ["UNMATCHED", "unmatched"]}}, {"_id": 1}) is None)
            except Exception:  # noqa: BLE001
                return "skipped"  # cannot tell: reported failed, a later run heals it
            if not heal:
                return "duplicate"

        # Build return lines: ALL order lines for a whole-order full-refund reversal,
        # else the refund's own refund_line_items (reusing the live refund mapper).
        if refund.get("_reverse_whole_order"):
            return_lines = [
                ReturnLine(
                    order_item_id=str(it.get("item_id")) or None,
                    product_id=(
                        str(it.get("ims_product_id") or it.get("product_id") or "")
                        or None
                    ),
                    product_name=str(it.get("product_name") or ""),
                    sku=str(it.get("sku") or ""),
                    return_qty=float(it.get("quantity") or 1),
                    unit_price=0.0,
                    condition="GOOD",
                    restock=False,
                    reason="Shopify refund (historical import)",
                )
                for it in order_items
                if float(it.get("quantity") or 0) > 0
            ]
        else:
            try:
                return_lines = shopify_refund._build_return_lines(refund, order_doc)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "[SHOPIFY_INGEST] historical refund %s line-build failed: %s",
                    refund_id, exc,
                )
                return_lines = []

        if not return_lines:
            summary["unmapped_refunds"] += 1
            unmapped_real_ids.append(refund_id)
            logger.info(
                "[SHOPIFY_INGEST] historical refund %s on order %s not line-mappable "
                "-- credit note skipped (residual reported)",
                refund_id, order_doc.get("order_id"),
            )
            return "unmapped"

        try:
            priced = _priced_return_lines(return_lines, order_doc)
            gross = engine.returned_value(priced)
            gst_view = engine.gst_breakup_lines(priced)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[SHOPIFY_INGEST] historical refund %s pricing failed: %s", refund_id, exc
            )
            return "skipped"
        if gross <= 0:
            # Order lines carried no usable billed value -> nothing derivable;
            # count the residual (consistent with the unmappable branch above).
            # Appended to unmapped_real_ids so the whole-order fallback COVERS it
            # (stamped into returns -> a webhook redelivery dedupes instead of
            # double-crediting on top of the whole-order reversal).
            summary["unmapped_refunds"] += 1
            unmapped_real_ids.append(refund_id)
            return "unmapped"

        # AMOUNT RECONCILIATION against what Shopify ACTUALLY refunded (reuses the
        # live helper). The whole-order fallback carries the aggregate in
        # _actual_refunded_total; a per-refund entry is read from its own payload.
        if "_actual_refunded_total" in refund:
            actual = refund.get("_actual_refunded_total")
        else:
            actual = shopify_refund._shopify_refunded_amount(refund)
        billed_gross = gross
        reconciled = False
        clamped = False
        excess = 0.0
        if actual is not None and abs(actual - gross) > shopify_refund._AMOUNT_EPS:
            if actual <= 0:
                # Shopify shows NO money actually refunded (restock-without-refund
                # event) -> there is no output-tax reversal to book; report the
                # residual instead of fabricating a credit note. Appended to
                # unmapped_real_ids for the same covered-stamp reason as gross<=0.
                summary["unmapped_refunds"] += 1
                unmapped_real_ids.append(refund_id)
                logger.info(
                    "[SHOPIFY_INGEST] historical refund %s on order %s shows zero "
                    "refunded amount vs billed Rs %.2f -- credit note skipped "
                    "(residual reported)",
                    refund_id, order_doc.get("order_id"), gross,
                )
                return "unmapped"
            if actual > gross:
                # CLAMP AT BILLED GROSS: a credit note can never exceed the
                # original invoice value. Shopify refunded more than the lines
                # this refund maps to (a goodwill amount; shipping is billed and
                # mapped to its own line), so scaling UP would reverse output
                # tax that was never output. Post the FULL billed reversal and
                # surface the excess as an unreconciled residual for the
                # operator/accountant.
                excess = round(actual - gross, 2)
                reconciled = True
                clamped = True
                logger.warning(
                    "[SHOPIFY_INGEST] historical refund %s on order %s: Shopify "
                    "refunded Rs %.2f > billed Rs %.2f -- credit note CLAMPED at "
                    "the billed gross; excess Rs %.2f (no billed line to "
                    "reverse) left un-reversed",
                    refund_id, order_doc.get("order_id"), actual, gross, excess,
                )
            else:
                # Proportionally scale DOWN to the ACTUAL refunded amount (pure
                # arithmetic on the already-derived split -- never re-derive GST;
                # never silently over-post the billed gross).
                factor = actual / gross
                scaled_taxable = round(
                    float(gst_view.get("taxable") or 0.0) * factor, 2
                )
                gross = round(actual, 2)
                gst_view = dict(gst_view)
                gst_view["gross"] = gross
                gst_view["taxable"] = scaled_taxable
                gst_view["tax"] = round(gross - scaled_taxable, 2)
                reconciled = True
                logger.info(
                    "[SHOPIFY_INGEST] historical refund %s on order %s reconciled: "
                    "billed Rs %.2f -> actual Rs %.2f (credit note scaled)",
                    refund_id, order_doc.get("order_id"), billed_gross, gross,
                )

        cn_date = _refund_credit_note_date_iso(refund, payload)
        cn_tax = round(float(gst_view.get("tax") or 0.0), 2)
        entry = {
            # Insert-once: one ledger row per refund with or without the
            # uniq_hist_cn_ref index (PR #1423 review R2-A).
            "_id": _hist_cn_ledger_id(refund_id),
            "entry_id": str(uuid.uuid4()),
            "customer_id": customer_id,
            "type": "ISSUED",
            "amount": round(gross, 2),
            # delta 0: settled OUTSIDE IMS (money returned via Shopify long ago) ->
            # the CDNR row exists for the GST reversal but mints NO store credit.
            "delta": 0.0,
            "balance_after": None,
            "settlement": "EXTERNAL",
            "reason": (
                f"Shopify refund {refund_id} for order "
                f"{order_doc.get('order_id')} (historical import)"
            ),
            "ref": ref,
            # DEDICATED GSTN-legal CDNR note number (<=16 chars) -- the GSTR-1
            # CDNR builder prefers it; the long ref stays the idempotency key.
            "note_number": _hist_cn_note_number(refund_id),
            "store_id": billing_store,
            "created_by": "SYSTEM_SHOPIFY_HISTORY_IMPORT",
            "created_at": cn_date,
            "gross_refund": round(gross, 2),
            "net_refund": round(gross, 2),
            "taxable": round(float(gst_view.get("taxable") or 0.0), 2),
            "tax": cn_tax,
            "gst_rate": gst_view.get("gst_rate"),
            "shopify_refund_id": refund_id,
            "channel": "ONLINE",
            "historical": True,
        }
        # GSTR-1 CDNR head consistency (money-panel fix 3): the credit note must
        # reverse under the SAME CGST/SGST-vs-IGST head its parent invoice filed
        # under. Online parents persist `interstate` (stamped at ingest from the
        # delivery address); stamp it on the ledger row so the CDNR builder
        # prefers it over the customers.state heuristic. Bool-gated: a parent
        # without the flag keeps the legacy state-compare fallback.
        parent_interstate = order_doc.get("interstate")
        if isinstance(parent_interstate, bool):
            entry["interstate"] = parent_interstate
        if reconciled:
            entry["billed_gross"] = round(billed_gross, 2)
            entry["reconciliation"] = (
                "CLAMPED_AT_BILLED_GROSS" if clamped else "SCALED_TO_SHOPIFY_REFUNDED"
            )
            if clamped:
                # The amount Shopify refunded ON TOP of the refund's billed
                # lines -- deliberately NOT reversed (no output tax to reverse);
                # recorded for accountant reconciliation.
                entry["unreconciled_excess"] = excess
        # (1) THE claim, before anything is booked (PR #1423 review F-1423-G):
        # this import and a live refund door (the webhook in AUTO mode, the
        # accountant's Confirm) that both passed the "is it booked" read are
        # made one by the returns doc's unique refund id. A live door's claim
        # wins exactly as a webhook that arrived before the import does: it
        # books the refund, the import books nothing.
        claim = _claim_returns_doc(refund_id, gross, gst_view, cn_date)
        if claim == "theirs":
            logger.info(
                "[SHOPIFY_INGEST] historical refund %s is held by a live refund door "
                "-- it books it; the import books nothing", refund_id,
            )
            return "duplicate"
        if claim is None:
            logger.warning("[SHOPIFY_INGEST] historical refund %s could not be claimed -- nothing "
                           "booked, reported failed, the next import run books it", refund_id)
            return "skipped"

        # (2) The goods, (3) the ledger row, then (4) the claim stamped
        # finished LAST (decision D103(1)): a run cut off anywhere before
        # that leaves an unfinished claim the next run finishes -- each step
        # is insert-once or marked.
        # D45(b): a refund of goods lines for their full billed value brought
        # those goods back; one Shopify refunded LESS for (a partial or
        # goodwill amount) is money only, and so is a line Shopify did not
        # restock (no_restock: the customer kept it) and the whole-order note
        # (amount-only refunds: no line says goods came back).
        goods = [] if refund.get("_reverse_whole_order") or (reconciled and not clamped) else [
            {"order_item_id": ln.get("order_item_id"), "product_id": ln.get("product_id"),
             "return_qty": float(ln.get("return_qty") or 0), "unit_price": float(ln.get("unit_price") or 0)}
            for ln in priced if ln.get("product_id") and ln.get("restock") is not False]
        # D66: only the pieces booked back on their order lines (never one the
        # counter already took back). PR #1423 review D: the booking stays --
        # Shopify did take those pieces back -- and a note whose booking
        # cannot be read or recorded is reported failed, never booked: the
        # next run finishes it from the line's mark above. `goods_lines`: the
        # goods this note refunded (read by the P&L only, for the cost it gives
        # back -- decision D45(b), and by the returnable count,
        # returns._already_returned_qty, so the counter never takes the same
        # piece back again); kept off `items`, which the restock doors read.
        try:
            goods = _book_import_goods(db, order_doc, refund_id, goods) if goods else []
            if goods:
                returns_coll.update_one({"return_id": f"RET-HIST-{refund_id}"},
                                        {"$set": {"goods_lines": goods}})
        except Exception:  # noqa: BLE001
            logger.warning("[SHOPIFY_INGEST] historical refund %s goods not booked", refund_id,
                           exc_info=True)
            return "skipped"

        new_row = False
        if not has_row:
            try:
                ledger.insert_one(dict(entry))
                new_row = True
            except Exception as exc:  # noqa: BLE001
                if not shopify_refund._is_dup_key(exc):
                    logger.warning(
                        "[SHOPIFY_INGEST] historical credit note insert failed for %s: %s",
                        refund_id, exc,
                    )
                    return "skipped"
                # Another import run (the create branch against the
                # duplicate-path heal, or two heals) won the insert for this
                # refund (its own _id; the ref index too where it exists) --
                # a DUPLICATE, not a failure: never counted as cn_failed.
                logger.info(
                    "[SHOPIFY_INGEST] historical credit note for %s already "
                    "inserted by a concurrent run -- treated as duplicate",
                    refund_id,
                )
        # (4) The ledger row is stored (by this run, an earlier one or a
        # concurrent one): the claim is finished. A stamp that cannot be
        # written is reported failed -- the note is booked, its record still
        # reads unfinished, and the next run stamps it.
        if not _finish_claim(refund_id):
            _record_failed(refund)
        if not new_row:
            if heal:
                summary["healed"] = summary.get("healed", 0) + 1
            return "duplicate"

        summary["credit_notes"] += 1
        summary["gross"] = round(summary["gross"] + gross, 2)
        summary["tax"] = round(summary["tax"] + cn_tax, 2)
        return "booked"

    for refund in refunds:
        if not isinstance(refund, dict):
            continue
        status = _process(refund)
        if status == "skipped":
            # Pricing exception / ledger insert failure -- NOT a residual: the
            # booking is idempotent, so a re-run of the import heals it (the
            # duplicate ingest path re-invokes this function).
            _record_failed(refund)
        elif status == "duplicate":
            # Booked by a PRIOR run (or a concurrent racer). Tracked so the
            # whole-order fallback below never fires on a heal re-run and
            # stacks a whole-order CN on top of existing per-refund CNs.
            summary["duplicate_refunds"] += 1

    # TERMINALLY fully-refunded order whose refunds[] exist but NONE produced a
    # line-mapped credit note (all amount-only / unmappable -- Shopify's 'refund
    # custom amount' shape): fall through to the WHOLE-ORDER reversal (same
    # orderfull:<id> idempotency key as the missing-refunds[] branch), reconciled
    # against the TOTAL Shopify actually refunded. Without this the order stays
    # status=REFUNDED in GSTR-1 with the full sale as output tax and NO CDNR.
    # A whole-order note an EARLIER run booked covers every refund this run
    # still finds unmapped: that run's stamp of one of them did not land (a
    # crash between the stamps). Its stamped siblings read as duplicates, so
    # the heal-rerun guard below would leave the rest unstamped for good --
    # let the fallback through to finish them (it books nothing: the note
    # exists). An unreadable ledger is reported failed, never guessed.
    whole_booked = False
    if fin == "refunded" and unmapped_real_ids and summary["duplicate_refunds"]:
        try:
            whole_booked = ledger.find_one(
                {"ref": shopify_refund._hist_refund_ref(f"orderfull:{payload.get('id')}")},
                {"_id": 1}) is not None
        except Exception:  # noqa: BLE001
            _record_failed({"id": f"orderfull:{payload.get('id')}"})
    if (
        fin == "refunded"
        and summary["credit_notes"] == 0
        # HEAL-RERUN GUARD: any refund on this order ALREADY booked by a prior
        # run (or a concurrent racer) means that run's per-refund booking
        # decision and residual policy stand -- firing the fallback here would
        # stack a whole-order CN on top of the existing per-refund CN(s),
        # reversing more than the original invoice (GST-illegal).
        and (summary["duplicate_refunds"] == 0 or whole_booked)
        # FAILED-BOOKING GUARD (mirror of the heal-rerun guard above): a FAILED
        # per-refund booking (transient pricing/ledger error) is promised
        # heal-on-re-run -- the whole-order fallback must not pre-empt that in
        # the SAME run. Without this, run 1 books the whole-order CN at the
        # full actual total (which sums the failed refund too) and the run-2
        # heal then stacks the per-refund CN on top of it (reversal > invoice).
        and summary["cn_failed"] == 0
        and unmapped_real_ids
        and order_items
    ):
        actual_total = 0.0
        actual_found = False
        latest_dt: Optional[datetime] = None
        for r in refunds:
            if not isinstance(r, dict):
                continue
            amt = shopify_refund._shopify_refunded_amount(r)
            if amt is not None:
                actual_total += amt
                actual_found = True
            for raw in (r.get("processed_at"), r.get("created_at")):
                dt = _to_naive_utc(raw)
                if dt is not None:
                    if latest_dt is None or dt > latest_dt:
                        latest_dt = dt
                    break
        synthetic: Dict[str, Any] = {
            "id": f"orderfull:{payload.get('id')}",
            "_reverse_whole_order": True,
            "_actual_refunded_total": (
                round(actual_total, 2) if actual_found else None
            ),
        }
        if latest_dt is not None:
            # CDNR period = when the refund was ISSUED, not the sale date.
            synthetic["processed_at"] = latest_dt.isoformat()
        covered = list(unmapped_real_ids)
        cover_ref = shopify_refund._hist_refund_ref(f"orderfull:{payload.get('id')}")
        cn_date = _refund_credit_note_date_iso(synthetic, payload)
        # PR #1423 review F-1423-G: every refund the whole-order note stands
        # for is CLAIMED before the note is booked (the same claim as a
        # per-refund note), so a live refund door can never credit one of them
        # on top of it, and a future webhook redelivery dedupes. A claim with
        # no answer does not stop the note (decision D80(1): that refund is
        # reported failed and stamped by the next run).
        claims = {
            rid: _claim_returns_doc(rid, 0.0, {}, cn_date, covered_by=cover_ref)
            for rid in covered
        }
        theirs = [rid for rid in covered if claims[rid] == "theirs"]
        noted: Optional[bool] = whole_booked
        if theirs and not noted:
            try:
                noted = ledger.find_one({"ref": cover_ref}, {"_id": 1}) is not None
            except Exception:  # noqa: BLE001
                noted = None
        if not theirs or noted:
            fb_status = _process(synthetic)
            if fb_status == "unmapped":
                # Decision D103(2): the whole-order note cannot be priced
                # (order lines with no billed value, or Shopify shows no
                # money refunded) and never will be on this payload. The
                # claims taken for it are given up exactly as below: no
                # claim stands for a note that will never exist, and a live
                # door can still handle those refunds. Never while a
                # whole-order note IS stored (they stand for it).
                try:
                    noted = ledger.find_one({"ref": cover_ref}, {"_id": 1}) is not None
                except Exception:  # noqa: BLE001
                    noted = None
                if noted is False:
                    _give_up_claims([rid for rid in covered if claims[rid] in ("new", "mine")],
                                    cover_ref)
                else:
                    fb_status = "skipped" if noted is None else "duplicate"
        elif noted is None:
            fb_status = "skipped"  # cannot tell: reported failed, nothing booked
        else:
            # A live door holds one of these refunds and books it: the
            # whole-order note (the total of ALL of them) would reverse its
            # money a second time. Not booked -- exactly what a run after
            # that webhook does (the heal-rerun guard above) -- and the
            # claims taken for the others are given up: they stand for no
            # note, and would only keep a later webhook from booking them.
            fb_status = "theirs"
            _give_up_claims([rid for rid in covered if claims[rid] in ("new", "mine")], cover_ref)
            summary["duplicate_refunds"] += len(theirs)
            summary["unmapped_refunds"] = max(0, summary["unmapped_refunds"] - len(theirs))
        if fb_status == "skipped":
            _record_failed(synthetic)
        if fb_status in ("booked", "duplicate"):
            # 'booked': fresh whole-order reversal. 'duplicate': a PRIOR run
            # already booked the whole-order CN but a covered stamp of its had
            # not landed -- claimed above, so a stamp failure is HEALABLE on
            # re-run. Either way the covered refunds are netted by a
            # whole-order CN, so they are no longer an unreported residual.
            if fb_status == "booked":
                summary["whole_order_fallback"] = True
            summary["unmapped_refunds"] = max(
                0, summary["unmapped_refunds"] - len(covered)
            )
            for rid in covered:
                # The whole-order note is stored: the claims standing for it
                # are finished (decision D103(1)). Not claimed, or the stamp
                # not written: reported failed (never a run that reads
                # complete); the next import run stamps it. A live door's
                # claim is not this import's to finish.
                if claims[rid] == "theirs":
                    continue
                if claims[rid] is None or not _finish_claim(rid):
                    _record_failed({"id": rid})

    return summary


def _heal_historical_refund_credit_notes(
    db, payload: Dict[str, Any], existing: Optional[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """DUPLICATE-path self-heal for a HISTORICAL re-run: re-invoke the IDEMPOTENT
    credit-note synthesizer against the EXISTING order doc, so a partial failure
    on a prior apply run (order inserted, CN booking failed on a transient error)
    is repaired by simply re-running the import -- without this, the duplicate
    guard fires before the create-branch CN booking and the missing GST reversal
    is permanently unrecoverable.

    ONLY heals orders THIS import created (import_source=shopify_order_history):
    refunds against a genuinely-live webhook-created order belong to the
    shopify_refund accountant-review path and must NEVER be auto-posted here
    (a queued PENDING review + a historical auto-post would double-reverse).
    Already-booked refunds return 'duplicate' inside the synthesizer, so a
    healthy re-run books nothing. Fail-soft -> None."""
    if not isinstance(existing, dict):
        return None
    if existing.get("import_source") != "shopify_order_history":
        return None
    try:
        return _book_historical_refund_credit_notes(db, payload, existing)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "[SHOPIFY_INGEST] duplicate-path credit-note heal failed soft: %s", exc
        )
        return None


def ingest_shopify_order(
    db,
    payload: Dict[str, Any],
    webhook_id: Optional[str] = None,
    topic: Optional[str] = None,
    historical: bool = False,
) -> Dict[str, Any]:
    """Idempotently turn a Shopify `orders/create` payload into an IMS order +
    GST tax invoice. PURE of network I/O; operates only on the payload.

    `historical=True` (default False) replays a SETTLED back-catalogue order for
    finance/GST visibility: it reuses every bit of the line/GST math below but
    skips ALL live side effects (Rx hold, stock decrement, oversell write-back,
    task creation) and mints NO fresh per-FY invoice serial, landing the order in
    a terminal status with its real Shopify date. See the section header above.

    Returns a structured result dict (never raises on the normal paths):
      {"status": "created"|"duplicate"|"replayed"|"simulated"|"ignored"|"error",
       "order_id": <ims order id or None>,
       "invoice_number": <serial or None>,
       "shopify_order_id": <str>,
       "interstate": <bool>, "place_of_supply": <code>}

    Fail-soft: DB absent -> "simulated"; an empty / non-order payload ->
    "ignored". Both the Shopify-order-id guard and the webhook-id guard ensure a
    replay yields exactly ONE order + ONE invoice.
    """
    payload = payload if isinstance(payload, dict) else {}

    # Only ingest the order-create topic. Other Shopify topics (products/update,
    # etc.) are handled elsewhere / ignored here.
    if topic and str(topic).strip().lower() not in ("orders/create", "orders/paid"):
        return {"status": "ignored", "reason": f"topic:{topic}"}

    # Shape guard -- the SAME classifier the mapper uses, so a payload the
    # mapper refuses can never be booked here by a caller that bypasses it
    # (e.g. scripts/import_shopify_order_history.py).
    refusal = order_payload_refusal(payload, booking=bool(payload.get("line_items")))
    if refusal:
        logger.warning(
            "[SHOPIFY_INGEST] refusing to book a non-order payload: reason=%s "
            "id=%s parent_order_id=%s",
            refusal,
            payload.get("id"),
            payload.get("order_id"),
        )
        return {"status": "ignored", "reason": refusal}

    # NOTE: the old `or payload.get("order_id")` fallback is GONE, deliberately.
    # A top-level order_id means this is a CHILD resource, which the guard above
    # now refuses outright -- so falling back to it could only ever have booked
    # a phantom order under a refund/fulfillment id.
    shopify_order_id = str(payload.get("id") or "").strip()
    if not shopify_order_id or not (payload.get("line_items")):
        return {"status": "ignored", "reason": "no_order_id_or_line_items"}

    # No DB -> SIMULATE (compute the result shape but persist nothing). Keeps the
    # caller's contract identical whether or not Mongo is reachable.
    if db is None:
        return {
            "status": "simulated",
            "order_id": None,
            "invoice_number": None,
            "shopify_order_id": shopify_order_id,
        }

    try:
        orders_coll = db.get_collection("orders")
    except Exception as exc:  # noqa: BLE001
        logger.warning("[SHOPIFY_INGEST] orders collection unavailable: %s", exc)
        return {"status": "simulated", "shopify_order_id": shopify_order_id}
    if orders_coll is None:
        return {"status": "simulated", "shopify_order_id": shopify_order_id}

    # --- Layer 2: webhook-id replay guard (cheap, best-effort) --------------
    # SF03: "seen" is not "booked". The id is recorded BEFORE the build, so a
    # delivery that stopped between the two (a crash in the line mapping, the
    # invoice serial, the insert) left a seen id and NO order -- answering
    # "replayed" there marked the retry done with nothing booked. Replayed only
    # when the order exists; otherwise fall through to the order-id guard and
    # the build (that guard + the unique index + the inbox lease keep it one).
    if _webhook_already_seen(db, webhook_id):
        existing = None
        try:
            existing = orders_coll.find_one({"shopify_order_id": shopify_order_id})
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "error": f"replay lookup failed: {exc}",
                    "shopify_order_id": shopify_order_id}
        if existing:
            return {
                "status": "replayed",
                "order_id": existing.get("order_id"),
                "invoice_number": existing.get("invoice_number"),
                "shopify_order_id": shopify_order_id,
                "store_id": existing.get("store_id"),
                **_booking_unsettled(db, existing, historical),
            }

    # --- Layer 1: Shopify-order-id guard (hard backstop) --------------------
    try:
        existing = orders_coll.find_one({"shopify_order_id": shopify_order_id})
    except Exception as exc:  # noqa: BLE001
        # Decision D104(1): a dedupe read that fails is NO answer -- never
        # "not booked yet", which would build and insert a second order for
        # one Shopify order wherever the unique index is missing. The order
        # is reported failed: the import's next run (the inbox retry, on the
        # live path) books it or finds it.
        logger.warning("[SHOPIFY_INGEST] dedupe lookup failed -- order %s not booked this "
                       "time: %s", shopify_order_id, exc)
        return {"status": "error", "error": f"dedupe lookup failed: {exc}",
                "shopify_order_id": shopify_order_id}
    if existing:
        result = {
            "status": "duplicate",
            "order_id": existing.get("order_id"),
            "invoice_number": existing.get("invoice_number"),
            "shopify_order_id": shopify_order_id,
            "store_id": existing.get("store_id"),
            **_booking_unsettled(db, existing, historical),
        }
        if historical:
            # SELF-HEAL: a prior apply run may have inserted the order but
            # failed the (fail-soft) credit-note booking -- re-invoke the
            # IDEMPOTENT synthesizer so a re-run repairs the missing GST
            # reversal instead of it being permanently unrecoverable.
            refund_cn = _heal_historical_refund_credit_notes(db, payload, existing)
            if refund_cn is not None:
                result["refund_credit_notes"] = refund_cn
        return result

    # Decision D104(2): the order-history import never inserts an order on
    # the strength of a fail-soft index. uniq_shopify_order_id is what makes
    # two runs that both read "not booked" store ONE order; if it is missing
    # and cannot be built, or cannot be confirmed, nothing is inserted and
    # the order is reported failed with the reason (the D82 rule: a missing
    # index must never be able to double revenue and output GST).
    if historical:
        try:
            ensure_shopify_order_index(db, strict=True)
        except Exception as exc:  # noqa: BLE001
            logger.error("[SHOPIFY_INGEST] %s -- historical order %s not booked: %s",
                         ORDER_INDEX_UNCONFIRMED, shopify_order_id, exc)
            return {"status": "error", "reason": "order_index_unconfirmed",
                    "error": f"{ORDER_INDEX_UNCONFIRMED}: {exc}",
                    "shopify_order_id": shopify_order_id}

    # --- Build the IMS order ------------------------------------------------
    product_repo = None
    try:
        from ..dependencies import get_product_repository

        product_repo = get_product_repository()
    except Exception:  # noqa: BLE001
        product_repo = None

    items = _map_line_items(payload, product_repo)
    if not items:
        return {"status": "ignored", "reason": "no_mappable_line_items"}
    items, total_discount = _with_shipping(payload, items)

    taxable = round(sum(_f(i.get("taxable_value")) for i in items), 2)
    tax = round(sum(_f(i.get("tax_amount")) for i in items), 2)
    grand_total = round(taxable + tax, 2)
    subtotal = round(sum(_f(i.get("item_total")) for i in items), 2)

    # THE SELLER (multi-location PR 5, owner Q1): a live online order is billed
    # by the SHOP THAT SHIPS IT -- the order's store_id is the shipping shop
    # online_fulfillment_route.route_order picks (Shopify's assigned location,
    # or the shop IMS moves the order to when that one is short). Everything
    # downstream reads order.store_id: the GST split below (seller GSTIN +
    # state -> CGST+SGST vs IGST), the per-(shop, FY) invoice series, the
    # printed legal entity (print_identity) and credit notes -- so no second
    # GSTIN picker exists. The stockless online bucket bills only a HISTORICAL
    # import (units shipped long ago) or an order no shop could be found for
    # (route reason NONE: nothing claimed, held under SELLER_UNKNOWN).
    route: Optional[Dict[str, Any]] = None
    if not historical:
        try:
            from .online_fulfillment_route import route_order

            route = route_order(db, items, payload.get("_ims_routing"))
        except Exception as exc:  # noqa: BLE001 -- never lose the paid sale
            logger.error("[SHOPIFY_INGEST] fulfilment routing failed: %s", exc)
            route = {
                "store_id": None,
                "reason": "NONE",
                "fulfillment_order_ids": None,
                "moves": [],
                "problems": [
                    {"code": "ROUTING_UNREAD", "message": f"Routing failed: {exc}"}
                ],
            }
    store_id = (route or {}).get("store_id") or _online_store_id(payload)

    # Place-of-supply split (IGST vs CGST+SGST) reusing the SAME offline logic.
    store_doc: Optional[Dict[str, Any]] = None
    store_repo = None
    try:
        from ..dependencies import get_store_repository

        store_repo = get_store_repository()
        if store_repo is not None:
            store_doc = store_repo.find_by_id(store_id)
    except Exception:  # noqa: BLE001
        store_doc = None
    # An order whose seller cannot issue its tax invoice (no shop named; a
    # shipping or split-leg shop without its own state's GSTIN; a Shopify
    # split across GSTINs) HOLDS the order: goods must not leave before their
    # invoice can be issued. online_fulfillment_route.seller_problem is THE
    # check -- the invoice door, the challan, the e-invoice and GSTR-1 refuse
    # on the same one. It owns the stock-hold reason; route["hold_reason"]
    # stays the pending-move text a move lifts, so a move never releases it.
    seller_hold: Optional[str] = None
    if route is not None:
        from .online_fulfillment_route import seller_problem

        bad_seller = seller_problem(
            {"store_id": store_id, "fulfillment_route": route},
            store_doc,
            getattr(store_repo, "find_by_id", lambda _sid: None),
            cause_only=True,  # the booking DECIDES the hold
        )
        if bad_seller:
            route["problems"].append(bad_seller)
            seller_hold = bad_seller["message"]

    cust = payload.get("customer") if isinstance(payload.get("customer"), dict) else {}
    gst_buyer = _gst_buyer(payload)
    seller_gst = _seller_gst_fields(items, store_doc, gst_buyer)

    customer_name = ""
    if cust:
        customer_name = (
            " ".join(
                str(p) for p in (cust.get("first_name"), cust.get("last_name")) if p
            ).strip()
            or cust.get("email")
            or ""
        )
    customer_name = (
        customer_name
        or payload.get("email")
        or payload.get("contact_email")
        or "Online Customer"
    )

    # --- Clinical compliance: FLAG & HOLD spectacle-lens lines missing a valid Rx
    # A paid online sale is NEVER refused, but a prescription-lens line with no
    # valid customer-matching non-expired Rx (or an out-of-range power) is flagged
    # + held + a follow-up task raised so the store collects the Rx before
    # dispensing. Contacts / frames / sunglasses are EXEMPT. Fail-soft: any error
    # leaves the order un-held rather than blocking the booked sale.
    rx_eval: Dict[str, Any] = {"rx_pending": False, "reasons": [], "lines": [], "detail": ""}
    # HISTORICAL import: a years-old, already-dispensed order is NEVER Rx-held, so
    # the flag-and-hold evaluation (and its follow-up task, below) is skipped whole.
    if not historical:
        try:
            from .online_rx_hold import evaluate_rx_hold

            # Prefer a pre-resolved IMS customer id (stamped by online_order_mapper)
            # so the Rx match uses the IMS customer's prescriptions; fall back to the
            # raw Shopify customer id (won't match IMS Rx -> safely over-holds).
            # NB: use the `cust` local (an empty dict for a GUEST checkout where
            # payload["customer"] is None), NOT payload.get("customer", {}) -- the
            # default only applies when the KEY is absent, so a present-but-None
            # customer would make `.get("id")` raise NoneType and (fail-soft) skip
            # the whole order. A guest resolves rx_customer_id to None -> the Rx
            # match simply finds nothing (flag-and-hold policy), never crashes.
            rx_customer_id = (
                str(payload.get("_ims_customer_id") or "").strip()
                or str(cust.get("id") or "")
                or None
            )
            rx_eval = evaluate_rx_hold(db, items, rx_customer_id)
        except Exception as exc:  # noqa: BLE001 - compliance check must never block a sale
            logger.warning("[SHOPIFY_INGEST] rx hold evaluation skipped: %s", exc)

    # Order timestamp: the live path stamps NOW; a HISTORICAL import preserves the
    # real Shopify order date so the sale lands in its true accounting period.
    #
    # Persist created_at / updated_at / invoice_date as NAIVE-UTC BSON DATETIMES,
    # never ISO strings. Every date-windowed finance/GST query bounds created_at
    # with naive-UTC datetimes (finance._parse_range_dt / _apply_created_at_range,
    # reports.ist_day_start_utc); MongoDB type-bracketing means a Date-typed
    # $gte/$lt range NEVER matches a STRING field, so a string-dated order is
    # silently invisible to GSTR-1/3B, the GST cross-check, GST reconciliation, P&L
    # and cash-flow -- the exact reason the online back-catalogue (and the live
    # online orders) failed to appear. Storing a datetime makes online orders
    # type-consistent with the offline POS (BaseRepository._add_timestamps also
    # stamps a naive datetime). Applies to BOTH the live webhook and the import.
    now = _order_datetime(payload) if historical else datetime.now(timezone.utc)
    now = now.astimezone(timezone.utc).replace(tzinfo=None)
    order_id = str(uuid.uuid4())

    # Allocate the GST invoice number (SHOPCODE/FYFY/NNNNN, consecutive per shop
    # + FY) the same way POS does -- via the order repository's one mint. A
    # refused mint (InvoiceNumberError: no shop code, DB-less) books the order
    # with invoice_number None and a warning; the invoice door mints it later.
    #
    # HISTORICAL import: NO serial is minted. A back-dated order must never consume
    # the CURRENT financial year's consecutive invoice sequence (CGST Rule 46(b)) --
    # that would corrupt the live serial run. invoice_number stays None; GST
    # reconciliation falls back to order_number and flags has_invoice_number=False.
    invoice_number: Optional[str] = None
    # An order FIRST seen already cancelled and never fulfilled (the create
    # webhook was missed; online_order_mapper books it from orders/cancelled)
    # was never a sale: it must not take a live invoice serial -- a cancelled
    # serial is a hole in the GST run that has to be explained.
    never_sold = bool(payload.get("cancelled_at")) and not (
        payload.get("fulfillment_status") or payload.get("fulfillments")
    )
    # A Shopify TEST order (owner ruling 27, 2026-11-03: Shopify's own `test`
    # flag -- a bogus / test-gateway checkout) is booked for visibility only:
    # no invoice serial, status TEST (real_sale: never a sale, never on a GST
    # return), no payment row, no stock claim, no tasks. Past test orders are
    # left as they are.
    test_order = not historical and str(payload.get("test")).strip().lower() == "true"
    if not historical and not never_sold and not test_order:
        try:
            from ..dependencies import get_order_repository

            order_repo = get_order_repository()
            if order_repo is not None:
                try:
                    order_repo.ensure_invoice_index()
                except Exception:  # noqa: BLE001
                    pass
                invoice_number = order_repo.next_invoice_number(store_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[SHOPIFY_INGEST] invoice number alloc failed: %s", exc)
            invoice_number = None

    # Payment truth for the LIVE path (OS-007). A HISTORICAL import overlays its
    # own settled fields below (_historical_overrides), unaffected by these.
    pay_fields = _live_payment_fields(payload, grand_total)

    order_doc = {
        "order_id": order_id,
        "_id": order_id,
        "order_number": f"ONL-{shopify_order_id}",
        # CHANNEL tag: finance/P&L counts this once + distinguishes online.
        "channel": "ONLINE",
        "source": "shopify",
        "shopify_order_id": shopify_order_id,
        "shopify_order_name": payload.get("name"),  # e.g. "#1001"
        "store_id": store_id,
        # GUEST-SAFE: `cust` is {} when payload["customer"] is None (a Shopify
        # guest checkout). payload.get("customer", {}) would return that None and
        # crash on .get("id"), skipping the whole paid order. A guest books with
        # customer_id=None.
        "customer_id": str(cust.get("id") or "") or None,
        # What online_order_mapper resolved (canonical customer_id, guest and
        # link-failed marks): written WITH the order, so no later failure can
        # leave a booked order with the raw Shopify id and no flag.
        **(payload.get("_ims_customer_link") or {}),
        "customer_name": customer_name,
        "customer_phone": (cust.get("phone") if cust else "")
        or payload.get("phone")
        or "",
        "items": items,
        "subtotal": subtotal,
        "tax_rate": (max((i.get("gst_rate") or 0.0) for i in items) if items else 0.0),
        "tax_amount": tax,
        "total_discount": total_discount,
        "grand_total": grand_total,
        "shipping_charge": round(
            sum(_f(i.get("item_total")) for i in items if i.get("item_type") == "SHIPPING"), 2
        ),
        # Website 1: the delivery address from checkout, and THE check that
        # this invoice is what Shopify charged (MISMATCH -> admin task below).
        "shipping_address": _shipping_address(payload),
        "shopify_totals_check": _totals_check(payload, grand_total, historical=historical),
        # Online prices are GST-inclusive (Shopify shows the all-in price paid).
        "pricing_model": "inclusive",
        # Shopify confirmation is the RECEIPT; the IMS invoice is the tax doc.
        "invoice_number": invoice_number,
        "invoice_date": now,
        # OS-007: amount_paid / balance_due / payment_status derived from the
        # payload's financial_status via the mapper's canonical vocabulary +
        # total_outstanding -- a partially_paid order books the actually
        # collected amount (never amount_paid == balance_due == grand_total).
        **pay_fields,
        "status": "CONFIRMED",
        # CLINICAL FLAG & HOLD: a prescription-lens line without a valid Rx (or an
        # out-of-range power) marks the order rx_pending + fulfillment_hold so it
        # is NOT auto-dispensed. The invoice / payment are unaffected (paid sale).
        "rx_pending": rx_eval.get("rx_pending", False),
        "rx_hold_reasons": rx_eval.get("reasons", []),
        "rx_hold_reason": rx_eval.get("detail", ""),
        # ROUTE HOLD (multi-location PR 5): a pending fulfillment-order move,
        # or one left at another shop, holds the order from dispatch too --
        # under the stock hold's own reason field (orders.order_hold_kinds).
        "fulfillment_hold": bool(
            rx_eval.get("rx_pending", False)
            or seller_hold
            or (route or {}).get("hold_reason")
        ),
        **(
            {"stock_hold_reason": seller_hold or route["hold_reason"]}
            if seller_hold or (route or {}).get("hold_reason")
            else {}
        ),
        # place_of_supply(+_assumed), and interstate / tax_summary / tax_totals
        # ONLY on a successful split (see _seller_gst_fields): a failed split
        # omits them so the heuristic fallback is not frozen out by a
        # definitive interstate=False.
        **seller_gst,
        # What that split read of the buyer, for the check that a lifted
        # seller hold leaves these tax heads standing (seller_change).
        **({"gst_buyer": gst_buyer} if route is not None else {}),
        # Multi-location PR 5: which shop ships (and so bills) this order, how
        # it was chosen, the Shopify fulfillment orders it may fulfil, planned
        # moves and every problem (each also tasked). Absent on a historical
        # import.
        **({"fulfillment_route": route} if route is not None else {}),
        # OS-030: one synthesized SETTLED gateway payment row for the money
        # Shopify already collected, so tender breakdowns / payments_collected
        # reconcile with the online channel. Nothing collected yet -> [].
        "payments": (
            [_synth_gateway_payment(pay_fields["amount_paid"], shopify_order_id, now)]
            if pay_fields["amount_paid"] > 0
            else []
        ),
        "created_at": now,
        "updated_at": now,
        # The mapper's order watermark (_shopify_payload_stale): this doc was
        # built from this body, so an OLDER one (a late-retried orders/create,
        # partially_paid) is stale and never rewinds the money it booked.
        "shopify_updated_at": _to_naive_utc(payload.get("updated_at")),
    }

    # HISTORICAL import: overlay the terminal status + settled payment + traceability
    # markers on the shared create shape (the real order dates are already preserved
    # via `now`; the tax lines / GST split above are reused untouched).
    if historical:
        order_doc.update(_historical_overrides(payload, grand_total))
    if test_order:
        order_doc.update({"status": "TEST", "is_test": True, "payments": [],
                          "fulfillment_hold": True})

    try:
        orders_coll.insert_one(dict(order_doc))
    except Exception as exc:  # noqa: BLE001
        msg = str(exc).lower()
        # A concurrent ingest of the same Shopify order tripped a unique index
        # -> treat as a duplicate (idempotent), not an error.
        if "duplicate key" in msg or "e11000" in msg:
            existing = None
            try:
                existing = orders_coll.find_one({"shopify_order_id": shopify_order_id})
            except Exception as read_exc:  # noqa: BLE001
                # Decision D104(1): the winner's order cannot be read -- no
                # answer, never a "duplicate" naming an order id that was
                # never stored (and, on an import, a refund heal skipped
                # without a word). Reported failed; the next run finds it.
                return {"status": "error",
                        "error": f"order exists but could not be read back: {read_exc}",
                        "shopify_order_id": shopify_order_id}
            result = {
                "status": "duplicate",
                "order_id": (existing or {}).get("order_id", order_id),
                "invoice_number": (existing or {}).get(
                    "invoice_number", invoice_number
                ),
                "shopify_order_id": shopify_order_id,
                "store_id": (existing or {}).get("store_id"),
            }
            if historical:
                # SELF-HEAL (see the Layer-1 duplicate guard): re-invoke the
                # idempotent CN synthesizer for the racing winner's order doc.
                refund_cn = _heal_historical_refund_credit_notes(
                    db, payload, existing
                )
                if refund_cn is not None:
                    result["refund_credit_notes"] = refund_cn
            return result
        logger.error("[SHOPIFY_INGEST] order insert failed: %s", exc)
        return {
            "status": "error",
            "error": str(exc),
            "shopify_order_id": shopify_order_id,
        }

    logger.info(
        "[SHOPIFY_INGEST] online order ingested shopify_id=%s ims_order=%s "
        "invoice=%s interstate=%s",
        shopify_order_id,
        order_id,
        invoice_number,
        order_doc.get("interstate"),
    )

    # HISTORICAL import: a settled back-catalogue order has NO live side effects --
    # the units shipped long ago. Skip the Rx-hold task, the stock decrement, the
    # oversell write-back, and the fallback ship tasks entirely. The ONE bit of
    # bookkeeping a settled historical order still needs is the GST reversal for any
    # refund it carries -- synthesized as a credit note (CDNR) so a refunded sale
    # nets in GSTR-1 instead of counting as full output tax. Then return so nothing
    # downstream (loyalty / messaging / inventory) is ever touched.
    if historical:
        refund_cn = _book_historical_refund_credit_notes(db, payload, order_doc)
        return {
            "status": "created",
            "order_id": order_id,
            "invoice_number": None,
            "shopify_order_id": shopify_order_id,
            "interstate": order_doc.get("interstate"),
            "place_of_supply": order_doc["place_of_supply"],
            "grand_total": grand_total,
            "rx_pending": False,
            "historical": True,
            "refund_credit_notes": refund_cn,
        }

    if test_order:
        return {
            "status": "created",
            "order_id": order_id,
            "invoice_number": None,
            "shopify_order_id": shopify_order_id,
            "store_id": store_id,
            "interstate": order_doc.get("interstate"),
            "place_of_supply": order_doc["place_of_supply"],
            "grand_total": grand_total,
            "rx_pending": False,
            "is_test": True,
        }

    _raise_total_mismatch_task(db, order_doc)

    # CLINICAL FLAG & HOLD follow-up task. Raised ONLY on a fresh create (the
    # duplicate / replay guards above return before this point), so re-ingesting
    # the same Shopify order never raises a second task. Idempotent at the task
    # layer too (guards on order_id + task_type). Fail-soft.
    if rx_eval.get("rx_pending"):
        try:
            from .online_rx_hold import raise_rx_hold_task

            raise_rx_hold_task(
                db,
                order_id=order_id,
                order_ref=order_doc.get("order_number") or shopify_order_id,
                store_id=store_id,
                channel="shopify",
                evaluation=rx_eval,
            )
        except Exception as exc:  # noqa: BLE001 - task is a side-channel, fail-soft
            logger.warning(
                "[SHOPIFY_INGEST] rx hold task skipped for %s: %s", order_id, exc
            )

    # ONLINE-SALE STOCK DECREMENT (oversell fix). An online order previously
    # booked the GST invoice but NEVER reduced physical stock -> a walk-in and an
    # online buyer could sell the SAME serialized unit. Now we (1) FIFO-claim the
    # sold serialized units at the SHIPPING SHOP -- the billing store_id above,
    # chosen by online_fulfillment_route.route_order (reusing the POS
    # _mark_units_sold atomic-claim path), then (2) push the reduced available
    # qty to Shopify so the online listing can't oversell either. BOTH fail-soft:
    # Shopify already took payment, so a stock-side error must NEVER raise out of
    # ingestion -- the invoice is booked regardless and the reconcile sweep
    # (online_sync_health) catches any miss. Units are claimed ONLY at a shop
    # route_order named (_claim_online_units): with none (route NONE) nothing
    # is claimed -- never at the bill store, which then comes from the
    # mapper's bucket picker -- and SELLER_UNKNOWN holds the order.
    fulfillment_store = (route or {}).get("store_id")
    breakdown, fulfilled_stores = _claim_online_units(
        db, order_id, order_doc.get("order_number") or shopify_order_id, items, route or {}
    )
    # The claim is SETTLED: its record -- even an empty one -- is what
    # online_fulfillment_route.move_fulfillment_orders waits for before it
    # judges a planned move (a duplicate delivery can reach it mid-claim).
    try:
        orders_coll.update_one(
            {"order_id": order_id},
            {"$set": {"fulfillment_breakdown": breakdown, "fulfillment_stores": fulfilled_stores}},
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[SHOPIFY_INGEST] breakdown persist skipped for %s: %s", order_id, exc)
    if route is not None:
        from .online_fulfillment_route import raise_problem_tasks

        raise_problem_tasks(db, order_doc)
    try:
        from .online_stock_writeback import writeback_after_sale

        # ONE write-back for the whole order: quantities are per shop by
        # construction (the shipping shop's own location goes down); the
        # store rides along purely as logging context. With a fulfillment-
        # order move pending, online_fulfillment_route.move_fulfillment_orders
        # writes back AFTER the move instead (absolute per-location numbers
        # written before a move go stale the moment it lands).
        if not any(m.get("status") == "PLANNED" for m in (route or {}).get("moves") or []):
            writeback_after_sale(db, items, fulfillment_store)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "[SHOPIFY_INGEST] online stock writeback skipped for %s: %s",
            order_id,
            exc,
        )

    return {
        "status": "created",
        "order_id": order_id,
        "invoice_number": invoice_number,
        "shopify_order_id": shopify_order_id,
        # The shop that ships and bills it (the order's own store_id), so no
        # caller reports the online bucket for a routed order.
        "store_id": store_id,
        "interstate": order_doc.get("interstate"),
        "place_of_supply": order_doc["place_of_supply"],
        "grand_total": grand_total,
        "rx_pending": order_doc["rx_pending"],
    }


ORDER_INDEX_UNCONFIRMED = (
    "The unique index uniq_shopify_order_id on orders is missing and could not be "
    "built, or could not be confirmed, so the order-history import books no order "
    "(two runs could store one Shopify order twice)"
)


def ensure_shopify_order_index(db, strict: bool = False) -> None:
    """Best-effort UNIQUE partial index on `orders.shopify_order_id` so a
    double-create is physically impossible even under a race. Idempotent;
    never raises -- unless ``strict`` (the order-history import, decision
    D104(2)): an index that cannot be built or confirmed RAISES, and the
    import inserts nothing. Only indexes docs that actually carry the field
    (legacy / offline orders without it are unaffected)."""
    if db is None:
        if strict:
            raise RuntimeError("no database")
        return
    try:
        coll = db.get_collection("orders")
        if coll is None:
            if strict:
                raise RuntimeError("no orders collection")
            return
        coll.create_index(
            "shopify_order_id",
            unique=True,
            partialFilterExpression={"shopify_order_id": {"$type": "string"}},
            name="uniq_shopify_order_id",
        )
    except Exception:  # noqa: BLE001
        if strict:
            raise
        logger.debug("shopify_order_id index create skipped", exc_info=True)
