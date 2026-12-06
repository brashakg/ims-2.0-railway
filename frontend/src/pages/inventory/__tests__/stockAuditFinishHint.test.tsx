// UXP-10: before Finish, an open count says its scope and that Finish moves no stock.
import { render, screen } from '@testing-library/react';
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
});
