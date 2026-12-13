// ============================================================================
// The count result: exact missing pieces, and each person's own door
// ============================================================================
// Owner rulings S1 + 2026-08-25: the result names the missing pieces by unit
// barcode; only ADMIN / SUPERADMIN is offered the write-off; a store manager
// is offered "send to admin for write-off" instead. Value at cost goes to
// COST_ROLES only.

import { render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { fireEvent } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';

const DOC = {
  count_id: 'C1',
  audit_number: 'AUDIT-1',
  status: 'completed',
  store_id: 'S1',
  pieces_scanned: 45,
  products_expected: 48,
  products_counted: 46,
  products_missed: 2,
  full_count: false,
  not_counted: [{ product_id: 'P9', product_name: 'Carrera 5003', sku: 'C5003' }],
  variances: [
    {
      product_id: 'P1',
      product_name: 'Ray-Ban RB2140',
      sku: 'RB2140',
      missing_units: [{ unit_id: 'u1', barcode: 'BV19WF4471E9', arrived_at: '2026-08-12T00:00:00', unit_cost: 5210 }],
      extra_units: [{ barcode: 'BV18HC3304H1', recorded_store_id: 'S2', recorded_status: 'AVAILABLE' }],
    },
  ],
};

const box = vi.hoisted(() => ({ doc: null as any, reconcile: vi.fn(async () => ({ units_voided: 1 })) }));
vi.mock('../../../services/api', () => ({
  inventoryApi: {
    getStockCount: vi.fn(async () => box.doc),
    reconcileStockCount: (...a: unknown[]) => (box.reconcile as any)(...a),
  },
}));
beforeEach(() => {
  box.doc = DOC;
  box.reconcile.mockClear();
});
vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn() }),
}));
const auth = vi.hoisted(() => ({ role: 'STORE_MANAGER' }));
vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({
    user: { id: 'u', activeStoreId: 'S1', roles: [auth.role] },
    hasRole: (roles: string[]) => roles.includes(auth.role),
  }),
}));

import { StockCountResult } from '../StockCountResult';

function renderAt() {
  return render(
    <MemoryRouter initialEntries={['/inventory/audit/C1']}>
      <Routes>
        <Route path="/inventory/audit/:countId" element={<StockCountResult />} />
      </Routes>
    </MemoryRouter>
  );
}

describe('stock count result', () => {
  it('a store manager sees the exact pieces and can only SEND for write-off', async () => {
    auth.role = 'STORE_MANAGER';
    renderAt();
    expect(await screen.findByText('BV19WF4471E9')).toBeInTheDocument();
    expect(screen.getByText(/BV18HC3304H1/)).toBeInTheDocument();
    expect(screen.getByText(/Carrera 5003/)).toBeInTheDocument();
    expect(screen.getByText(/46 of 48 styles counted/)).toBeInTheDocument();
    expect(screen.getByText('Send 1 piece to admin for write-off')).toBeInTheDocument();
    expect(screen.queryByText(/Write off these/)).toBeNull();
    expect(screen.queryByText(/5,210/)).toBeNull();
  });

  it('an admin is offered the write-off, with the value at cost', async () => {
    auth.role = 'ADMIN';
    renderAt();
    expect(await screen.findByText('Write off these 1 piece')).toBeInTheDocument();
    expect(screen.queryByText(/Send 1 piece/)).toBeNull();
    expect(screen.getAllByText('₹5,210').length).toBeGreaterThan(0);
  });
});

describe('section 17(5)(h) on the written-off count', () => {
  it('shows the GST input credit the write-off took back', async () => {
    auth.role = 'ADMIN';
    box.doc = { ...DOC, status: 'reconciled', units_voided: 1, shrinkage_value_written_off: 3100,
      itc_reversed: { igst: 0, cgst: 77.5, sgst: 77.5, total: 155 } };
    renderAt();
    expect(await screen.findByTestId('count-itc-reversed')).toHaveTextContent('GST input credit reversed: ₹155 (GSTR-3B 4(B)(1))');
  });

  it('a reversal held for want of a GSTIN is said, not counted as reversed', async () => {
    auth.role = 'ADMIN';
    box.doc = { ...DOC, status: 'reconciled', units_voided: 1, shrinkage_value_written_off: 3100,
      itc_reversed: { igst: 0, cgst: 0, sgst: 0, total: 0, unallocated_total: 155 } };
    renderAt();
    expect(await screen.findByTestId('count-itc-held')).toHaveTextContent('GST input credit held: ₹155');
    expect(screen.queryByTestId('count-itc-reversed')).toBeNull();
  });

  it('no line when the server sent none (a manager, or nothing claimed)', async () => {
    auth.role = 'STORE_MANAGER';
    box.doc = { ...DOC, status: 'reconciled', units_voided: 1 };
    renderAt();
    expect(await screen.findByText(/Written off: 1 piece/)).toBeInTheDocument();
    expect(screen.queryByTestId('count-itc-reversed')).toBeNull();
  });
});

describe('review round 1', () => {
  it('a zone count offers no write-off to anyone', async () => {
    auth.role = 'ADMIN';
    box.doc = { ...DOC, zone: 'Wall A', write_off_allowed: false };
    renderAt();
    expect(await screen.findByText('Zone count: recount the whole shop or category to write off.')).toBeInTheDocument();
    expect(screen.queryByText(/Write off these/)).toBeNull();
    expect(screen.queryByText(/to admin for write-off/)).toBeNull();
  });

  it('a store manager never sees the none-found value at cost', async () => {
    auth.role = 'STORE_MANAGER';
    box.doc = { ...DOC, write_off_allowed: true, none_found: [{ product_id: 'P9', product_name: 'Carrera 5003',
      sku: 'C5003', missing_units: [{ unit_id: 'u9', barcode: 'BV00000NF001', unit_cost: 1200 }] }] };
    renderAt();
    expect(await screen.findByText(/None found/)).toBeInTheDocument();
    expect(screen.queryByText(/1,200/)).toBeNull();
    expect(screen.queryByText(/pieces of styles with nothing found/)).toBeNull();
  });

  it('styles with nothing found are written off only after a second confirmation', async () => {
    auth.role = 'ADMIN';
    box.doc = {
      ...DOC,
      write_off_allowed: true,
      none_found: [{ product_id: 'P9', product_name: 'Carrera 5003', sku: 'C5003',
        missing_units: [{ unit_id: 'u9', barcode: 'BV00000NF001', unit_cost: 1200 }] }],
    };
    const confirm = vi.spyOn(window, 'confirm').mockReturnValueOnce(true).mockReturnValueOnce(false);
    renderAt();
    expect(await screen.findByText(/None found \(1 style, 1 pieces\)/)).toBeInTheDocument();
    fireEvent.click(screen.getByText(/pieces of styles with nothing found/));
    expect(confirm).toHaveBeenCalledTimes(2);
    const BASIS = ' Values on this screen are at the average cost when the count finished; the write-off posts each piece ' +
      'at the average cost on the day it is written off, so the posted figure can differ.';
    expect(String(confirm.mock.calls[1][0])).toBe(
      'Counted 46 of 48 styles. Write off 1 piece of 1 style worth ₹1,200 at cost?' + BASIS
    );
    // UXP-10 / D162: the first confirmation names the valuation basis too.
    expect(String(confirm.mock.calls[0][0])).toMatch(/average cost when the count finished.*average cost on the day it is written off/);
    expect(box.reconcile).not.toHaveBeenCalled();
    confirm.mockReturnValueOnce(true).mockReturnValueOnce(true);
    fireEvent.click(screen.getByText(/pieces of styles with nothing found/));
    expect(box.reconcile).toHaveBeenCalledWith('C1', undefined, true);
    confirm.mockRestore();
  });
  it('UXP-10: before the request it says scope, coverage, missing vs counted-zero vs not counted, and that a request moves no stock', async () => {
    auth.role = 'STORE_MANAGER';
    box.doc = {
      ...DOC, coverage_percentage: 95.83, write_off_allowed: true, none_found_min_coverage_pct: 90,
      variances: [...DOC.variances, { product_id: 'P2', product_name: 'Oakley', sku: 'OK1', typed_quantity: 0,
        missing_units: [{ unit_id: 'u2', barcode: 'BV00000OK001' }] }],
      none_found: [{ product_id: 'P9', product_name: 'Carrera 5003', sku: 'C5003',
        missing_units: [{ unit_id: 'u9', barcode: 'BV00000NF001' }] }],
    };
    renderAt();
    const summary = await screen.findByTestId('count-request-summary');
    expect(summary).toHaveTextContent('Scope: whole shop. Coverage: 95.83% (46 of 48 styles counted).');
    expect(summary).toHaveTextContent('Confirmed missing: 2 pieces of styles that were counted (1 style counted as zero).');
    expect(summary).toHaveTextContent('Not counted: 2 styles, 1 piece on our books with nothing found.');
    expect(summary).toHaveTextContent(/Only an admin can write these off, with a second confirmation, and only because the count covered at least 90% of the styles/);
    expect(summary).toHaveTextContent('Sending to the admin moves no stock');
    // The button itself and its count are unchanged (S1).
    expect(screen.getByText('Send 3 pieces to admin for write-off')).toBeInTheDocument();
  });

  it('UXP-10: a zone count is scoped to its category (the zone is a label), never written off, and its shortfall is not "confirmed"', async () => {
    auth.role = 'ADMIN';
    box.doc = { ...DOC, zone: 'Wall A', category: 'FRAMES', write_off_allowed: false, coverage_percentage: 95.83 };
    renderAt();
    const summary = await screen.findByTestId('count-request-summary');
    expect(summary).toHaveTextContent(
      'Scope: category FRAMES (labelled zone Wall A: nothing from a zone count can be written off). Coverage: 95.83% (46 of 48 styles counted).');
    expect(summary).toHaveTextContent(
      'Short against the category FRAMES: 1 piece of styles that were counted (not confirmed missing: pieces kept outside the zone show here too).');
    expect(summary).not.toHaveTextContent(/Confirmed missing/);
    expect(summary).not.toHaveTextContent('moves no stock');
  });

  it('UXP-10: a store manager on a zone count is not told about a Send door it does not have', async () => {
    auth.role = 'STORE_MANAGER';
    box.doc = { ...DOC, zone: 'Wall A', category: 'FRAMES', write_off_allowed: false, coverage_percentage: 95.83 };
    renderAt();
    await screen.findByTestId('count-request-summary');
    expect(screen.queryByText(/Sending to the admin/)).toBeNull();
    expect(screen.queryByText(/to admin for write-off/)).toBeNull();
  });

  it('UXP-10: an unread expected set shows coverage AND not-counted as unknown, never 0', async () => {
    auth.role = 'STORE_MANAGER';
    box.doc = { ...DOC, coverage_percentage: null, products_expected: null, products_counted: null, products_missed: null };
    renderAt();
    const summary = await screen.findByTestId('count-request-summary');
    expect(summary).toHaveTextContent('Coverage: unknown.');
    expect(summary).toHaveTextContent('Not counted: unknown.');
    expect(summary).not.toHaveTextContent('Not counted: 0');
  });

  it('UXP-10: a style with scanned pieces and a typed 0 is not "counted as zero"', async () => {
    auth.role = 'STORE_MANAGER';
    box.doc = {
      ...DOC, coverage_percentage: 95.83,
      variances: [...DOC.variances, { product_id: 'P2', product_name: 'Oakley', sku: 'OK1', typed_quantity: 0, scanned_quantity: 2,
        missing_units: [{ unit_id: 'u2', barcode: 'BV00000OK001' }] }],
    };
    renderAt();
    const summary = await screen.findByTestId('count-request-summary');
    expect(summary).toHaveTextContent('Confirmed missing: 2 pieces of styles that were counted.');
    expect(summary).not.toHaveTextContent(/counted as zero/);
  });

  it('UXP-10: a 50% count explains the floor before include-none-found; the missing-only write-off stays', async () => {
    auth.role = 'ADMIN';
    box.doc = {
      ...DOC, coverage_percentage: 50, products_counted: 24, products_expected: 48, products_missed: 24,
      write_off_allowed: true, none_found_min_coverage_pct: 90,
      none_found: [{ product_id: 'P9', product_name: 'Carrera 5003', sku: 'C5003',
        missing_units: [{ unit_id: 'u9', barcode: 'BV00000NF001' }] }],
    };
    renderAt();
    const summary = await screen.findByTestId('count-request-summary');
    expect(summary).toHaveTextContent(
      'This count covered 50% of the styles, below the 90% floor Superadmin sets: these cannot be written off from it.');
    expect(summary).toHaveTextContent(/the confirmed missing pieces can still be written off on their own/);
    expect(screen.getByText(/pieces of styles with nothing found/).closest('button')).toBeDisabled();
    expect(screen.getByRole('button', { name: /Write off these 1 piece$/ })).toBeEnabled();
  });

  it('UXP-10: a store manager below the floor is told the request still lists the none-found pieces, and what the admin can write off', async () => {
    auth.role = 'STORE_MANAGER';
    box.doc = {
      ...DOC, coverage_percentage: 50, products_counted: 24, products_expected: 48, products_missed: 24,
      write_off_allowed: true, none_found_min_coverage_pct: 90,
      none_found: [{ product_id: 'P9', product_name: 'Carrera 5003', sku: 'C5003',
        missing_units: [{ unit_id: 'u9', barcode: 'BV00000NF001' }] }],
    };
    renderAt();
    const summary = await screen.findByTestId('count-request-summary');
    expect(summary).toHaveTextContent(
      'This count covered 50% of the styles, below the 90% floor Superadmin sets: these cannot be written off from it. ' +
        'The request below still lists them, but the admin can write off only the 1 confirmed missing piece from this count. Count the rest first.');
    expect(summary).not.toHaveTextContent(/can still be written off on their own/);
    // The request (backend count, S1) is unchanged: it still carries both.
    expect(screen.getByText('Send 2 pieces to admin for write-off')).toBeInTheDocument();
  });
});
