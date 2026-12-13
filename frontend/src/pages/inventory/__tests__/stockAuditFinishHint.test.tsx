// UXP-10: before Finish, an open count says its scope and that Finish moves no stock.
import { render, screen, fireEvent } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi } from 'vitest';

vi.mock('../../../services/api', () => ({
  inventoryApi: {
    getStockCounts: vi.fn(async () => ({
      counts: [
        { count_id: 'C1', audit_number: 'AUD-1', status: 'in_progress', category: 'FRAMES',
          created_at: '2026-12-05T05:14:43', items_counted: 3 },
        { count_id: 'C2', audit_number: 'AUD-2', status: 'in_progress', category: 'All',
          created_at: '2026-12-05T05:14:43', items_counted: 0 },
        { count_id: 'C3', audit_number: 'AUD-3', status: 'in_progress', category: 'FRAMES', zone: 'Wall A',
          created_at: '2026-12-05T05:14:43', items_counted: 1 },
        { count_id: 'C4', audit_number: 'AUD-4', status: 'completed', category: 'All',
          created_at: '2026-12-05T05:14:43', items_counted: 9, shrinkage_units: 2 },
        { count_id: 'C5', audit_number: 'AUD-5', status: 'completed', category: 'FRAMES', zone: 'Wall B',
          created_at: '2026-12-05T05:14:43', items_counted: 4, shrinkage_units: 5 },
      ],
    })),
  },
}));
vi.mock('../InventoryLayout', () => ({ useInventoryContext: () => ({ storeId: 'S1' }) }));
vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({ user: { id: 'm1', activeStoreId: 'S1', roles: ['STORE_MANAGER'] }, hasRole: () => false }),
}));
vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() }),
}));

import StockAuditPage from '../StockAudit';

describe('an open stock count, before Finish', () => {
  it('names the scope and says Finish moves no stock', async () => {
    render(<MemoryRouter><StockAuditPage /></MemoryRouter>);
    const hints = await screen.findAllByTestId('count-finish-hint');
    expect(hints.map((h) => h.textContent)).toEqual([
      "Scope: category FRAMES. Finish closes the count and shows coverage and what didn't match; it moves no stock.",
      "Scope: whole shop. Finish closes the count and shows coverage and what didn't match; it moves no stock.",
      "Scope: category FRAMES. Finish closes the count and shows coverage and what didn't match; it moves no stock. Labelled zone Wall A: a zone count can never be written off.",
    ]);
  });

  it('UXP-10: the start form says a zone is only a label and a zone count is never written off', async () => {
    render(<MemoryRouter><StockAuditPage /></MemoryRouter>);
    fireEvent.click(await screen.findByRole('button', { name: /New stock count/ }));
    expect(screen.getByText(/A label only\. The count still expects the whole shop \(or the chosen category\), and a count\s+with a zone can never be written off\./)).toBeInTheDocument();
    expect(screen.queryByText(/Scope the count to one display fixture/)).toBeNull();
  });

  it('UXP-10: a finished zone count is not "awaiting write-off" (chip and tile)', async () => {
    render(<MemoryRouter><StockAuditPage /></MemoryRouter>);
    expect(await screen.findByText('Counted — zone count, no write-off')).toBeInTheDocument();
    expect(screen.getAllByText('Counted — awaiting write-off')).toHaveLength(1);
    // Only the whole-shop count's 2 units await a write-off, not the zone's 5.
    expect(screen.getByText(/7 units found short · 2 awaiting write-off/)).toBeInTheDocument();
  });
});
