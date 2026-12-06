// ============================================================================
// IMS 2.0 - THE order body the till sends (pure: no store, no network)
// ============================================================================
// The sale, "Ask a manager to approve" and the quote all build from here, and
// THE bill fingerprint is derived from the very body the sale sends -- so
// "is this the same bill?" (the bill key, the approval check, a held bill's
// key) can never be answered from a second, drifting copy.

import { canonicalCategory } from '../../utils/categoryNormalize';

export function mapCategory(cat: string): string {
  // item_type vocabulary for the order payload (drives backend GST item_type-
  // wins). Canonicalise the input first so EVERY category spelling (short code,
  // plural, canonical) resolves; outputs are unchanged from the legacy map.
  const canonical = canonicalCategory(cat);
  const map: Record<string, string> = {
    FRAME: 'FRAME', SUNGLASS: 'SUNGLASS', OPTICAL_LENS: 'LENS',
    CONTACT_LENS: 'CONTACT_LENS', COLORED_CONTACT_LENS: 'CONTACT_LENS',
    ACCESSORIES: 'ACCESSORY', WATCH: 'WATCH', SMARTWATCH: 'SMARTWATCH', SERVICES: 'SERVICE',
  };
  return map[canonical] || canonical || cat;
}

/** The cart lines a workshop job is built from. ONE predicate: the job
 *  creator (submitOrder), BillingSurface's sale_type derivation and the line
 *  Rx below all read it, so "does this sale need the lab" can never be
 *  answered two ways. */
export function workshopItemsOf(cart: any[]): { frameItem?: any; lensItem?: any } {
  const items = cart || [];
  return {
    frameItem: items.find((i: any) =>
      ['FRAME', 'SUNGLASS'].includes(canonicalCategory(i.category)),
    ),
    lensItem: items.find(
      (i: any) => canonicalCategory(i.category) === 'OPTICAL_LENS' || !!i.lens_details,
    ),
  };
}

/** THE order lines the till sends -- to create the order AND to price it, so
 *  the quote is always for exactly the lines the order will carry.
 *  `rxId` is the bill's prescription. It rides on ONE line: the frame the
 *  workshop job is built from (workshopItemsOf), and only on a
 *  'prescription_order' -- so a frame-only Rx sale stores the Rx the lab fits
 *  to, while a quick sale (the General Counter, a Billing take-away) never
 *  stores a frame/sunglass as fitted from an Rx left in the shared store
 *  (the server's _order_needs_fitting would send it to the lab). Line Rx never
 *  changes the price, so a quote priced before the press sets sale_type is
 *  still the bill's price. Only lens lines set linked_prescription_id
 *  (LensDetailsModal). */
export function orderLinesOf(cart: any[], rxId?: string | null, orderType?: string | null) {
  const rxFrame = rxId && orderType === 'prescription_order' ? workshopItemsOf(cart).frameItem : undefined;
  return (cart || []).map((item: any) => ({
    item_type: mapCategory(item.category),
    product_id: item.product_id,
    stock_id: item.stock_id,
    product_name: item.name,
    sku: item.sku,
    brand: item.brand,
    subbrand: item.subbrand,
    category: item.category,
    quantity: item.quantity,
    unit_price: item.unit_price,
    discount_percent: item.discount_percent,
    discount_reason: item.discount_reason || undefined,
    prescription_id: item.linked_prescription_id || (rxFrame && item === rxFrame ? rxId : undefined),
    lens_details: item.lens_details,
    item_note: item.item_note || undefined,
  }));
}

/** THE order body the till sends -- for the sale, and for "Ask a manager to
    approve" (the same bill, so the server prices exactly what will be sold).
    WHO approved a discount is the server's decision: no approver name is
    ever sent from here (owner 2026-10-18). */
export function orderPayloadOf(store: any, discountApprovalId?: string | null) {
  return {
    customer_id: store.customer?.id,
    // BILL-TO-MEMBER P1: send the selected member so the order bills to a
    // member, not the bare account. Omitted for walk-ins (the backend
    // synthesizes a Primary for the synthetic account).
    patient_id: store.patient?.id || undefined,
    store_id: store.store_id,
    // The store the bill was made at: the server refuses a press in another
    // store's session (money review 25).
    bill_store_id: store.bill_store_id || undefined,
    order_type: store.sale_type,
    salesperson_id: store.salesperson_id,
    salesperson_name: store.salesperson_name,
    items: orderLinesOf(store.cart, store.prescription?.id, store.sale_type),
    notes: store.cart_note || undefined,
    // Phase 6.7 — pass delivery + cart-discount fields through to backend
    delivery_date: store.delivery_date || undefined,
    delivery_time_slot: store.delivery_time_slot || undefined,
    delivery_priority: store.delivery_priority || 'NORMAL',
    cart_discount_percent: store.cart_discount_percent || 0,
    cart_discount_amount: store.cart_discount_amount || 0,
    cart_discount_reason: store.cart_discount_reason || undefined,
    // Over the seller's limit the sale carries a manager-approved request id
    // for exactly this bill.
    discount_approval_id: discountApprovalId || undefined,
  };
}

/** THE bill fingerprint: the order body the sale sends, minus the manager's
    approval id (asking a manager does not make it another bill) and minus the
    sale type (worked out again at each press from the Rx). The member stays:
    another family member's identical bill is another sale (money review 17).
    A reload keeps the bill's key because the saved draft keeps the customer,
    member and Rx while an unconfirmed press of it is pending (posStore). */
export function billFingerprint(store: any): string {
  const { order_type: _saleType, ...body } = orderPayloadOf(store);
  return JSON.stringify(body);
}
