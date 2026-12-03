// ============================================================================
// "Complete sale" on the general counter must actually complete the sale
// ============================================================================
// Owner, on the live screen: "complete sale button on general counter not
// doing anything".
//
// This screen had NO test of any kind, which is how a dead checkout shipped.
// The three ways a button can appear to do nothing are all pinned here:
//   1. it throws, and the handler has a `try/finally` with NO `catch`, so the
//      failure is swallowed and nothing is rendered;
//   2. it fails and says so in a banner at the very TOP of a page that scrolls,
//      while the button sits at the BOTTOM -- on a shop iPad the message is
//      off-screen, so the operator sees nothing happen;
//   3. it succeeds but the screen never advances, so the till looks unchanged
//      and the operator presses it again.
//
// The second half pins what the counter carries onto the bill and how it
// browses: the typed note reaches the ONE bill-note field (tagged for a home
// delivery), hold/recall runs the SHARED control against real storage, and the
// grid caps at the shared result limit and says so.

// jsdom's localStorage in this runner has no working setItem; the repo's
// established answer is a complete Map-backed stand-in installed before the
// import graph touches storage (same helper as HeldBillsScoping.test.ts).
// Hold/recall below runs the real posStore park + the real useHeldBills read
// against it.
(() => {
  const m = new Map<string, string>();
  const ls = {
    getItem: (k: string) => (m.has(k) ? m.get(k)! : null),
    setItem: (k: string, v: string) => { m.set(k, String(v)); },
    removeItem: (k: string) => { m.delete(k); },
    clear: () => { m.clear(); },
    key: (i: number) => Array.from(m.keys())[i] ?? null,
    get length() { return m.size; },
  };
  Object.defineProperty(globalThis, 'localStorage', { value: ls, configurable: true, writable: true });
})();

import { render, screen, waitFor, fireEvent, act, within } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';

vi.mock('../../../../context/AuthContext', () => ({
  useAuth: () => ({
    user: { id: 'u-1', name: 'Meena', activeStoreId: 'BV-BOK-01', roles: ['CASHIER'] },
  }),
}));

const submitPosOrder = vi.fn();
vi.mock('../../../../components/pos/submitOrder', () => ({
  submitPosOrder: (...a: unknown[]) => submitPosOrder(...a),
}));

// The hand-over doors a take-away sale goes through after the submit (owner
// 2026-09-04). Exercised in generalCounterHandsOver.test.tsx; here they just
// answer so nothing reaches the network.
vi.mock('../../../../services/api/sales', () => ({
  orderApi: {
    markReady: vi.fn().mockResolvedValue({ status: 'READY' }),
    deliverOrder: vi.fn().mockResolvedValue({ status: 'DELIVERED' }),
  },
}));

// MUTABLE: the browse-grid test hands the counter a product list; every
// checkout test leaves it empty. Reset in beforeEach.
let productRows: unknown[] = [];
// R16: when true the product read failed (react-query isError).
let productsFailed = false;
const refetchProducts = vi.fn();
// F46: this shop's sellable counts, keyed by product id. Reset in beforeEach.
// Like the real hook, a call answers ONLY for the rows it was handed, so the
// grid's figures and the cart's cannot be swapped without a test noticing.
let sellableCounts: Record<string, number | null> | undefined;
const useSellableStock = vi.fn((_store: string, rows: unknown[]) => ({
  data: sellableCounts && {
    store_id: 'BV-BOK-01',
    sellable: Object.fromEntries(
      (rows as { product_id: string }[])
        .filter((r) => r.product_id in sellableCounts!)
        .map((r) => [r.product_id, sellableCounts![r.product_id]]),
    ),
  },
}));
vi.mock('../../../../hooks/usePOSQueries', () => ({
  useProducts: () => ({
    data: productsFailed ? undefined : productRows,
    isLoading: false,
    isError: productsFailed,
    refetch: refetchProducts,
  }),
  useSellableStock: (store: string, rows: unknown[]) => useSellableStock(store, rows),
}));
vi.mock('../../../../hooks/useIsOnlineStore', () => ({ useIsOnlineStore: () => false }));

// Leaf components. Each is replaced by the smallest thing that still lets the
// surface render -- none of them is what this file is about. HeldBillsControls
// is deliberately NOT on this list: hold/recall is exercised for real below.
vi.mock('../../../../components/pos/WalkoutComplianceBanner', () => ({ default: () => null }));
vi.mock('../../../../components/pos/WalkinWalkoutControls', () => ({ WalkinWalkoutControls: () => null }));
// The card echoes the one prop this file cares about: the till's clear-pick door.
vi.mock('../../../../components/pos/CustomerCardWithLoyalty', () => ({
  CustomerCardWithLoyalty: ({ onChange }: { onChange?: () => void }) => (
    <button type="button" onClick={onChange}>change-customer</button>
  ),
}));
// The cart echoes the stock counts it was handed (F46).
vi.mock('../../../../components/pos/POSCart', () => ({
  CartSidebar: ({ stock }: { stock?: { sellable: Record<string, number | null> } }) => (
    <div>cart{stock ? `:${JSON.stringify(stock.sellable)}` : ''}</div>
  ),
}));
vi.mock('../../../../components/pos/DiscountModal', () => ({
  DiscountModal: () => null,
  toDiscountItem: (x: unknown) => x,
}));
vi.mock('../../../../components/pos/BillDiscountCard', () => ({ BillDiscountCard: () => null }));
vi.mock('../../../../components/pos/POSPayment', () => ({ StepPayment: () => <div>payment</div> }));
vi.mock('../../../../components/pos/POSInvoice', () => ({
  StepComplete: (p: { onReset?: () => void }) => (
    <div>legacy-step-complete<button type="button" onClick={p.onReset}>New Sale</button></div>
  ),
}));
// The GOOD completion screen (server-read totals, PDF, sends), in its COUNTER
// stage. A successful sale must land HERE, not on the legacy StepComplete.
vi.mock('../SaleCompleteScreen', () => ({
  CounterCompleteScreen: (props: { orderId: string; onDone?: () => void }) => (
    <div>counter-complete-screen:{props.orderId}<button type="button" onClick={props.onDone}>Done</button></div>
  ),
}));
vi.mock('../../../../components/pos/BarcodeScanner', () => ({ BarcodeScanner: () => null }));
vi.mock('../../../../components/pos/SalespersonPicker', () => ({ SalespersonPicker: () => null }));
vi.mock('../../../../components/pos/CustomerSearchBar', () => ({
  CustomerSearchBar: () => null,
  createAndSelectCustomer: vi.fn(),
  selectCustomerHit: vi.fn(),
}));
vi.mock('../../../../components/customers/AddCustomerModal', () => ({
  AddCustomerModal: () => null,
}));
vi.mock('../PosWidgets', () => ({ PosWidgets: () => null }));
// The ask-a-manager panel stands in as one button meaning "the manager
// approved this bill" -- what the SURFACE does with that is under test here
// (the panel itself: discountApprovalAtTill.test.tsx).
vi.mock('../../../../components/pos/DiscountApprovalPanel', () => ({
  DiscountApprovalPanel: ({ onApproved }: { onApproved: (id: string) => void }) => (
    <button type="button" onClick={() => onApproved('REQ-9')}>manager-approved</button>
  ),
}));

import { MemoryRouter } from 'react-router-dom';
import { GeneralCounterSurface } from '../GeneralCounterSurface';
import { MAX_PRODUCT_RESULTS } from '../ProductResultsStrip';
import { billKeyEntry, billKeyFor } from '../../../../components/pos/posBillKey';
import { usePOSStore } from '../../../../stores/posStore';

function renderCounter() {
  return render(
    <MemoryRouter>
      <GeneralCounterSurface />
    </MemoryRouter>,
  );
}

/** A sunglass on the counter: the whole point of this till. */
function putSomethingInTheCart() {
  usePOSStore.getState().addToCart({
    id: 'p-1',
    product_id: 'p-1',
    name: 'Ray-Ban Aviator',
    category: 'SUNGLASS',
    quantity: 1,
    unit_price: 5000,
    price: 5000,
    mrp: 5000,
    discount_percent: 0,
    discount_amount: 0,
    tax_rate: 18,
  } as never);
}

const completeButton = () => screen.getByRole('button', { name: /complete sale|saving/i });

beforeEach(() => {
  usePOSStore.getState().resetTransaction('discard');
  submitPosOrder.mockReset();
  productRows = [];
  productsFailed = false;
  refetchProducts.mockClear();
  sellableCounts = undefined;
  useSellableStock.mockClear();
  localStorage.setItem('ims-held-bills', '[]');
});

describe('the general counter can actually complete a sale', () => {
  it('is disabled on an empty cart', () => {
    // Deliberate, and not the bug -- but it is the control that gives the next
    // test its meaning: a button that were ALWAYS disabled would also "do
    // nothing", and these two together tell those cases apart.
    renderCounter();
    expect((completeButton() as HTMLButtonElement).disabled).toBe(true);
  });

  it('is pressable once there is something in the cart', () => {
    putSomethingInTheCart();
    renderCounter();
    expect((completeButton() as HTMLButtonElement).disabled).toBe(false);
  });

  it('calls the shared submit brain when pressed', async () => {
    // THE REPORT: "not doing anything". If the handler never reaches the
    // submit, nothing below matters.
    submitPosOrder.mockResolvedValue({ ok: true, orderId: 'o-1', orderNumber: 'ORD-1' });
    putSomethingInTheCart();
    renderCounter();

    fireEvent.click(completeButton());
    await waitFor(() => expect(submitPosOrder).toHaveBeenCalledTimes(1));
  });

  it('lands on the completion screen when the sale succeeds', async () => {
    // The shared submit sets step 'complete' itself, and this screen renders
    // off that. If it did not, a successful sale would leave the till looking
    // untouched and the operator would ring it up twice.
    submitPosOrder.mockImplementation(async () => {
      usePOSStore.getState().setStep('complete');
      return { ok: true, orderId: 'o-1', orderNumber: 'ORD-1' };
    });
    putSomethingInTheCart();
    renderCounter();

    fireEvent.click(completeButton());
    // The GOOD completion screen in its COUNTER (tax invoice) stage, fed the
    // server's order id -- NOT the legacy StepComplete (which recomputes
    // totals in the browser and gets no PDF, WhatsApp or scorecard).
    await waitFor(() => expect(screen.getByText('counter-complete-screen:o-1')).toBeTruthy());
    expect(screen.queryByText('legacy-step-complete')).toBeNull();
  });

  it('SHOWS the reason when the sale is refused, instead of failing silently', async () => {
    submitPosOrder.mockResolvedValue({
      ok: false,
      error: 'Payment incomplete. Add payments or enable "Advance payment only".',
    });
    putSomethingInTheCart();
    renderCounter();

    fireEvent.click(completeButton());
    await waitFor(() => expect(screen.getByText(/Payment incomplete/)).toBeTruthy());
  });

  it('SHOWS something when the submit throws, rather than swallowing it', async () => {
    // The handler was `try { ... } finally { ... }` with no `catch`. A thrown
    // error (a network stack blowing up, a helper going undefined) therefore
    // escaped, the finally cleared the spinner, and the operator saw a button
    // that did nothing at all. That is indistinguishable from a dead button.
    submitPosOrder.mockRejectedValue(new Error('boom'));
    putSomethingInTheCart();
    renderCounter();

    fireEvent.click(completeButton());
    await waitFor(() => expect(submitPosOrder).toHaveBeenCalled());
    await waitFor(() =>
      expect(screen.getByText(/could not|failed|error/i)).toBeTruthy(),
    );
  });

  it('leaves the till usable after a refusal, so the sale can be retried', async () => {
    // The spinner must clear. A button stuck on "Saving..." is the other way
    // this screen can look dead.
    submitPosOrder.mockResolvedValue({ ok: false, error: 'Payment incomplete.' });
    putSomethingInTheCart();
    renderCounter();

    fireEvent.click(completeButton());
    await waitFor(() => expect(screen.getByText(/Payment incomplete/)).toBeTruthy());
    expect((completeButton() as HTMLButtonElement).disabled).toBe(false);
  });
});

describe('what the counter carries onto the bill', () => {
  it('sends the typed note on the ONE bill-note field, tagged for a home delivery', async () => {
    // cart_note is the same field the optical till's delivery row writes and
    // the packing desk reads. Staff had no box to type into on this counter.
    submitPosOrder.mockResolvedValue({ ok: true, orderId: 'o-1' });
    putSomethingInTheCart();
    renderCounter();

    fireEvent.change(screen.getByLabelText('Note for this bill'), {
      target: { value: 'gift wrap please' },
    });
    fireEvent.click(screen.getByRole('button', { name: /home delivery/i }));
    fireEvent.click(completeButton());

    await waitFor(() => expect(submitPosOrder).toHaveBeenCalledTimes(1));
    const sent = submitPosOrder.mock.calls[0][0] as { cart_note: string };
    expect(sent.cart_note).toBe('[HOME DELIVERY] gift wrap please');
  });

  it('holds the bill and recalls it through the SHARED hold/recall control', async () => {
    // The store auto-parks a cart when the screen idles on EVERY surface; a
    // cart parked on this counter used to be unrecoverable from this counter.
    putSomethingInTheCart();
    renderCounter();

    fireEvent.click(screen.getByRole('button', { name: /hold bill/i }));
    expect(usePOSStore.getState().cart).toHaveLength(0);

    fireEvent.click(screen.getByRole('button', { name: /^held/i }));
    fireEvent.click(await screen.findByRole('button', { name: 'Recall' }));
    expect(usePOSStore.getState().cart.map((i) => i.name)).toEqual(['Ray-Ban Aviator']);
  });

  it('lets a wrong customer pick be cleared from the card', () => {
    usePOSStore.getState().setCustomer({ id: 'c-1', name: 'Asha', phone: '9876543210' } as never);
    renderCounter();
    fireEvent.click(screen.getByText('change-customer'));
    expect(usePOSStore.getState().customer).toBeNull();
  });

  it('discards the bill directly, but only past the confirm', () => {
    // "Start over" used to be Hold -> Held -> Discard, three taps through a
    // modal. The confirm is the guard: a mis-tap must not lose a sale.
    putSomethingInTheCart();
    renderCounter();
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);

    fireEvent.click(screen.getByRole('button', { name: /discard bill/i }));
    expect(usePOSStore.getState().cart).toHaveLength(1);

    confirm.mockReturnValue(true);
    fireEvent.click(screen.getByRole('button', { name: /discard bill/i }));
    expect(usePOSStore.getState().cart).toHaveLength(0);
  });
});

describe('the general counter browse grid', () => {
  it('caps the grid at the shared result limit and says so', () => {
    // A capped list must SAY it is capped, or stock is silently hidden. The
    // limit is the strip's constant, so the two tills can never disagree.
    productRows = Array.from({ length: MAX_PRODUCT_RESULTS + 1 }, (_, i) => ({
      product_id: `p-${i}`,
      name: `Watch ${i}`,
      sku: `W${i}`,
      mrp: 1000,
      offer_price: 1000,
    }));
    sellableCounts = Object.fromEntries(productRows.map((_, i) => [`p-${i}`, 5]));
    renderCounter();

    // (No ^ anchor: the card's accessible name starts with its stock badge.)
    expect(screen.getAllByRole('button', { name: /Watch \d+/ })).toHaveLength(
      MAX_PRODUCT_RESULTS,
    );
    expect(screen.getByText(new RegExp(`first ${MAX_PRODUCT_RESULTS}`))).toBeTruthy();
  });
});

describe('F-1435-A: the counter grid controls are named and expose their state', () => {
  it('category chips and handover choice say which is on; tiles lead with the product', () => {
    productRows = [{ product_id: 'p-1', name: 'Titan Neo', sku: 'W1', mrp: 5000, offer_price: 4500 }];
    sellableCounts = { 'p-1': 2 };
    const { container } = renderCounter();

    const group = screen.getByRole('group', { name: 'Browse by category' });
    expect(within(group).getByRole('button', { name: 'All', pressed: true })).toBeTruthy();
    const watches = within(group).getAllByRole('button', { pressed: false })[0];
    fireEvent.click(watches);
    expect(watches.getAttribute('aria-pressed')).toBe('true');
    expect(within(group).getByRole('button', { name: 'All', pressed: false })).toBeTruthy();

    expect(screen.getByRole('button', { name: 'Take away now', pressed: true })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Home delivery', pressed: false }));
    expect(screen.getByRole('button', { name: 'Home delivery', pressed: true })).toBeTruthy();

    expect(screen.getByRole('button', { name: 'Titan Neo, ₹4,500, 2 in stock' })).toBeTruthy();

    const unnamed = ['button', 'textbox', 'spinbutton', 'combobox'].flatMap((role) =>
      within(container).queryAllByRole(role, { name: (n: string) => !/[A-Za-z]/.test(n) }),
    );
    expect(unnamed.map((el) => el.outerHTML.slice(0, 100))).toEqual([]);
  });
});

describe("F46: the counter's tiles and cart use this shop's sellable count", () => {
  it('badges every grid tile and blocks the one this shop cannot sell', () => {
    productRows = [
      { product_id: 'SG-1', name: 'Ray-Ban Aviator - Gold', category: 'SUNGLASS', mrp: 9000, offer_price: 9000 },
      { product_id: 'SG-2', name: 'Ray-Ban Aviator - Black', category: 'SUNGLASS', mrp: 9000, offer_price: 9000 },
    ];
    sellableCounts = { 'SG-1': 3, 'SG-2': 0 };
    renderCounter();

    expect(useSellableStock).toHaveBeenCalledWith('BV-BOK-01', productRows);
    // ONE read for the grid and one for the cart, never one per tile.
    for (const [, rows] of useSellableStock.mock.calls) expect([productRows, []]).toContainEqual(rows);
    const gold = screen.getByText('Gold').closest('button') as HTMLButtonElement;
    const black = screen.getByText('Black').closest('button') as HTMLButtonElement;
    expect(gold.textContent).toMatch(/3 in stock/);
    expect(gold.disabled).toBe(false);
    expect(black.textContent).toMatch(/Out of stock/);
    expect(black.disabled).toBe(true);
  });

  it("hands the cart lines' counts to the cart", () => {
    putSomethingInTheCart();
    sellableCounts = { 'p-1': 0 };
    renderCounter();
    expect(useSellableStock).toHaveBeenCalledWith(
      'BV-BOK-01',
      [expect.objectContaining({ product_id: 'p-1' })],
    );
    expect(screen.getByText('cart:{"p-1":0}')).toBeTruthy();
  });

  it("keys the counts by the signed-in shop, never a till draft's leftover store", () => {
    // posStore.store_id survives in the persisted 'ims-pos-draft' (the retired
    // till set it; only logout clears it). The server reads the store in the
    // sign-in token -- the one Complete sale checks (backend
    // test_the_store_is_the_one_in_the_sign_in_token); the screen must key its
    // figures by that shop too, or it re-reads every 2 s for a store it never gets.
    usePOSStore.getState().setStoreId('BV-OTHER-02');
    try {
      putSomethingInTheCart();
      productRows = [{ product_id: 'SG-1', name: 'Ray-Ban Aviator - Gold', category: 'SUNGLASS', mrp: 9000, offer_price: 9000 }];
      renderCounter();
      expect(useSellableStock).toHaveBeenCalled();
      for (const [storeId] of useSellableStock.mock.calls) expect(storeId).toBe('BV-BOK-01');
    } finally {
      usePOSStore.getState().setStoreId('');
    }
  });
});

// ---------------------------------------------------------------------------
// A discount over the seller's limit (owner 2026-10-18): once a manager
// approves, the SAME sale is resubmitted carrying the approval id; an approval
// the server refuses is dropped, so the next try asks again.
// ---------------------------------------------------------------------------
describe('a discount a manager must approve', () => {
  const NEED = {
    code: 'DISCOUNT_NEEDS_APPROVAL', message: 'needs a manager',
    requested_percent: 18, max_percent: 10,
  };

  it('resubmits the same sale with the approval id once a manager approves', async () => {
    submitPosOrder
      .mockResolvedValueOnce({ ok: false, error: 'needs a manager', discountApproval: NEED })
      .mockResolvedValueOnce({ ok: true, orderId: 'o-9', orderNumber: 'ORD-9' });
    putSomethingInTheCart();
    renderCounter();
    fireEvent.click(completeButton());
    await waitFor(() => expect(screen.getByText('manager-approved')).toBeTruthy());
    expect(submitPosOrder.mock.calls[0][2]).toBeNull();

    fireEvent.click(screen.getByText('manager-approved'));
    await waitFor(() => expect(submitPosOrder).toHaveBeenCalledTimes(2));
    expect(submitPosOrder.mock.calls[1][2]).toBe('REQ-9');
  });

  it('drops an approval the server refused, so the next try asks again', async () => {
    submitPosOrder
      .mockResolvedValueOnce({ ok: false, error: 'needs a manager', discountApproval: NEED })
      .mockResolvedValueOnce({ ok: false, error: 'already used', discountApprovalRejected: true })
      .mockResolvedValueOnce({ ok: false, error: 'needs a manager', discountApproval: NEED });
    putSomethingInTheCart();
    renderCounter();
    fireEvent.click(completeButton());
    await waitFor(() => expect(screen.getByText('manager-approved')).toBeTruthy());
    fireEvent.click(screen.getByText('manager-approved'));
    await waitFor(() => expect(submitPosOrder).toHaveBeenCalledTimes(2));
    expect(submitPosOrder.mock.calls[1][2]).toBe('REQ-9');

    await waitFor(() => expect((completeButton() as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(completeButton());
    await waitFor(() => expect(submitPosOrder).toHaveBeenCalledTimes(3));
    expect(submitPosOrder.mock.calls[2][2]).toBeNull();
  });
});

// Money review 14: the till's bill key lives beside the cart (localStorage)
// and ends with the sale -- a success, a reset or a hold drops it.
describe('the bill key ends with the sale', () => {
  const keyOf = (call: number) => submitPosOrder.mock.calls[call][1] as string;

  it('a lost answer re-presses with the same key; Done drops it and the next identical cart gets a new one', async () => {
    submitPosOrder.mockResolvedValueOnce({ ok: false, error: 'lost' });
    submitPosOrder.mockResolvedValueOnce({ ok: true, orderId: 'o-1', orderNumber: 'ORD-1' });
    putSomethingInTheCart();
    const view = renderCounter();
    fireEvent.click(completeButton());
    await waitFor(() => expect(submitPosOrder).toHaveBeenCalledTimes(1));
    fireEvent.click(completeButton());
    await waitFor(() => expect(submitPosOrder).toHaveBeenCalledTimes(2));
    expect(keyOf(1)).toBe(keyOf(0));
    // Money review 31: the sold bill keeps its key until Done, then it goes.
    const sold = usePOSStore.getState().bill_id || '';
    expect(billKeyEntry(sold)?.key).toBe(keyOf(0));
    fireEvent.click(screen.getByRole('button', { name: 'Done' }));
    expect(billKeyEntry(sold)).toBeNull();
    view.unmount();
    usePOSStore.getState().resetTransaction('discard');
    submitPosOrder.mockResolvedValueOnce({ ok: true, orderId: 'o-2', orderNumber: 'ORD-2' });
    putSomethingInTheCart(); // the very same cart again: a new sale
    renderCounter();
    fireEvent.click(completeButton());
    await waitFor(() => expect(submitPosOrder).toHaveBeenCalledTimes(3));
    expect(keyOf(2)).not.toBe(keyOf(0));
  });

  it('a reset drops only THIS bill key, never another bill key', () => {
    putSomethingInTheCart();
    const fp = usePOSStore.getState().ensureBillId();
    const k = billKeyFor(fp);
    const other = billKeyFor('another-tab-bill');
    usePOSStore.getState().resetTransaction('discard');
    expect(billKeyEntry(fp)).toBeNull();
    expect(billKeyEntry('another-tab-bill')?.key).toBe(other);
    expect(k).toBeTruthy();
  });
});

describe('the till stops promising once the cart changes', () => {
  it('swaps the safe-re-press words for the check-the-Orders words once the bill key is gone', async () => {
    // Money review 23: the key belongs to the BILL (its own id), so a cart
    // change keeps it -- the promise ends only when the bill's key does.
    const { TILL_SALE_UNCONFIRMED, TILL_SALE_UNCONFIRMED_CHECK } =
      await import('../../../../components/pos/posBillKey');
    submitPosOrder.mockResolvedValueOnce({ ok: false, error: TILL_SALE_UNCONFIRMED });
    putSomethingInTheCart();
    renderCounter();
    fireEvent.click(completeButton());
    expect(await screen.findByText(TILL_SALE_UNCONFIRMED)).toBeTruthy();
    putSomethingInTheCart(); // the cart changed (one more unit): the same bill, the same key
    expect(screen.queryByText(TILL_SALE_UNCONFIRMED)).toBeTruthy();
    act(() => { usePOSStore.getState().resetTransaction('discard'); }); // the bill (and its key) is gone
    expect(await screen.findByText(TILL_SALE_UNCONFIRMED_CHECK)).toBeTruthy();
  });
});


describe('money review 18: a definite refusal at the surface', () => {
  it('a definite refusal leaves the bill key settled (no customer kept in the draft)', async () => {
    submitPosOrder.mockResolvedValueOnce({ ok: false, error: 'Payment incomplete.' });
    putSomethingInTheCart();
    renderCounter();
    fireEvent.click(completeButton());
    await waitFor(() => expect(submitPosOrder).toHaveBeenCalledTimes(1));
    const entry = billKeyEntry(usePOSStore.getState().ensureBillId());
    expect(entry?.pending).toBe(false);
  });
});

describe('money review 23: the counter bill keeps its key across IST midnight', () => {
  it('a re-press on the next IST day uses the SAME bill key (never a second sale)', async () => {
    const { TILL_SALE_UNCONFIRMED } = await import('../../../../components/pos/posBillKey');
    const keyOf = (call: number) => submitPosOrder.mock.calls[call][1] as string;
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      vi.setSystemTime(new Date('2026-11-02T18:25:00Z')); // 23:55 IST
      submitPosOrder.mockResolvedValueOnce({ ok: false, error: TILL_SALE_UNCONFIRMED, pending: true });
      submitPosOrder.mockResolvedValueOnce({ ok: true, orderId: 'o-9', orderNumber: 'ORD-9' });
      putSomethingInTheCart();
      renderCounter();
      fireEvent.click(completeButton());
      await waitFor(() => expect(submitPosOrder).toHaveBeenCalledTimes(1));
      vi.setSystemTime(new Date('2026-11-02T18:40:00Z')); // 00:10 IST, the next business day
      fireEvent.click(completeButton());
      await waitFor(() => expect(submitPosOrder).toHaveBeenCalledTimes(2));
      expect(keyOf(1)).toBe(keyOf(0));
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('money review 25: a pre-create refusal never settles a pending bill (the surface)', () => {
  it('keeps the key pending when a pending bill is refused before the order door', async () => {
    putSomethingInTheCart();
    billKeyFor(usePOSStore.getState().ensureBillId()); // an earlier press lost its answer
    submitPosOrder.mockResolvedValueOnce({ ok: false, error: 'Could not get the bill total from the server: x' });
    renderCounter();
    fireEvent.click(completeButton());
    await waitFor(() => expect(submitPosOrder).toHaveBeenCalledTimes(1));
    expect(billKeyEntry(usePOSStore.getState().ensureBillId())?.pending).toBe(true);
  });
});

describe('money review 28: the counter keeps a pending bill until it is saved or discarded', () => {
  it('keeps the key pending on a refusal at the order door too', async () => {
    putSomethingInTheCart();
    billKeyFor(usePOSStore.getState().ensureBillId()); // an earlier press lost its answer
    submitPosOrder.mockResolvedValueOnce({ ok: false, error: 'Failed to create order: x', sent: true, definite: true });
    renderCounter();
    fireEvent.click(completeButton());
    await waitFor(() => expect(submitPosOrder).toHaveBeenCalledTimes(1));
    expect(billKeyEntry(usePOSStore.getState().ensureBillId())?.pending).toBe(true);
  });
});

describe('money review 31: the sold bill keeps its key until Done', () => {
  it('a sold bill parked at idle, recalled and pressed again re-sends the SAME key (its order replays)', async () => {
    const { autoParkForIdleLogout } = await import('../../../../hooks/idleSignOut');
    const keyOf = (call: number) => submitPosOrder.mock.calls[call][1] as string;
    submitPosOrder.mockResolvedValueOnce({ ok: true, orderId: 'o-9', orderNumber: 'ORD-9' });
    putSomethingInTheCart();
    const view = renderCounter();
    fireEvent.click(completeButton());
    await waitFor(() => expect(submitPosOrder).toHaveBeenCalledTimes(1));
    view.unmount(); // the screen goes before Done (idle sign-out)
    autoParkForIdleLogout(usePOSStore.getState().salesperson_id || 'u1');
    const held = JSON.parse(localStorage.getItem('ims-held-bills') || '[]').pop();
    expect(held.bill_key?.key).toBe(keyOf(0));
    usePOSStore.getState().restoreHeldSale(held.state, held.bill_key, held.store_id, 'not-pending');
    submitPosOrder.mockResolvedValueOnce({ ok: true, orderId: 'o-9', orderNumber: 'ORD-9' });
    renderCounter();
    fireEvent.click(completeButton());
    await waitFor(() => expect(submitPosOrder).toHaveBeenCalledTimes(2));
    expect(keyOf(1)).toBe(keyOf(0)); // the server replays order o-9: one order only
  });

  it('Done after a pending bill was recalled meanwhile keeps that bill (it may already be paid)', async () => {
    submitPosOrder.mockResolvedValueOnce({ ok: true, orderId: 'o-7', orderNumber: 'ORD-7' });
    putSomethingInTheCart();
    renderCounter();
    fireEvent.click(completeButton());
    await waitFor(() => expect(submitPosOrder).toHaveBeenCalledTimes(1));
    // Another bill, pending, comes onto the till while the completion screen shows.
    act(() => {
      usePOSStore.setState({ bill_id: 'other-pending', cart: [{ id: 'x' } as any] } as any);
    });
    billKeyFor('other-pending');
    fireEvent.click(screen.getByRole('button', { name: 'Done' }));
    expect(usePOSStore.getState().bill_id).toBe('other-pending');
    expect(billKeyEntry('other-pending')?.pending).toBe(true);
  });
});

describe('money review 31: New Sale after the counter is left and opened again', () => {
  it('resets the sold bill and clears its key (the ref is gone after a remount)', async () => {
    submitPosOrder.mockImplementationOnce(async () => {
      usePOSStore.getState().setStep('complete'); // the real submit does this on success
      return { ok: true, orderId: 'o-5', orderNumber: 'ORD-5' };
    });
    putSomethingInTheCart();
    const view = renderCounter();
    fireEvent.click(completeButton());
    await waitFor(() => expect(submitPosOrder).toHaveBeenCalledTimes(1));
    const sold = usePOSStore.getState().bill_id || '';
    expect(billKeyEntry(sold)?.pending).toBe(true);
    view.unmount(); // e.g. the Orders screen, then back
    renderCounter();
    fireEvent.click(screen.getByRole('button', { name: 'New Sale' }));
    expect(usePOSStore.getState().cart).toEqual([]);
    expect(billKeyEntry(sold)).toBeNull();
  });
});

describe('a failed product read on the counter (R16)', () => {
  it('says it could not load and offers Retry -- never "Nothing in stock matches"', () => {
    productsFailed = true;
    renderCounter();
    expect(screen.queryByText(/Nothing in stock matches/)).toBeNull();
    expect(screen.queryByText(/Pick a category, or scan/)).toBeNull();
    expect(screen.getByText(/Could not load products just now/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(refetchProducts).toHaveBeenCalledTimes(1);
  });
});
