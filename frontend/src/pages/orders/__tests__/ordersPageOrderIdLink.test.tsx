// ============================================================================
// IMS 2.0 - The Ctrl+K palette opens an order at /orders?order_id=<id>. The
// Orders page must show that order, not "No orders found" (F-1427-K follow-up).
// Fixture is camelCase ONLY: GET /orders returns the renamed Order DTO.
// ============================================================================

import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach } from 'vitest';


const { getOrders, getOrder, linkedRow, otherRow } = vi.hoisted(() => {
  const linkedRow = {
    id: 'c8ea8624-0e6e-44c6-8a31-fe433a641b68',
    orderNumber: 'ORD-AUDTA-2026-V9031A',
    customerName: 'Palette Buyer',
    customerPhone: '9000090310',
    orderStatus: 'DELIVERED',
    paymentStatus: 'PAID',
    grandTotal: 1000,
    items: [],
    createdAt: '2026-10-20T10:00:00',
  };
  const otherRow = {
    id: 'other-order-id',
    orderNumber: 'ORD-OTHER-1',
    customerName: 'Someone Else',
    customerPhone: '9000000001',
    orderStatus: 'DELIVERED',
    paymentStatus: 'PAID',
    grandTotal: 500,
    items: [],
    createdAt: '2026-11-30T10:00:00',
  };
  return { getOrders: vi.fn(), getOrder: vi.fn(), linkedRow, otherRow };
});

vi.mock('../../../services/api', () => ({
  orderApi: {
    getOrders: (...a: unknown[]) => getOrders(...a),
    getOrder: (...a: unknown[]) => getOrder(...a),
  },
}));
vi.mock('../../../services/api/marketing', () => ({ marketingApi: {} }));
vi.mock('../../../services/api/printDocuments', () => ({ printDocumentsApi: {} }));
vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() }),
}));
vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({ user: { roles: ['STORE_MANAGER'], activeStoreId: 'S1' }, hasRole: () => true }),
}));

import OrdersPage from '../OrdersPage';
// The real rejection the api client produces (buildApiError), not a raw axios error.
import { ApiError } from '../../../services/api/client';

const ORDER_ID = linkedRow.id;

function openLink() {
  render(
    <MemoryRouter initialEntries={[`/orders?order_id=${ORDER_ID}`]}>
      <OrdersPage />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  getOrders.mockReset();
  getOrder.mockReset();
  getOrders.mockResolvedValue({ orders: [linkedRow, otherRow] });
  getOrder.mockResolvedValue({});
});

describe('Orders page opened from the Ctrl+K palette link', () => {
  it('shows the order named by ?order_id=<id> and only that order', async () => {
    openLink();
    expect((await screen.findAllByText('ORD-AUDTA-2026-V9031A')).length).toBeGreaterThan(0);
    expect(screen.queryByText('No orders found matching your search')).toBeNull();
    expect(screen.queryByText('ORD-OTHER-1')).toBeNull();
  });

  // The loaded list is the store's newest slice (30 days for non-admins): an
  // older order is not in it, but GET /orders/{id} returns it.
  it('an order outside the loaded list is read by its id and shown', async () => {
    getOrders.mockResolvedValue({ orders: [otherRow] });
    getOrder.mockResolvedValue(linkedRow);
    openLink();
    expect((await screen.findAllByText('ORD-AUDTA-2026-V9031A')).length).toBeGreaterThan(0);
    expect(getOrder).toHaveBeenCalledWith(ORDER_ID);
    expect(screen.queryByText('No orders found matching your search')).toBeNull();
    expect(screen.queryByText('ORD-OTHER-1')).toBeNull();
  });

  it('an id the server does not know (404) says the order was not found', async () => {
    getOrders.mockResolvedValue({ orders: [otherRow] });
    getOrder.mockRejectedValue(new ApiError('Order not found', { status: 404 }));
    openLink();
    expect(await screen.findByText(/Order not found/)).toBeInTheDocument();
    expect(screen.queryByText('No orders found matching your search')).toBeNull();
  });

  it('a failed single-order read says it could not load the order', async () => {
    getOrders.mockResolvedValue({ orders: [otherRow] });
    getOrder.mockRejectedValue(new ApiError('Server error', { status: 500 }));
    openLink();
    expect(await screen.findByText('Could not load this order')).toBeInTheDocument();
    expect(screen.queryByText('No orders found matching your search')).toBeNull();
  });

  it('a 200 that is not the order (no-database stub {id}) is a failed read, not the order', async () => {
    getOrders.mockResolvedValue({ orders: [otherRow] });
    getOrder.mockResolvedValue({ id: ORDER_ID });
    openLink();
    expect(await screen.findByText('Could not load this order')).toBeInTheDocument();
    expect(screen.queryByText('No orders found matching your search')).toBeNull();
  });

  it('a failed list read with the linked order readable still shows that order', async () => {
    getOrders.mockRejectedValue(new Error('down'));
    getOrder.mockResolvedValue(linkedRow);
    openLink();
    expect((await screen.findAllByText('ORD-AUDTA-2026-V9031A')).length).toBeGreaterThan(0);
    expect(screen.getByText('Failed to load orders. Please try again.')).toBeInTheDocument();
    expect(screen.queryByText('No orders found matching your search')).toBeNull();
  });

  it('a failed list read without a link is not painted as "No orders"', async () => {
    getOrders.mockRejectedValue(new Error('down'));
    render(
      <MemoryRouter initialEntries={['/orders']}>
        <OrdersPage />
      </MemoryRouter>,
    );
    expect(await screen.findByText('Failed to load orders. Please try again.')).toBeInTheDocument();
    expect(screen.queryByText('No orders yet')).toBeNull();
  });
});
