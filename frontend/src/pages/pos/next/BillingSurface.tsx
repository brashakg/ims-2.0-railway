// ============================================================================
// IMS 2.0 - POS one-surface billing (Wave 4, owner-locked mockup)
// ============================================================================
// The new register: EVERYTHING on one viewport-locked screen — no step
// wizard. Customer + Rx left (big, per owner), scan + products center
// (small), cart + tenders right, widgets strip below. Reuses the classic
// surface's store (posStore), its zero-prop panels, and the two shared
// brains (submitOrder.ts, productIntake.ts) so there is exactly ONE submit
// path and ONE money guard across both surfaces. The classic POS stays
// untouched at its route until the owner calls the switch (real-store
// testing, old POS = fallback — owner ruling 2026-08-31).
//
// PHASE A (walking skeleton): functional end-to-end billing. Mockup-fidelity
// styling, widgets and the delivery surface land in the next phases.

import { useRef, useState } from 'react';
import { useSellableStock } from '../../../hooks/usePOSQueries';
import { AlertTriangle, X } from 'lucide-react';
import { useAuth } from '../../../context/AuthContext';
import { usePOSStore, type CartLineItem } from '../../../stores/posStore';
import {
  billKeyEntry, billKeyFor, COULD_NOT_PUT_ASIDE, settleAfterPress, useUnconfirmedWording,
} from '../../../components/pos/posBillKey';
import { billIdOf } from '../../../stores/posStore';
import { useIsOnlineStore } from '../../../hooks/useIsOnlineStore';
import WalkoutComplianceBanner from '../../../components/pos/WalkoutComplianceBanner';
import { WalkinWalkoutControls } from '../../../components/pos/WalkinWalkoutControls';
import { HeldBillsControls } from '../../../components/pos/HeldBillsControls';
import { OrphanBillWarning } from '../../../components/pos/OrphanBillWarning';
import { addManualLensToCart, LensDetailsModal } from '../../../components/pos/LensDetailsModal';
import { NewPrescriptionAtTill } from '../../../components/pos/NewPrescriptionAtTill';
import { CustomerCardWithLoyalty } from '../../../components/pos/CustomerCardWithLoyalty';
import { CartSidebar } from '../../../components/pos/POSCart';
import { DiscountModal, toDiscountItem } from '../../../components/pos/DiscountModal';
import { BillDiscountCard } from '../../../components/pos/BillDiscountCard';
import { StepPayment } from '../../../components/pos/POSPayment';
import { StepComplete } from '../../../components/pos/POSInvoice';
import { BarcodeScanner } from '../../../components/pos/BarcodeScanner';
import { PrescriptionSelectModal } from '../../../components/pos/PrescriptionSelectModal';
import { AddCustomerModal } from '../../../components/customers/AddCustomerModal';
import { SalespersonPicker } from '../../../components/pos/SalespersonPicker';
import { PosWidgets } from './PosWidgets';
import {
  CustomerSearchBar,
  createAndSelectCustomer,
  selectCustomerHit,
} from '../../../components/pos/CustomerSearchBar';
import {
  DiscountApprovalPanel,
  type DiscountApprovalNeed,
} from '../../../components/pos/DiscountApprovalPanel';
import { submitPosOrder, workshopItemsOf, needsWorkshopJob } from '../../../components/pos/submitOrder';
import { HOME_DELIVERY_TAG, handOverTakeaway } from '../../../components/pos/takeawayHandover';
import { orderApi } from '../../../services/api/sales';
import { istDayString } from '../../../utils/datetime';
import SaleCompleteScreen, { CounterCompleteScreen } from './SaleCompleteScreen';
import ProductResultsStrip from './ProductResultsStrip';
import DeliveryOptionsRow from './DeliveryOptionsRow';
import {
  resolveBarcode,
  posPriceGuard,
  cartItemFromProduct,
  alreadyOnBillMessage,
} from '../../../components/pos/productIntake';

/** D157: what the customer walks out with now -- no lens line and no
 *  workshop job needed (an Rx with a frame/lens: decided from the bill, never
 *  from whether the job auto-create succeeded), no home-delivery note, no later delivery date, no
 *  booked collection/delivery window and no raised priority (both mean the
 *  goods leave later, so the order waits on the Delivery Counter). */
export function isTakeaway(bill: {
  cart?: any[] | null;
  prescription?: unknown;
  cart_note?: string | null;
  delivery_date?: string | null;
  delivery_time_slot?: string | null;
  delivery_priority?: string | null;
}): boolean {
  if (workshopItemsOf(bill.cart || []).lensItem || needsWorkshopJob(bill)) return false;
  if ((bill.cart_note || '').includes(HOME_DELIVERY_TAG)) return false;
  if ((bill.delivery_time_slot || '').trim()) return false;
  if ((bill.delivery_priority || 'NORMAL') !== 'NORMAL') return false;
  const today = istDayString(Date.now()) || '';
  return !bill.delivery_date || bill.delivery_date <= today;
}

export function BillingSurface() {
  const { user } = useAuth();
  const store = usePOSStore();
  const activeStoreId = user?.activeStoreId || store.store_id;
  const onlineStoreActive = useIsOnlineStore(activeStoreId);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  // The cart line whose discount is being edited. The cart IS the review
  // step on this surface, so the trigger lives on the line itself.
  const [discountLine, setDiscountLine] = useState<CartLineItem | null>(null);
  const [rxPickerOpen, setRxPickerOpen] = useState(false);
  const [addCustomerOpen, setAddCustomerOpen] = useState(false);
  const [lensModalOpen, setLensModalOpen] = useState(false);
  const [newRxOpen, setNewRxOpen] = useState(false);
  const [productQuery, setProductQuery] = useState('');
  // The finished sale, held so the completion screen can print and send
  // against it. Cleared by Done, which also resets the till for the next
  // customer.
  const [completed, setCompleted] = useState<{
    orderId: string;
    orderNumber?: string;
    jobId?: string;
    fittingCoating?: string;
    delivered?: boolean;
  } | null>(null);
  // The bill key of the last press and the bill it was for (THE fingerprint:
  // the order body the sale sends). A re-press of the same bill prefers it.
  const idempotencyKeyRef = useRef<string | null>(null);
  // The bill that sold (its id): Done drops only that bill (money review 31).
  const soldBillIdRef = useRef<string | null>(null);
  // After a remount on the complete step (the cashier went to another page
  // and came back) the ref is empty: only a sale's success sets that step,
  // and a recall moves it back to review, so the live bill IS the sold one.
  const soldBillId = () => soldBillIdRef.current
    || (usePOSStore.getState().current_step === 'complete' ? billIdOf(usePOSStore.getState()) : null);
  const billFpRef = useRef<string | null>(null);
  // A lost sale's promise ("press again - not charged twice") holds only for
  // the SAME bill while its key is kept.
  useUnconfirmedWording(billIdOf(store), errorMsg, setErrorMsg);
  // A discount over the seller's limit: the server's refusal (shown as the
  // ask-a-manager panel) and, once approved, the E4 request id the retry carries.
  const [approvalNeed, setApprovalNeed] = useState<DiscountApprovalNeed | null>(null);
  const approvalIdRef = useRef<string | null>(null);
  // F46: this shop's sellable count for each cart line -- the oversell
  // guard's own number -- so a line warns the moment it is added, not at
  // Complete sale. A hook, so above the guards.
  const { data: cartStock } = useSellableStock(activeStoreId, store.cart || []);

  // ---- Guards (same rules as the classic surface; backend enforces both) --
  if (!activeStoreId) {
    return (
      <div className="min-h-[100dvh] bg-white flex items-center justify-center p-4">
        <div className="border border-amber-300 rounded-2xl p-8 max-w-md text-center">
          <AlertTriangle className="w-12 h-12 text-amber-500 mx-auto mb-4" />
          <h2 className="text-xl font-bold text-gray-900 mb-2">No Store Selected</h2>
          <p className="text-sm text-gray-500">
            POS requires an active store. Pick one from the header before billing.
          </p>
        </div>
      </div>
    );
  }
  if (onlineStoreActive) {
    return (
      <div className="min-h-[100dvh] bg-white flex items-center justify-center p-4">
        <div className="border border-blue-200 rounded-2xl p-8 max-w-md text-center">
          <h2 className="text-xl font-bold text-gray-900 mb-2">This is an online store</h2>
          <p className="text-sm text-gray-500">
            Website orders arrive from Shopify and bill automatically — the till
            is disabled here.
          </p>
        </div>
      </div>
    );
  }

  const handleScan = async (code: string) => {
    const res = await resolveBarcode(store.store_id || activeStoreId, code);
    if (res.ok && res.product) {
      const guard = posPriceGuard(res.product);
      if (!guard.ok) {
        setErrorMsg(guard.message || 'Blocked');
        return;
      }
      setErrorMsg(null);
      if (!store.addToCart(cartItemFromProduct(res.product, guard))) setErrorMsg(alreadyOnBillMessage(code));
      return;
    }
    if (res.message) setErrorMsg(res.message);
  };

  const handleCompleteSale = async () => {
    if (store.is_processing) return;
    setErrorMsg(null);
    store.setProcessing(true);
    try {
      // sale_type drives the WORKSHOP JOB: submitOrder creates one only for a
      // 'prescription_order', and only the classic till ever set it, so an Rx
      // sale rung here reached the lab as nothing at all. It is DERIVED here,
      // never asked: an Rx on the bill plus something the lab makes or fits
      // (a frame/sunglass or a lens line -- the job creator's own predicate)
      // is a prescription order; anything else is a quick sale. A CL-only or
      // accessory-only bill with an Rx attached stays a quick sale, so it can
      // never dead-end on "requires a lens item" with no switch to flip.
      const live = usePOSStore.getState();
      live.setSaleType(needsWorkshopJob(live) ? 'prescription_order' : 'quick_sale');
      // The bill key is kept with the cart (localStorage), so a reload after a
      // lost answer presses the SAME bill again -- never a second sale. Taken
      // AFTER the writes above: the fingerprint is the body the sale sends.
      // Filed under the bill's own id (made once, never derived from the bill
      // or the date): a reload, a recall or the next IST day presses the SAME
      // bill again -- never a second sale (money review 23).
      const fp = usePOSStore.getState().ensureBillId();
      const wasPending = !!billKeyEntry(fp)?.pending;
      idempotencyKeyRef.current = billKeyFor(fp, Date.now(),
        billFpRef.current === fp ? idempotencyKeyRef.current : null);
      billFpRef.current = fp;
      // Read the LIVE store, not this render's snapshot -- the write above
      // landed in the store, while `store` is the value from render time.
      const res = await submitPosOrder(
        usePOSStore.getState(),
        idempotencyKeyRef.current,
        approvalIdRef.current,
      );
      if (!res.ok) {
        // A definite refusal: nothing is pending, so the saved draft keeps no
        // customer, member or Rx.
        settleAfterPress(fp, wasPending, res);
        if (res.discountApproval) {
          setApprovalNeed(res.discountApproval);
          return;
        }
        // An approval the server would not take is dropped: the next try asks again.
        if (res.discountApprovalRejected) approvalIdRef.current = null;
        setErrorMsg(res.error || 'Failed to create order');
        return;
      }
      // The sold bill KEEPS its key (pending, so it never ages out) until
      // Done: parked, reloaded or recalled and pressed again, it replays its
      // own order (money review 31).
      soldBillIdRef.current = fp;
      idempotencyKeyRef.current = null;
      billFpRef.current = null;
      approvalIdRef.current = null;
      setApprovalNeed(null);
      // D157 (owner 2026-12-05): a FULLY PAID no-lens take-away sale is
      // handed over at the till, exactly like the general counter's take-away
      // (handOverTakeaway). A lens or workshop order, a bill with a later
      // delivery/collection date, a home-delivery note or a balance still due
      // stays CONFIRMED: staff put it on the Delivery Counter queue with
      // Orders > Mark ready (server /ready door) when the goods are ready.
      let delivered = false;
      let handoverWarning: string | undefined;
      if (res.orderId && !res.fittingJobId && isTakeaway(live)) {
        let paid = false;
        try {
          const o: any = await orderApi.getOrder(res.orderId);
          paid = o?.orderStatus === 'CONFIRMED' && Number(o?.balanceDue ?? 1) <= 0;
        } catch {
          paid = false; // unreadable: leave it for the delivery queue
        }
        if (paid) ({ delivered, warning: handoverWarning } = await handOverTakeaway(res.orderId, res.orderNumber, user));
      }
      const notices = [res.warning, handoverWarning].filter(Boolean);
      if (notices.length) setErrorMsg(notices.join(' '));
      // EVERY successful sale lands on the completion screen now. Until this
      // wiring, only a sale that happened to spawn a workshop job showed
      // anything at all - a plain frame sale completed silently, leaving the
      // counter with no invoice, no WhatsApp and no way back to a clean till.
      if (res.orderId) {
        setCompleted({
          orderId: res.orderId,
          orderNumber: res.orderNumber,
          jobId: res.fittingJobId,
          fittingCoating: res.fittingCoating,
          delivered,
        });
      }
    } catch (e: any) {
      // Same silent-failure shape the general counter was reported with: a
      // `try/finally` and no `catch` means anything that THROWS escapes as an
      // unhandled rejection, the spinner clears, and the till looks like the
      // button did nothing. submitPosOrder returns its refusals rather than
      // throwing, so what reaches here is the unexpected kind -- the kind that
      // must never be silent on a screen that takes money.
      const detail = e?.response?.data?.detail;
      setErrorMsg(
        typeof detail === 'string'
          ? detail
          : `Could not complete the sale: ${e?.message || 'unexpected error'}. Nothing was charged.`,
      );
    } finally {
      store.setProcessing(false);
    }
  };

  const isComplete = store.current_step === 'complete';

  const Completion = completed?.delivered ? CounterCompleteScreen : SaleCompleteScreen;

  return (
    <div className="min-h-full lg:h-full lg:min-h-0 flex flex-col overflow-y-auto lg:overflow-hidden bg-gray-50">
      <WalkoutComplianceBanner />

      {errorMsg && (
        <div className="mx-3 mt-2 bg-red-50 border border-red-200 rounded-lg p-2.5 flex items-center gap-2 text-sm text-red-700">
          <AlertTriangle className="w-4 h-4 flex-shrink-0" />
          <span className="flex-1">{errorMsg}</span>
          <button onClick={() => setErrorMsg(null)} aria-label="Dismiss" title="Dismiss">
            <X className="w-3.5 h-3.5" />
          </button>
        </div>
      )}

      {/* A discount over the seller's own limit: ask a manager (E4), then the
          sale is resubmitted with the approval (owner 2026-10-18). */}
      {approvalNeed && (
        <DiscountApprovalPanel
          need={approvalNeed}
          onApproved={(requestId) => {
            approvalIdRef.current = requestId;
            setApprovalNeed(null);
            void handleCompleteSale();
          }}
          onClose={() => setApprovalNeed(null)}
        />
      )}

      <OrphanBillWarning />

      {/* Bill strip — slim context row. The salesperson lives here as a CHIP
          (owner: the labelled field "takes up too much space"), not a form
          block; the picker itself still enforces the manager-tier rule. */}
      {!isComplete && !completed && (
        <div className="px-3.5 pt-2 pb-1 flex items-center gap-2 shrink-0">
          <span className="text-[10px] font-medium uppercase tracking-widest text-gray-500">
            Selling
          </span>
          <SalespersonPicker compact />
          <div className="flex-1" />
          {/* Hold / recall, shared with the general counter (HeldBillsControls).
              The store ALSO parks a cart automatically when the screen idles,
              so without this a till could strand that work with no way to
              bring it back. */}
          <HeldBillsControls />
          <WalkinWalkoutControls />
          <span className="text-[11px] text-gray-500">
            {(store.cart || []).length} item{(store.cart || []).length === 1 ? '' : 's'}
          </span>
        </div>
      )}

      {completed ? (
        // A take-away handed over at the till (D157) is the general counter's
        // situation: the server queued ORDER_DELIVERED, so the screen's
        // WhatsApp button is that template (COUNTER stage), never the SALE
        // stage's ORDER_CONFIRMED for goods already in the customer's hands.
        <Completion
          orderId={completed.orderId}
          orderNumber={completed.orderNumber}
          jobId={completed.jobId}
          fittingCoating={completed.fittingCoating}
          delivered={completed.delivered}
          salespersonId={store.salesperson_id}
          salespersonName={store.salesperson_name}
          onDone={() => {
            setCompleted(null);
            // 'success' names the bill that sold: any other (pending) bill on
            // the till is kept (money review 31).
            if (!store.resetTransaction('success', soldBillId())) setErrorMsg(COULD_NOT_PUT_ASIDE);
          }}
        />
      ) : isComplete ? (
        <div className="flex-1 overflow-y-auto p-4">
          <StepComplete onPrint={() => window.print()} onReset={() => { if (!store.resetTransaction('success', soldBillId())) setErrorMsg(COULD_NOT_PUT_ASIDE); }} />
        </div>
      ) : (
        /* TWO columns, per the locked mockup (Main.dc.html): the left column
           flexes and owns customer + Rx + product entry + the 2x2 widgets;
           the right column is a fixed 430px cart + payment that stays visible
           at all times. Nothing here may scroll the PAGE (spec 11b) — only
           the cart list and the left column's own overflow scroll. */
        <div className="flex-1 lg:min-h-0 flex flex-col lg:flex-row gap-3.5 px-3.5 pb-3.5">
          {/* ── LEFT ── */}
          <div className="flex-1 min-w-0 flex flex-col gap-3 lg:min-h-0">
            {/* Customer + Rx: the primary block, and the one that TAKES THE
                SLACK. The column used to hand its spare height to an empty
                spacer purely to pin the widgets to the bottom, which read as a
                dead band across the middle of the till. The widgets still sit
                at the bottom - this card absorbs the same space - but now the
                room goes to the thing the dispenser actually reads. */}
            {/* Sizes to its CONTENT. It used to be lg:flex-1, which stretched
                it to fill the column -- so once an Rx was picked, the leftover
                height showed as an empty band under the power table. The
                product results below take the free space instead, where more
                rows are actually useful. */}
            <div className="rounded-xl border border-gray-200 bg-white p-3 shrink-0 lg:max-h-[45%] lg:overflow-y-auto">
              {store.customer ? (
                /* Change = clear the pick (customer, member AND Rx go together:
                   setCustomer(null) drops all three). Without it a wrong pick
                   could only be undone by reloading the page. */
                <CustomerCardWithLoyalty onChange={() => store.setCustomer(null)} />
              ) : (
                <div>
                  <div className="text-[10px] font-medium uppercase tracking-widest text-gray-500 mb-1.5">
                    Customer <span className="text-red-500">*</span>
                  </div>
                  <CustomerSearchBar store={store} />
                  <div className="mt-1.5 flex items-center gap-2">
                    <span className="text-[11px] text-gray-500 flex-1">
                      Every bill needs a customer — no anonymous sale on any counter.
                    </span>
                    {/* A first-time customer could not be billed here AT ALL:
                        the assistant had to leave the till, register them on
                        the Customers screen and come back. Same modal and same
                        shared creator the classic POS uses. */}
                    <button
                      type="button"
                      onClick={() => setAddCustomerOpen(true)}
                      className="shrink-0 min-h-[44px] px-2.5 rounded-lg border border-gray-200 bg-white text-[11px] font-medium text-gray-700 hover:bg-gray-50"
                    >
                      + New customer
                    </button>
                  </div>
                </div>
              )}

              {/* ONE Rx - the one billing uses - behind a single tap to change
                  (spec 11c). It shows the FULL powers, not just sphere: a
                  sphere-only line is unreadable as a prescription, and the
                  dispenser has to open a modal to check the cylinder or the
                  axis on every single bill. The column had dead space directly
                  below this; the table uses it. */}
              {store.customer && (
                <button
                  type="button"
                  onClick={() => setRxPickerOpen(true)}
                  className="mt-2.5 w-full rounded-lg border border-gray-200 bg-white text-left px-3 py-2.5 hover:bg-gray-50"
                >
                  <div className="flex items-center gap-3 min-h-[24px]">
                    <span className="text-[10px] font-medium uppercase tracking-widest text-gray-500 shrink-0">
                      Rx
                    </span>
                    <span className="flex-1 min-w-0 text-sm truncate font-medium">
                      {store.prescription
                        ? store.patient?.name || store.customer?.name || 'On file'
                        : ''}
                    </span>
                    <span className="text-xs text-blue-700 font-medium shrink-0">
                      {store.prescription ? 'Change' : 'Choose or add'}
                    </span>
                  </div>

                  {store.prescription ? (
                    <table className="mt-2 w-full border-collapse tabular-nums">
                      <thead>
                        <tr>
                          {['', 'SPH', 'CYL', 'AXIS', 'ADD', 'PD'].map((h) => (
                            <th
                              key={h}
                              className="text-[10px] font-semibold uppercase tracking-wider text-gray-500 text-right px-1.5 pb-1"
                            >
                              {h}
                            </th>
                          ))}
                        </tr>
                      </thead>
                      <tbody>
                        {([
                          ['R', store.prescription.rightEye],
                          ['L', store.prescription.leftEye],
                        ] as const).map(([eye, p]) => (
                          <tr key={eye} className="border-t border-gray-100">
                            <td className="text-[11px] font-semibold text-gray-500 text-right px-1.5 py-1">
                              {eye}
                            </td>
                            {/* A BLANK power is not the same as ZERO: plano is
                                0.00 and must read as 0.00, while "not measured"
                                must read as a dash. `?? '—'` keeps that apart -
                                `|| '—'` would print a dash for a real 0. */}
                            {[p?.sphere, p?.cylinder, p?.axis, p?.add, p?.pd].map(
                              (v, i) => (
                                <td
                                  key={i}
                                  className="text-xs text-gray-900 text-right px-1.5 py-1"
                                >
                                  {v ?? '—'}
                                </td>
                              ),
                            )}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  ) : (
                    <div className="mt-1 text-sm text-gray-500">
                      No prescription selected — tap to choose or add
                    </div>
                  )}
                </button>
              )}
            </div>

            {/* Product entry: compact — one row of controls (owner spec 6) */}
            <div className="shrink-0 flex gap-2">
              <div className="flex-1 min-w-0">
                <BarcodeScanner
                  onScan={handleScan}
                  onManualSearch={setProductQuery}
                  placeholder="Scan barcode or search products…"
                  autoFocus
                />
              </div>
              {/* A made-to-order lens has no barcode to scan. The classic till
                  gated this on sale_type === 'prescription_order'; this surface
                  never sets sale_type, and a linked Rx is the real requirement
                  anyway - the order is refused without one. */}
              {store.prescription && (
                <button
                  type="button"
                  onClick={() => setLensModalOpen(true)}
                  title="Add a made-to-order lens that has no barcode"
                  className="shrink-0 min-h-[40px] px-3 rounded-lg border border-purple-200 bg-purple-50 text-purple-700 text-xs font-medium hover:bg-purple-100"
                >
                  + Lens
                </button>
              )}
            </div>

            {/* Typed search results. Adds the line itself through the shared
                intake guard, and reports a money-guard refusal upward so this
                surface keeps ONE error banner rather than growing a second. */}
            {/* Takes the column's slack now that the Rx card sizes to its own
                content: spare height here means MORE product rows visible,
                which is the one thing on this column that gets better with
                room. min-h-0 so it can shrink rather than push the widgets off
                the bottom. */}
            <div className="min-w-0 shrink-0 lg:flex-1 lg:min-h-0 lg:overflow-y-auto">
              <ProductResultsStrip
                storeId={activeStoreId}
                query={productQuery}
                onBlocked={setErrorMsg}
                onPicked={() => setProductQuery('')}
              />
            </div>

            {/* Delivery date / slot / priority + bill note (owner spec 7). */}
            <div className="shrink-0">
              <DeliveryOptionsRow />
            </div>

            {/* No spacer any more - the customer + Rx card above grows into the
                slack instead, so the widgets stay pinned to the bottom without
                a band of dead air above them. */}

            {/* Bottom 2x2 widgets (owner spec 8) */}
            <div className="shrink-0">
              <PosWidgets />
            </div>
          </div>

          {/* ── RIGHT: cart + payment, always visible (430px per mockup) ── */}
          <div className="w-full lg:w-[430px] shrink-0 lg:min-h-0 flex flex-col lg:grid gap-3 lg:grid-rows-[minmax(0,1fr)_minmax(0,auto)_auto]">
            <div className="lg:min-h-0 lg:overflow-y-auto rounded-xl border border-gray-200 bg-white">
              <CartSidebar onOpenDiscount={setDiscountLine} stock={cartStock} />
            </div>
            {/* Bill discount sits in the payment row rather than as a fourth
                grid child - the row template is fixed at three, and a stray
                child would auto-place and break the locked layout. */}
            <div className="lg:min-h-0 lg:overflow-y-auto flex flex-col gap-3">
              <BillDiscountCard />
              <StepPayment />
              {/* A DEPOSIT sale. submitOrder refuses a partly-paid bill unless
                  is_advance_payment, and only the classic till's review panel
                  could set it -- so this surface could not create the very
                  order the delivery counter exists to collect the balance on. */}
              <button
                type="button"
                aria-pressed={store.is_advance_payment}
                onClick={() => store.setAdvancePayment(!store.is_advance_payment)}
                title="Take a deposit now; the delivery counter collects the rest at handover"
                className={
                  'shrink-0 min-h-[44px] px-3 rounded-lg border text-sm font-medium text-left ' +
                  (store.is_advance_payment
                    ? 'bg-amber-50 border-amber-400 text-amber-900'
                    : 'bg-white border-gray-200 text-gray-700 hover:bg-gray-50')
                }
              >
                Advance only — collect the balance on delivery
              </button>
            </div>
            <button
              type="button"
              onClick={handleCompleteSale}
              disabled={store.is_processing || (store.cart || []).length === 0}
              className="h-12 shrink-0 rounded-xl bg-gray-900 text-white font-semibold text-base disabled:opacity-40"
            >
              {store.is_processing ? 'Saving…' : 'Complete sale'}
            </button>
          </div>
        </div>
      )}

      <NewPrescriptionAtTill
        isOpen={newRxOpen}
        onClose={() => setNewRxOpen(false)}
        store={store}
      />

      {lensModalOpen && (
        <LensDetailsModal
          onClose={() => setLensModalOpen(false)}
          onSave={(details: any) => {
            addManualLensToCart(store, details);
            setLensModalOpen(false);
          }}
        />
      )}

      {/* Mounted unconditionally: the whole point is to reach it when there
          is NO customer on the bill yet. It renders nothing while closed. */}
      <AddCustomerModal
        isOpen={addCustomerOpen}
        onClose={() => setAddCustomerOpen(false)}
        onSave={async (data) => {
          await createAndSelectCustomer(store, data);
          setAddCustomerOpen(false);
        }}
        /* The number belongs to a family member on another account: the modal
           offers promote-to-own-account / open-existing and hands back the
           resulting customer here, so the SALE CONTINUES on this till instead
           of navigating away to /customers. Same selector the search bar uses. */
        onSelectExisting={(c: any) => {
          selectCustomerHit(store, {
            kind: 'account',
            customer: c,
            accountName: c?.name || '',
            displayName: c?.name || '',
            phone: c?.phone || c?.mobile || '',
            key: String(c?.id || c?.customer_id || ''),
          });
          setAddCustomerOpen(false);
        }}
      />

      {rxPickerOpen && store.customer?.id && (
        <PrescriptionSelectModal
          customerId={String(store.customer.id)}
          patient={store.patient || null}
          currentPrescriptionId={store.prescription?.id}
          onClose={() => setRxPickerOpen(false)}
          onSelect={(rx) => {
            store.setPrescription(rx);
            setRxPickerOpen(false);
          }}
          onCreateNew={() => {
            // A customer arriving with a paper Rx from an outside doctor used
            // to be told to go to the Clinical screen and come back, with the
            // bill abandoned behind them. Same capture form the classic till
            // uses, including the axis prompt.
            setRxPickerOpen(false);
            setNewRxOpen(true);
          }}
        />
      )}

      {/* Owner spec 3: item AND bill discounts together, each with a compulsory
          reason when no offer applies, all under the role cap. The SAME modal
          the classic surface opens - the cap check and the reason rule have one
          implementation, not two. */}
      {discountLine && (
        <DiscountModal
          item={toDiscountItem(discountLine)}
          maxDiscountPercent={user?.discountCap ?? 10}
          initialReason={discountLine.discount_reason || ''}
          onApply={(pct, _amt, reason) => {
            store.applyDiscount(discountLine.id, pct, reason);
            setDiscountLine(null);
          }}
          onClose={() => setDiscountLine(null)}
        />
      )}
    </div>
  );
}

export default BillingSurface;
