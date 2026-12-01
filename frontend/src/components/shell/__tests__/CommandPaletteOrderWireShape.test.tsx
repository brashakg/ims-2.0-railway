// ============================================================================
// Ctrl+K order search reads the REAL GET /orders wire shape (F-1427-K)
// ============================================================================
// order_to_frontend (backend/api/routers/orders/_shared.py) RENAMES the stored
// snake keys: the list rows carry id / orderNumber / customerName /
// customerPhone / orderStatus / grandTotal / createdAt and NOT order_number,
// customer_name, customer_phone. The palette used to read the snake keys, so a
// real order number answered "No order matches". The fixture below is
// camelCase ONLY: reverting the palette to snake keys fails every case here.
// A failed read must say so, never paint "No order matches".

import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi, beforeAll, beforeEach } from 'vitest';
import type { Order } from '../../../types';

vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({
    user: { id: 'u1', name: 'Tester', roles: ['STORE_MANAGER'], activeRole: 'STORE_MANAGER', activeStoreId: 'BV-DHN-01', storeIds: ['BV-DHN-01'] },
    hasModuleAccess: () => true,
  }),
}));
vi.mock('../../../services/api/customers', () => ({
  customerApi: { searchByPhone: vi.fn().mockResolvedValue([]), getCustomers: vi.fn().mockResolvedValue([]) },
}));
const getOrders = vi.fn();
vi.mock('../../../services/api/sales', () => ({ orderApi: { getOrders: (...a: unknown[]) => getOrders(...a) } }));
vi.mock('../../../services/api/products', () => ({
  productApi: { getProducts: vi.fn().mockResolvedValue([]), searchProducts: vi.fn().mockResolvedValue([]) },
}));

import { CommandPalette } from '../CommandPalette';

// Exactly the keys GET /orders returns (verified natively in the #1427 verify).
const wireRow: Partial<Order> = {
  id: 'ord-7f3a',
  orderNumber: 'BV-DHN-2611-0042',
  storeId: 'BV-DHN-01',
  customerId: 'cust-9',
  customerName: 'Sunita Kumari',
  customerPhone: '9876501234',
  orderStatus: 'CONFIRMED' as Order['orderStatus'],
  grandTotal: 4200,
  createdAt: '2026-11-30T05:00:00Z',
};

beforeAll(() => {
  globalThis.ResizeObserver ??= class {
    observe() {}
    unobserve() {}
    disconnect() {}
  } as unknown as typeof ResizeObserver;
  Element.prototype.scrollIntoView ??= () => {};
});

beforeEach(() => {
  getOrders.mockReset();
  getOrders.mockResolvedValue({ orders: [wireRow], total: 1 });
});

async function search(query: string) {
  render(
    <MemoryRouter>
      <CommandPalette open onOpenChange={vi.fn()} />
    </MemoryRouter>,
  );
  await userEvent.setup().type(await screen.findByRole('combobox'), query);
}

describe('CommandPalette order search - camelCase wire shape', () => {
  it.each([
    ['order number', 'DHN-2611-0042'],
    ['customer name', 'sunita'],
    ['customer phone', '98765012'],
  ])('finds the order by %s', async (_label, query) => {
    await search(query);
    expect(await screen.findByText('BV-DHN-2611-0042')).toBeInTheDocument();
    expect(screen.getByText(/Sunita Kumari - 9876501234 - CONFIRMED/)).toBeInTheDocument();
    expect(screen.queryByText('No order matches')).not.toBeInTheDocument();
  });

  it('a real miss still says No order matches', async () => {
    await search('ZZ-NOPE');
    expect(await screen.findByText('No order matches')).toBeInTheDocument();
  });

  it('a failed read says the search failed, never "No order matches"', async () => {
    getOrders.mockReset();
    getOrders.mockRejectedValue(new Error('503'));
    await search('DHN-2611-0042');
    expect(await screen.findByText('Could not search orders - try again')).toBeInTheDocument();
    expect(screen.queryByText('No order matches')).not.toBeInTheDocument();
  });
});
