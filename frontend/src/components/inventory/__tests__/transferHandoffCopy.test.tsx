// ============================================================================
// UXP-12: a transfer names who acts next, and a request is not read as
// "0 shipped = lost". Copy only: no new status, no permission change.
// ============================================================================

import { render, screen, fireEvent } from '@testing-library/react';
import { describe, it, expect, vi } from 'vitest';

const getTransfers = vi.fn();

vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({
    user: { id: 'u1', roles: ['STORE_MANAGER'], storeIds: ['ST-DHN-1'], activeStoreId: 'ST-DHN-1' },
  }),
}));
vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ error: () => {}, success: () => {}, warning: () => {}, info: () => {} }),
}));
vi.mock('../../../services/api', () => ({
  inventoryApi: {
    getTransfers: (...a: unknown[]) => getTransfers(...a),
    getMissingPieces: () => Promise.resolve({ pieces: [] }),
  },
  productApi: { searchProducts: () => Promise.resolve([]) },
}));
vi.mock('../../../services/api/stores', () => ({
  storeApi: { getStores: () => Promise.resolve([]) },
}));
const openTransferChallan = vi.fn();
const openTransferInvoice = vi.fn();
vi.mock('../../../services/api/printDocuments', () => ({
  printDocumentsApi: {
    openTransferChallan: (...a: unknown[]) => openTransferChallan(...a),
    openTransferInvoice: (...a: unknown[]) => openTransferInvoice(...a),
  },
}));

import { StockTransferManagement } from '../StockTransferManagement';

import { nextStep } from '../transferPermissions';

const pending = {
  id: 'trf_2',
  transfer_number: 'TRF-AUDTA-00010',
  from_location_id: 'ST-DHN-1',
  from_location_name: 'Hirapur Dhanbad',
  to_location_id: 'ST-BOK-1',
  to_location_name: 'Sector 4 Bokaro',
  status: 'pending_approval',
  items: [{ id: 'l1', product_id: 'P1', product_name: 'Carrera', sku: 'C1', quantity_requested: 1, quantity_shipped: 0, quantity_received: 0 }],
  created_by: 'u1',
  created_at: '2026-12-05T05:00:00',
  total_items: 1,
};

describe('transfer handoff copy (UXP-12)', () => {
  it('a pending request names the approver and shows requested 1 / shipped 0', async () => {
    getTransfers.mockResolvedValue({ transfers: [pending] });
    render(<StockTransferManagement />);
    fireEvent.click(await screen.findByText('#TRF-AUDTA-00010'));
    expect(await screen.findByText('Transfer #TRF-AUDTA-00010')).toBeInTheDocument();
    expect(screen.getByText(/Next: an Admin or Area Manager approves it/)).toBeInTheDocument();
    const row = screen.getByText('Carrera').closest('tr')!;
    expect([...row.querySelectorAll('td')].map((c) => c.textContent)).toEqual(['Carrera', 'C1', '1', '0', '0']);
    expect(screen.getByRole('columnheader', { name: 'Requested' })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: 'Shipped' })).toBeInTheDocument();
  });

  it('names the next owner at every open step and nothing once closed', () => {
    expect(nextStep('approved')).toMatch(/sending shop packs/);
    expect(nextStep('packed')).toMatch(/sending shop ships/);
    expect(nextStep('IN_TRANSIT')).toMatch(/receiving shop scans/);
    expect(nextStep('received')).toMatch(/receiving shop presses Complete/);
    for (const s of ['completed', 'cancelled', 'rejected']) expect(nextStep(s)).toBeNull();
  });
});
