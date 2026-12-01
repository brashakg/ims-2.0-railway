// ============================================================================
// Ctrl-K order search reaches past the newest slice of GET /orders
// ============================================================================
// Audit R30 made GET /orders honour limit. The palette used to filter that
// newest slice client-side (limit=500 kept its reach). PR #1448 (F-1427-K N1)
// moved the palette to the server search GET /orders/search, which searches the
// WHOLE store, so the 60th-newest order is found without reading any slice.

import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi, beforeAll } from 'vitest';

vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({
    user: { id: 'u1', name: 'Tester', roles: ['SALES_STAFF'], activeRole: 'SALES_STAFF', activeStoreId: 'BV-DHN-01', storeIds: ['BV-DHN-01'] },
    hasModuleAccess: () => true,
  }),
}));
vi.mock('../../../services/api/customers', () => ({
  customerApi: { searchByPhone: vi.fn().mockResolvedValue([]), getCustomers: vi.fn().mockResolvedValue([]) },
}));
// Newest first, in the camelCase wire shape order_to_frontend returns.
const ALL = Array.from({ length: 60 }, (_, i) => ({
  id: `ord-reach-${i + 1}`,
  orderNumber: `ORD-REACH-${String(i + 1).padStart(3, '0')}`,
}));
const getOrders = vi.fn(async (p?: { limit?: number }) => ({ orders: ALL.slice(0, p?.limit ?? 50) }));
const searchOrders = vi.fn(async (q: string) => ({
  orders: ALL.filter((o) => o.orderNumber.toLowerCase().includes(q.toLowerCase())),
}));
vi.mock('../../../services/api/sales', () => ({
  orderApi: { getOrders: (p: any) => getOrders(p), searchOrders: (q: string) => searchOrders(q) },
}));
vi.mock('../../../services/api/products', () => ({
  productApi: { getProducts: vi.fn().mockResolvedValue([]), searchProducts: vi.fn().mockResolvedValue([]) },
}));

import { CommandPalette } from '../CommandPalette';

beforeAll(() => {
  globalThis.ResizeObserver ??= class {
    observe() {}
    unobserve() {}
    disconnect() {}
  } as unknown as typeof ResizeObserver;
  Element.prototype.scrollIntoView ??= () => {};
});

describe('CommandPalette - order search reach', () => {
  it('finds the 60th-newest order of the shop through the server search', async () => {
    render(
      <MemoryRouter>
        <CommandPalette open onOpenChange={vi.fn()} />
      </MemoryRouter>,
    );
    await userEvent.setup().type(await screen.findByRole('combobox'), 'ORD-REACH-060');
    expect(await screen.findByText('ORD-REACH-060', {}, { timeout: 3000 })).toBeInTheDocument();
    expect(searchOrders).toHaveBeenCalledWith('ORD-REACH-060');
    expect(getOrders).not.toHaveBeenCalled();
  });
});
