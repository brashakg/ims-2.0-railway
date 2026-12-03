// ============================================================================
// F-1435-A (D74): every control inside the POS counter has an accessible name
// ============================================================================
// A screen reader, a voice-control user ("tap Decrease quantity of Titan Neo")
// and a keyboard user all rely on the name a control exposes. The audit found
// the counter's INNER controls named by a placeholder number, by nothing at all,
// or by one generic word repeated on every cart line. These tests read the
// names the way assistive technology does (getByRole + name) and also sweep
// every control for a missing or number-only name.
//
// Labels and roles only: no price, payment rule, step or layout is touched.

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

import { render, screen, act, fireEvent, cleanup, within } from '@testing-library/react';
import { describe, it, expect, vi, afterEach } from 'vitest';

vi.mock('../../../constants/gstRuntime', () => ({
  resolveGstRate: () => 5,
  isInclusivePricing: () => true,
  loadHsnRates: vi.fn(),
  loadPricingMode: vi.fn(),
}));
vi.mock('../../../services/api', () => ({
  storeApi: { getStore: vi.fn().mockResolvedValue({}) },
}));
vi.mock('../../../services/api/customers', () => ({
  customerApi: {
    getStoreCreditLedger: vi.fn().mockResolvedValue({ balance: 500, entries: [] }),
    getCustomers: vi.fn().mockResolvedValue({ customers: [] }),
  },
  customersApi: { getCreditSummary: vi.fn().mockResolvedValue(null) },
}));
vi.mock('../LoyaltyRedeemControl', () => ({ LoyaltyRedeemControl: () => null }));
vi.mock('../billQuote', () => ({ useBillQuote: () => undefined }));
vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({ user: { id: 'u-1', activeStoreId: 'BV-BOK-01', roles: ['CASHIER'] } }),
}));

import { CartSidebar } from '../POSCart';
import { BarcodeScanner } from '../BarcodeScanner';
import { CustomerSearchBar } from '../CustomerSearchBar';
import { StepPayment } from '../POSPayment';
import { DiscountModal } from '../DiscountModal';
import { usePOSStore } from '../../../stores/posStore';

const ROLES = ['button', 'textbox', 'spinbutton', 'combobox', 'checkbox'] as const;

/** Every control whose accessible name is empty or only digits / money
 *  punctuation (a placeholder like "0" or "1200" is not a name). */
function badlyNamed(root: HTMLElement): string[] {
  const out: string[] = [];
  for (const role of ROLES) {
    const bad = within(root).queryAllByRole(role, {
      name: (n: string) => !/[A-Za-z]/.test(n),
    });
    for (const el of bad) out.push(`${role}: ${el.outerHTML.slice(0, 120)}`);
  }
  return out;
}

function seedCart() {
  act(() => {
    const s = usePOSStore.getState();
    s.resetTransaction('discard');
    s.setStoreId('BV-BOK-01');
    s.addToCart({
      id: 'l-1', product_id: 'p-1', name: 'Titan Neo', sku: 'W-1', category: 'WATCHES',
      unit_price: 4500, price: 4500, mrp: 5000, quantity: 1, tax_rate: 18, is_optical: false,
    } as never);
    s.addToCart({
      id: 'l-2', product_id: 'p-2', name: 'Ray-Ban 3025', sku: 'F-1', category: 'FRAMES',
      unit_price: 6000, price: 6000, mrp: 6000, quantity: 1, tax_rate: 5, is_optical: true,
    } as never);
    s.addToCart({
      id: 'l-3', product_id: 'p-3', name: 'Zeiss Drive', sku: 'L-1', category: 'LENSES',
      unit_price: 3000, price: 3000, mrp: 3000, quantity: 1, tax_rate: 5, is_optical: true,
    } as never);
    usePOSStore.setState({ customer: { id: 'cust-1', name: 'Asha' } as never });
  });
}

const lineIds = () => (usePOSStore.getState().cart || []).map((i) => i.id);

afterEach(cleanup);

describe('POS counter cart lines (F-1435-A)', () => {
  it('names each line\'s steppers, discount, pair and note controls after the item', () => {
    seedCart();
    const [, opticalId] = lineIds();
    usePOSStore.getState().setLinePair(opticalId, 'Pair 1');
    const { container } = render(<CartSidebar onOpenDiscount={() => {}} />);

    for (const item of ['Titan Neo', 'Ray-Ban 3025', 'Zeiss Drive']) {
      expect(screen.getByRole('button', { name: `Decrease quantity of ${item}` })).toBeTruthy();
      expect(screen.getByRole('button', { name: `Increase quantity of ${item}` })).toBeTruthy();
      expect(screen.getByRole('spinbutton', { name: `Quantity for ${item}` })).toBeTruthy();
      expect(screen.getByRole('button', { name: `Remove ${item}` })).toBeTruthy();
      expect(screen.getByRole('button', { name: `Discount on ${item}` })).toBeTruthy();
    }
    // Optical lines only: the fitting note and the pair chips.
    expect(screen.getByRole('textbox', { name: 'Fitting notes for Ray-Ban 3025' })).toBeTruthy();
    expect(screen.getByRole('textbox', { name: 'Fitting notes for Zeiss Drive' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Pair 1 for Ray-Ban 3025', pressed: true })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Pair 1 for Zeiss Drive', pressed: false })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'New pair for Zeiss Drive' })).toBeTruthy();

    expect(badlyNamed(container)).toEqual([]);
  });

  it('a named stepper still changes only its own line (behaviour unchanged)', () => {
    seedCart();
    render(<CartSidebar />);
    fireEvent.click(screen.getByRole('button', { name: 'Increase quantity of Ray-Ban 3025' }));
    const q = Object.fromEntries((usePOSStore.getState().cart || []).map((i) => [i.name, i.quantity]));
    expect(q).toEqual({ 'Titan Neo': 1, 'Ray-Ban 3025': 2, 'Zeiss Drive': 1 });
  });
});

describe('POS counter scan box and customer search (F-1435-A)', () => {
  it('the scan input and its icon-only Clear / Search buttons are named', () => {
    const { container } = render(
      <BarcodeScanner onScan={() => {}} onManualSearch={() => {}} placeholder="Scan barcode or search…" />,
    );
    const box = screen.getByRole('textbox', { name: 'Scan a barcode or search products' });
    fireEvent.change(box, { target: { value: 'W-1' } });
    expect(screen.getByRole('button', { name: 'Clear the scan box' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Search' })).toBeTruthy();
    expect(badlyNamed(container)).toEqual([]);
  });

  it('the customer search box is named', () => {
    const { container } = render(<CustomerSearchBar store={usePOSStore.getState()} />);
    expect(screen.getByRole('textbox', { name: 'Search customer by phone or name' })).toBeTruthy();
    expect(badlyNamed(container)).toEqual([]);
  });
});

describe('POS counter payment and discount inputs (F-1435-A)', () => {
  it('the tender inputs are named, and the toggles expose their state', () => {
    seedCart();
    const { container } = render(<StepPayment />);
    // Cash is the default method: amount + tendered.
    expect(screen.getByRole('spinbutton', { name: 'Payment amount' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'UPI' }));
    expect(screen.getByRole('button', { name: 'UPI', pressed: true })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Cash', pressed: false })).toBeTruthy();
    expect(screen.getByRole('textbox', { name: 'UPI transaction ID' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Store credit' }));
    expect(screen.getByRole('spinbutton', { name: 'Store credit amount' })).toBeTruthy();
    expect(badlyNamed(container)).toEqual([]);
  });

  it('the cash-tendered box and the notes toggle are named', () => {
    seedCart();
    act(() => {
      usePOSStore.getState().addPayment({ method: 'CASH', amount: 13500 } as never);
    });
    const { container } = render(<StepPayment />);
    expect(screen.getByRole('spinbutton', { name: 'Cash tendered' })).toBeTruthy();
    const toggle = screen.getByRole('button', { name: 'Count the notes received (optional)', expanded: false });
    fireEvent.click(toggle);
    expect(screen.getByRole('button', { name: 'Count the notes received (optional)', expanded: true })).toBeTruthy();
    expect(badlyNamed(container)).toEqual([]);
  });

  it('the line discount modal labels its value and reason inputs', () => {
    const { container } = render(
      <DiscountModal
        item={{ id: 'p-1', product_id: 'p-1', productName: 'Titan Neo', name: 'Titan Neo', unitPrice: 4500, quantity: 1, discountPercent: 0, discountAmount: 0 } as never}
        maxDiscountPercent={10}
        onApply={() => {}}
        onClose={() => {}}
      />,
    );
    expect(screen.getByRole('spinbutton', { name: 'Discount Percentage' })).toBeTruthy();
    expect(screen.getByRole('textbox', { name: 'Reason / price-override note' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Percentage (%)', pressed: true })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Amount (₹)' }));
    expect(screen.getByRole('spinbutton', { name: 'Discount Amount' })).toBeTruthy();
    expect(badlyNamed(container)).toEqual([]);
  });
});
