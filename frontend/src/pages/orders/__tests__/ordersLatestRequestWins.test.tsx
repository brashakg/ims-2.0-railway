// ============================================================================
// Orders list: the latest request wins (PR 1427 review R2-A)
// ============================================================================
// Manager opens page 2, then picks Cancelled before page 2's answer arrives.
// The newer Cancelled answer lands first; the older unfiltered page-2 answer
// lands last. It must NOT replace the Cancelled rows, total or spinner.

import { render, screen, fireEvent, waitFor, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { MemoryRouter } from 'react-router-dom';

const { getOrders } = vi.hoisted(() => ({ getOrders: vi.fn() }));

vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({
    user: { id: 'u-1', name: 'Asha', activeStoreId: 'BV-BOK-01', roles: ['STORE_MANAGER'], activeRole: 'STORE_MANAGER' },
    hasRole: () => true,
  }),
}));
vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() }),
}));
vi.mock('../../../services/api', () => ({ orderApi: { getOrders, getOrder: vi.fn() } }));
vi.mock('../../../services/api/marketing', () => ({ marketingApi: {} }));
vi.mock('../../../services/api/printDocuments', () => ({ printDocumentsApi: {} }));
vi.mock('../../../components/common/Pagination', () => ({
  Pagination: ({ totalItems, onPageChange }: { totalItems: number; onPageChange: (p: number) => void }) => (
    <div>
      <span data-testid="total">{totalItems}</span>
      <button onClick={() => onPageChange(2)}>page 2</button>
    </div>
  ),
}));

import { OrdersPage } from '../OrdersPage';

const row = (n: number, status: string) => ({
  id: `o-${status}-${n}`,
  orderNumber: `${status === 'CANCELLED' ? 'CXL' : 'ORD'}-${String(n).padStart(4, '0')}`,
  customerName: `Customer ${n}`,
  orderStatus: status,
  paymentStatus: 'PAID',
  grandTotal: 1000,
  amountPaid: 1000,
  balanceDue: 0,
  items: [],
  createdAt: '2026-11-10T10:00:00Z',
});

type Params = { skip?: number; limit?: number; status?: string };
const page = (p: Params, total: number) => {
  const status = p.status || 'CONFIRMED';
  const rows = Array.from({ length: Math.min(p.limit ?? 50, 3) }, (_, i) => row((p.skip ?? 0) + i, status));
  return { orders: rows, data: rows, pagination: { total, page: 1, page_size: p.limit ?? 50 } };
};

beforeEach(() => getOrders.mockReset());

describe('Orders list: a delayed older response never overwrites the newer filter', () => {
  it('keeps the Cancelled rows and total when the earlier page-2 reply lands last', async () => {
    const held: Array<() => void> = [];
    getOrders.mockImplementation((p: Params = {}) => {
      if (!p.skip && !p.status) return Promise.resolve(page(p, 5055)); // first load
      if (p.status === 'CANCELLED' && !p.skip) return Promise.resolve(page(p, 7));
      // everything else (unfiltered page 2, and the transient Cancelled+skip50) is held
      return new Promise((resolve) => held.push(() => resolve(page(p, p.status ? 7 : 5055))));
    });

    render(
      <MemoryRouter>
        <OrdersPage />
      </MemoryRouter>,
    );
    expect(await screen.findByText('ORD-0000')).toBeInTheDocument();

    fireEvent.click(screen.getByText('page 2'));
    await waitFor(() => expect(held.length).toBe(1));

    fireEvent.change(screen.getByTitle('Filter orders by status'), { target: { value: 'CANCELLED' } });
    expect(await screen.findByText('CXL-0000')).toBeInTheDocument();
    expect(screen.getByTestId('total').textContent).toBe('7');

    // Deliver every held (older) reply now.
    await act(async () => {
      held.splice(0).forEach((r) => r());
      await new Promise((r) => setTimeout(r, 0));
    });

    expect(screen.getByText('CXL-0000')).toBeInTheDocument();
    expect(screen.queryByText('ORD-0050')).not.toBeInTheDocument();
    expect(screen.getByTestId('total').textContent).toBe('7');
  });

  it('an older reply that FAILS after the newer one succeeded shows no error and keeps the rows', async () => {
    const held: Array<() => void> = [];
    getOrders.mockImplementation((p: Params = {}) => {
      if (!p.skip && !p.status) return Promise.resolve(page(p, 5055));
      if (p.status === 'CANCELLED' && !p.skip) return Promise.resolve(page(p, 7));
      return new Promise((_, reject) => held.push(() => reject(new Error('503'))));
    });
    render(
      <MemoryRouter>
        <OrdersPage />
      </MemoryRouter>,
    );
    expect(await screen.findByText('ORD-0000')).toBeInTheDocument();
    fireEvent.click(screen.getByText('page 2'));
    await waitFor(() => expect(held.length).toBe(1));
    fireEvent.change(screen.getByTitle('Filter orders by status'), { target: { value: 'CANCELLED' } });
    expect(await screen.findByText('CXL-0000')).toBeInTheDocument();
    await act(async () => {
      held.splice(0).forEach((r) => r());
      await new Promise((r) => setTimeout(r, 0));
    });
    expect(screen.queryByText(/Failed to load orders/)).not.toBeInTheDocument();
    expect(screen.getByText('CXL-0000')).toBeInTheDocument();
    expect(screen.getByTestId('total').textContent).toBe('7');
  });
});
