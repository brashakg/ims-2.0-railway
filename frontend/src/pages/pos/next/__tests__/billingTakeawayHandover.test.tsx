// ============================================================================
// D157 (owner 2026-12-05): a FULLY PAID no-lens take-away Billing sale is handed
// over at the till (DELIVERED), like the general counter's take-away rule.
// Lens / workshop orders, home delivery, a later delivery date, a booked
// delivery/collection window, a raised priority and a balance still due keep
// Ready -> Delivery Counter. Codex re-audit POLICY-QUICK-FRAME.
// ============================================================================
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

vi.mock('../../../../context/AuthContext', () => ({
  useAuth: () => ({
    user: { id: 'u-1', name: 'Meena', activeStoreId: 'BV-BOK-01', roles: ['CASHIER'] },
    hasRole: () => true,
  }),
}));

// Keep the REAL workshopItemsOf (the predicate under test) and stub only the
// submit itself.
const submitPosOrder = vi.fn();
vi.mock('../../../../components/pos/submitOrder', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../../../components/pos/submitOrder')>()),
  submitPosOrder: (...a: unknown[]) => submitPosOrder(...a),
}));

// F46: the cart's sellable counts. Returns nothing unless a test hands it a map.
const useSellableStock = vi.fn();
vi.mock('../../../../hooks/usePOSQueries', () => ({
  useProducts: () => ({ data: [], isLoading: false }),
  useSellableStock: (...a: unknown[]) => useSellableStock(...a),
}));
vi.mock('../../../../hooks/useIsOnlineStore', () => ({ useIsOnlineStore: () => false }));

// Leaf components: the smallest thing that still lets the surface render.
vi.mock('../../../../components/pos/WalkoutComplianceBanner', () => ({ default: () => null }));
vi.mock('../../../../components/pos/WalkinWalkoutControls', () => ({ WalkinWalkoutControls: () => null }));
vi.mock('../../../../components/pos/HeldBillsControls', () => ({ HeldBillsControls: () => null }));
vi.mock('../../../../components/pos/LensDetailsModal', () => ({
  addManualLensToCart: vi.fn(),
  LensDetailsModal: () => null,
}));
vi.mock('../../../../components/pos/NewPrescriptionAtTill', () => ({
  NewPrescriptionAtTill: () => null,
}));
// The card echoes the ONE prop this file cares about: the till's clear-pick door.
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
  StepComplete: (p: { onReset?: () => void }) => <button type="button" onClick={p.onReset}>New Sale</button>,
}));
vi.mock('../../../../components/pos/BarcodeScanner', () => ({ BarcodeScanner: () => null }));
vi.mock('../../../../components/pos/PrescriptionSelectModal', () => ({
  PrescriptionSelectModal: () => null,
}));
vi.mock('../../../../components/customers/AddCustomerModal', () => ({ AddCustomerModal: () => null }));
vi.mock('../../../../components/pos/SalespersonPicker', () => ({ SalespersonPicker: () => null }));
vi.mock('../../../../components/pos/CustomerSearchBar', () => ({
  CustomerSearchBar: () => null,
  createAndSelectCustomer: vi.fn(),
  selectCustomerHit: vi.fn(),
}));
vi.mock('../PosWidgets', () => ({ PosWidgets: () => null }));
vi.mock('../SaleCompleteScreen', () => ({
  default: (p: { orderId: string; delivered?: boolean }) => (
    <div>sale-complete:{p.orderId}:{p.delivered ? 'delivered' : 'open'}</div>
  ),
  // Handed over at the till -> the general counter's stage (ORDER_DELIVERED).
  CounterCompleteScreen: (p: { orderId: string; delivered?: boolean }) => (
    <div>counter-complete:{p.orderId}:{p.delivered ? 'delivered' : 'open'}</div>
  ),
}));
// The strip reports the store it was handed (F46: its tiles' counts are keyed by it).
const stripStores = vi.fn();
vi.mock('../ProductResultsStrip', () => ({
  default: ({ storeId }: { storeId: string }) => {
    stripStores(storeId);
    return null;
  },
}));
vi.mock('../DeliveryOptionsRow', () => ({ default: () => null }));


const getOrder = vi.fn();
const markReady = vi.fn();
const deliverOrder = vi.fn();
vi.mock('../../../../services/api/sales', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../../../services/api/sales')>()),
  orderApi: {
    getOrder: (...a: unknown[]) => getOrder(...a),
    markReady: (...a: unknown[]) => markReady(...a),
    deliverOrder: (...a: unknown[]) => deliverOrder(...a),
  },
}));

import { BillingSurface, isTakeaway } from '../BillingSurface';
import { usePOSStore } from '../../../../stores/posStore';

function seed(lines: string[], extra?: { note?: string; date?: string; rx?: boolean }) {
  const s = usePOSStore.getState();
  s.setCustomer({ id: 'c-1', name: 'Asha Verma', phone: '9876543210' } as never);
  if (extra?.rx) s.setPrescription({ id: 'rx-1', rightEye: {}, leftEye: {} } as never);
  lines.forEach((category, i) =>
    s.addToCart({
      id: `p-${i}`, product_id: `p-${i}`, name: category, category, quantity: 1,
      unit_price: 1000, price: 1000, mrp: 1000, tax_rate: 5,
    } as never),
  );
  if (extra?.note) s.setCartNote(extra.note);
  if (extra?.date) s.setDeliveryDate(extra.date);
}

const completeSale = async () => {
  fireEvent.click(screen.getByRole('button', { name: /complete sale|saving/i }));
  await waitFor(() => expect(submitPosOrder).toHaveBeenCalledTimes(1));
};

beforeEach(() => {
  usePOSStore.getState().resetTransaction('discard');
  submitPosOrder.mockReset().mockResolvedValue({ ok: true, orderId: 'o-1', orderNumber: 'ORD-1' });
  useSellableStock.mockReset().mockReturnValue({ data: undefined });
  getOrder.mockReset().mockResolvedValue({ orderStatus: 'CONFIRMED', balanceDue: 0 });
  markReady.mockReset().mockResolvedValue({ status: 'READY' });
  deliverOrder.mockReset().mockResolvedValue({ status: 'DELIVERED' });
});

describe('D157: paid no-lens Billing take-away is handed over at the till', () => {
  it('a fully paid frame with no Rx ends DELIVERED with the signed-in user on the handover', async () => {
    seed(['FRAME']);
    render(<BillingSurface />);
    await completeSale();
    await waitFor(() => expect(deliverOrder).toHaveBeenCalledTimes(1));
    expect(markReady).toHaveBeenCalledWith('o-1');
    expect(deliverOrder).toHaveBeenCalledWith('o-1', {
      handover: { delivered_by_id: 'u-1', delivered_by_name: 'Meena' },
    });
    // COUNTER stage: its WhatsApp button is ORDER_DELIVERED, the text the
    // server queued - never the SALE stage's ORDER_CONFIRMED.
    expect(await screen.findByText('counter-complete:o-1:delivered')).toBeTruthy();
    expect(screen.queryByText(/sale-complete/)).toBeNull();
  });

  it('a balance still due is NOT handed over (it waits for the Delivery Counter)', async () => {
    getOrder.mockResolvedValue({ orderStatus: 'CONFIRMED', balanceDue: 500 });
    seed(['FRAME']);
    render(<BillingSurface />);
    await completeSale();
    expect(await screen.findByText('sale-complete:o-1:open')).toBeTruthy();
    expect(markReady).not.toHaveBeenCalled();
    expect(deliverOrder).not.toHaveBeenCalled();
  });

  it('a workshop (Rx) order is NOT handed over', async () => {
    submitPosOrder.mockResolvedValue({ ok: true, orderId: 'o-1', fittingJobId: 'j-1' });
    seed(['FRAME'], { rx: true });
    render(<BillingSurface />);
    await completeSale();
    expect(await screen.findByText('sale-complete:o-1:open')).toBeTruthy();
    expect(getOrder).not.toHaveBeenCalled();
    expect(deliverOrder).not.toHaveBeenCalled();
  });

  it('a paid frame + Rx whose workshop job auto-create FAILED is still NOT handed over', async () => {
    // submitPosOrder answers ok with no fittingJobId and a "add it manually"
    // warning: the frame stays for fitting, so the till must not deliver it.
    submitPosOrder.mockResolvedValue({
      ok: true, orderId: 'o-1', orderNumber: 'ORD-1',
      warning: 'Order saved, but workshop job auto-create failed',
    });
    seed(['FRAME'], { rx: true });
    render(<BillingSurface />);
    await completeSale();
    expect(await screen.findByText('sale-complete:o-1:open')).toBeTruthy();
    expect(markReady).not.toHaveBeenCalled();
    expect(deliverOrder).not.toHaveBeenCalled();
    expect(isTakeaway({ cart: [{ category: 'FRAME' }], prescription: { id: 'rx-1' } })).toBe(false);
    // An Rx on an accessory-only bill needs no lab: still a take-away.
    expect(isTakeaway({ cart: [{ category: 'ACCESSORIES' }], prescription: { id: 'rx-1' } })).toBe(true);
  });

  it('a lens line, a home-delivery note or a later date keeps Ready -> Delivery Counter', () => {
    expect(isTakeaway({ cart: [{ category: 'FRAME' }] })).toBe(true);
    expect(isTakeaway({ cart: [{ category: 'ACCESSORIES' }], delivery_date: null })).toBe(true);
    expect(isTakeaway({ cart: [{ category: 'FRAME' }, { category: 'OPTICAL_LENS' }] })).toBe(false);
    expect(isTakeaway({ cart: [{ category: 'FRAME' }], cart_note: '[HOME DELIVERY] gate 2' })).toBe(false);
    expect(isTakeaway({ cart: [{ category: 'FRAME' }], delivery_date: '2999-01-01' })).toBe(false);
    // A booked same-day window or a raised priority means the goods leave later.
    expect(isTakeaway({ cart: [{ category: 'FRAME' }], delivery_time_slot: '18:00-20:00' })).toBe(false);
    expect(isTakeaway({ cart: [{ category: 'FRAME' }], delivery_priority: 'URGENT' })).toBe(false);
    expect(isTakeaway({ cart: [{ category: 'FRAME' }], delivery_priority: 'NORMAL', delivery_time_slot: '' })).toBe(true);
  });

  it('a paid frame with a booked collection window today is NOT handed over', async () => {
    seed(['FRAME']);
    usePOSStore.getState().setDeliveryTimeSlot('18:00-20:00');
    render(<BillingSurface />);
    await completeSale();
    expect(await screen.findByText('sale-complete:o-1:open')).toBeTruthy();
    expect(markReady).not.toHaveBeenCalled();
    expect(deliverOrder).not.toHaveBeenCalled();
  });

  it('a failed handover is loud but the sale stays complete', async () => {
    deliverOrder.mockRejectedValue(Object.assign(new Error('x'), { detail: 'Cannot deliver' }));
    seed(['FRAME']);
    render(<BillingSurface />);
    await completeSale();
    expect(await screen.findByText(/could NOT be marked delivered: Cannot deliver/)).toBeTruthy();
    expect(screen.getByText('sale-complete:o-1:open')).toBeTruthy();
  });
});
