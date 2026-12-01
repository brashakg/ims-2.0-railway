// ============================================================================
// IMS 2.0 - The Ctrl+K palette opens an order at /orders?order_id=<id>. The
// Orders page must show that order, not "No orders found" (F-1427-K follow-up).
// Fixture is camelCase ONLY: GET /orders returns the renamed Order DTO.
// ============================================================================

import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi } from 'vitest';

const ORDER_ID = vi.hoisted(() => 'c8ea8624-0e6e-44c6-8a31-fe433a641b68');

vi.mock('../../../services/api', () => ({
  orderApi: {
    getOrders: vi.fn().mockResolvedValue({
      orders: [
        {
          id: ORDER_ID,
          orderNumber: 'ORD-AUDTA-2026-V9031A',
          customerName: 'Palette Buyer',
          customerPhone: '9000090310',
          orderStatus: 'DELIVERED',
          paymentStatus: 'PAID',
          grandTotal: 1000,
          items: [],
          createdAt: '2026-11-30T10:00:00',
        },
        {
          id: 'other-order-id',
          orderNumber: 'ORD-OTHER-1',
          customerName: 'Someone Else',
          customerPhone: '9000000001',
          orderStatus: 'DELIVERED',
          paymentStatus: 'PAID',
          grandTotal: 500,
          items: [],
          createdAt: '2026-11-30T10:00:00',
        },
      ],
    }),
    getOrder: vi.fn().mockResolvedValue({}),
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

describe('Orders page opened from the Ctrl+K palette link', () => {
  it('shows the order named by ?order_id=<id> and only that order', async () => {
    render(
      <MemoryRouter initialEntries={[`/orders?order_id=${ORDER_ID}`]}>
        <OrdersPage />
      </MemoryRouter>,
    );
    expect((await screen.findAllByText('ORD-AUDTA-2026-V9031A')).length).toBeGreaterThan(0);
    expect(screen.queryByText('No orders found matching your search')).toBeNull();
    expect(screen.queryByText('ORD-OTHER-1')).toBeNull();
  });
});
