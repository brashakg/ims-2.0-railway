// ============================================================================
// UXP-12: the "sent" toast names the step that really comes next. An Admin's
// own transfer is created APPROVED (routers/transfers.py create_transfer), so
// it must not tell them to wait for an approval that has already happened.
// ============================================================================

import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';

vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({ user: { id: 'U1', activeStoreId: 'BV-DHN-02', roles: ['ADMIN'] } }),
}));
const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() };
vi.mock('../../../context/ToastContext', () => ({ useToast: () => toast }));

const createTransfer = vi.fn();
vi.mock('../../../services/api', () => ({
  inventoryApi: {
    getStock: vi.fn(async () => ({
      items: [{ id: 'P1', product_id: 'P1', name: 'Carrera CA 8895', sku: 'FR-C-1', brand: 'Carrera',
                stock: 2, reserved_quantity: 0, unit_barcodes: [] }],
      total: 1,
    })),
    createTransfer: (...a: unknown[]) => createTransfer(...a),
  },
}));
vi.mock('../../../services/api/stores', () => ({
  storeApi: {
    getStores: vi.fn(async () => [
      { store_id: 'BV-DHN-02', store_name: 'Dhanbad 2' },
      { store_id: 'BV-BOK-01', store_name: 'Bokaro', store_code: 'BOK' },
    ]),
  },
}));

import { StockTransferModal } from '../StockTransferModal';

async function send() {
  render(<StockTransferModal isOpen onClose={() => {}} onTransferCreated={() => {}} />);
  const dest = screen.getByLabelText('Destination Store');
  await waitFor(() => expect(dest.querySelectorAll('option').length).toBe(2));
  fireEvent.change(dest, { target: { value: 'BV-BOK-01' } });
  fireEvent.click(screen.getByRole('button', { name: 'Next' }));
  fireEvent.change(screen.getByPlaceholderText('Search by name, SKU, or barcode...'), { target: { value: 'Carrera' } });
  fireEvent.click(screen.getByRole('button', { name: 'Search' }));
  fireEvent.click(await screen.findByRole('button', { name: 'Add' }));
  fireEvent.click(screen.getByRole('button', { name: 'Next' }));
  fireEvent.click(await screen.findByRole('button', { name: /Send Transfer/ }));
  const sent = () => toast.success.mock.calls.map((c) => String(c[0])).filter((m) => m.startsWith('Transfer request sent'));
  await waitFor(() => expect(sent()).toHaveLength(1));
  return sent()[0];
}

describe('transfer created toast (UXP-12)', () => {
  beforeEach(() => toast.success.mockClear());

  it('an approved transfer (an Admin raised it) names the packing, not an approval', async () => {
    createTransfer.mockResolvedValue({ transfer: { status: 'approved' } });
    const msg = await send();
    expect(msg).toMatch(/sending shop packs/);
    expect(msg).not.toMatch(/approves/);
  });

  it('a request waiting for approval names the approver', async () => {
    createTransfer.mockResolvedValue({ transfer: { status: 'pending_approval' } });
    expect(await send()).toMatch(/an Admin or Area Manager approves it/);
  });
});
