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
const searchByPhone = vi.fn();
const getCustomers = vi.fn();
vi.mock('../../../services/api/customers', () => ({
  customerApi: {
    searchByPhone: (...a: unknown[]) => searchByPhone(...a),
    getCustomers: (...a: unknown[]) => getCustomers(...a),
  },
}));
const getOrders = vi.fn();
const searchOrders = vi.fn();
vi.mock('../../../services/api/sales', () => ({
  orderApi: {
    getOrders: (...a: unknown[]) => getOrders(...a),
    searchOrders: (...a: unknown[]) => searchOrders(...a),
  },
}));
const searchProducts = vi.fn();
vi.mock('../../../services/api/products', () => ({
  productApi: { getProducts: vi.fn().mockResolvedValue([]), searchProducts: (...a: unknown[]) => searchProducts(...a) },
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
  // GET /orders is the store's newest slice: the order is NOT in it (an older
  // order, or a store past 500 orders). Only the server search finds it.
  getOrders.mockReset();
  getOrders.mockResolvedValue({ orders: [], total: 0 });
  searchOrders.mockReset();
  searchOrders.mockImplementation(async (q: string) => ({
    orders: /zz-nope/i.test(q) ? [] : [wireRow],
  }));
  searchByPhone.mockReset();
  searchByPhone.mockResolvedValue([]);
  getCustomers.mockReset();
  getCustomers.mockResolvedValue([]);
  searchProducts.mockReset();
  searchProducts.mockResolvedValue([]);
});

async function search(query: string) {
  render(
    <MemoryRouter>
      <CommandPalette open onOpenChange={vi.fn()} />
    </MemoryRouter>,
  );
  const user = userEvent.setup();
  const input = await screen.findByRole('combobox');
  await user.type(input, query);
  return { user, input };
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

  it('asks the server search with the typed query, not the newest-orders slice', async () => {
    await search('BV-DHN-2611');
    expect(await screen.findByText('BV-DHN-2611-0042')).toBeInTheDocument();
    expect(searchOrders).toHaveBeenLastCalledWith('BV-DHN-2611');
    expect(getOrders).not.toHaveBeenCalled();
  });

  it('a 200 without an orders array is a failed read, not "No order matches"', async () => {
    searchOrders.mockReset();
    searchOrders.mockResolvedValue({ detail: 'odd body' });
    await search('BV-DHN-2611');
    expect(await screen.findByText('Could not search orders - try again')).toBeInTheDocument();
    expect(screen.queryByText('No order matches')).not.toBeInTheDocument();
  });

  it('a failed read says the search failed, never "No order matches"', async () => {
    searchOrders.mockReset();
    searchOrders.mockRejectedValue(new Error('503'));
    await search('DHN-2611-0042');
    expect(await screen.findByText('Could not search orders - try again')).toBeInTheDocument();
    expect(screen.queryByText('No order matches')).not.toBeInTheDocument();
  });
});

// PR #1448 review: a failed read in ANY group is not "no results", and rows
// from the previous query must never stay listed (and Enter-able) under a new one.
describe('CommandPalette failed reads and stale rows', () => {
  it('every read failing: no "No results" headline and each group says it could not search', async () => {
    searchOrders.mockReset();
    searchOrders.mockRejectedValue(new Error('down'));
    getCustomers.mockRejectedValue(new Error('down'));
    searchProducts.mockRejectedValue(new Error('down'));
    await search('ORD-AUDTB');
    expect(await screen.findByText('Could not search orders - try again')).toBeInTheDocument();
    expect(await screen.findByText('Could not search customers - try again')).toBeInTheDocument();
    expect(await screen.findByText('Could not search products - try again')).toBeInTheDocument();
    expect(screen.queryByText(/No results for/)).not.toBeInTheDocument();
    expect(screen.queryByText('No customer matches')).not.toBeInTheDocument();
    expect(screen.queryByText('No product matches')).not.toBeInTheDocument();
  });

  it('a failed phone lookup says so, never "No customer matches"', async () => {
    searchByPhone.mockRejectedValue(new Error('down'));
    await search('9000000201');
    expect(await screen.findByText('Could not search customers - try again')).toBeInTheDocument();
    expect(screen.queryByText('No customer matches')).not.toBeInTheDocument();
  });

  it('rows from the previous query are not listed while the new query is still reading', async () => {
    searchByPhone.mockResolvedValue([{ customer_id: 'c-old', name: 'Old Customer', phone: '9876501234' }]);
    const { user, input } = await search('98765012');
    expect(await screen.findByText('BV-DHN-2611-0042')).toBeInTheDocument();
    expect(screen.getByText('Old Customer')).toBeInTheDocument();
    // The next reads never answer (a hung / failing backend).
    const never = new Promise(() => {});
    searchOrders.mockReturnValue(never);
    getCustomers.mockReturnValue(never);
    searchProducts.mockReturnValue(never);
    await user.clear(input);
    await user.type(input, 'ORD-AUDTB');
    expect(await screen.findByText('Searching orders...')).toBeInTheDocument();
    expect(screen.getByText('Searching customers...')).toBeInTheDocument();
    expect(screen.queryByText('BV-DHN-2611-0042')).not.toBeInTheDocument();
    expect(screen.queryByText('Old Customer')).not.toBeInTheDocument();
  });
});
