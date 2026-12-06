// ============================================================================
// DELIVERY-WA-WORDING (Codex re-audit 2026-12-05): with dispatch OFF nothing
// leaves the building, so the completion screen may say a message was QUEUED,
// never that it was SENT.
// ============================================================================
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import { describe, it, expect, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';

vi.mock('../../../../context/AuthContext', () => ({
  useAuth: () => ({ user: { id: 'u-1', activeStoreId: 'BV-BOK-01', roles: ['CASHIER'] } }),
}));
vi.mock('../../../../services/api/client', () => ({ default: { get: vi.fn() } }));
vi.mock('../../../../services/api/sales', () => ({
  orderApi: {
    getOrder: () => Promise.resolve({
      id: 'o-1', orderNumber: 'ORD-1', storeId: 'BV-BOK-01', customerName: 'Asha Verma',
      customerPhone: '9876543210', grandTotal: 1000, amountPaid: 1000, balanceDue: 0, items: [],
    }),
  },
  workshopApi: { getJob: () => Promise.resolve({}) },
}));
const sendNotification = vi.fn().mockResolvedValue({});
vi.mock('../../../../services/api/marketing', () => ({
  marketingApi: { sendNotification: (...a: unknown[]) => sendNotification(...a), sendReviewRequest: vi.fn() },
}));
vi.mock('../../../../services/api/incentive', () => ({
  incentiveApi: { listDaily: () => Promise.resolve({ items: [] }), getMtd: () => Promise.resolve({ items: [] }) },
}));
vi.mock('../../../../services/api/walkouts', () => ({
  walkoutsApi: { dashboardPerStaff: () => Promise.resolve({ items: [] }) },
}));
vi.mock('../../../../components/print/storeIdentity', () => ({
  resolveStoreIdentity: () => Promise.resolve({ store: { storeName: 'BV Bokaro', storeCode: 'BV-BOK-01' }, entity: {} }),
}));
vi.mock('../../../../components/print/WorkshopJobCardPrint', () => ({ WorkshopJobCardPrint: () => null }));

import { CounterCompleteScreen, SaleCompleteScreen } from '../SaleCompleteScreen';

describe('completion sends say queued, never sent', () => {
  it('an automatic delivery message reads as queued, and so does a manual send', async () => {
    // A sale handed over at the till (general counter, D157 Billing take-away):
    // the server queued ORDER_DELIVERED, and "Queue again" is that same text.
    render(<MemoryRouter><CounterCompleteScreen orderId="o-1" delivered /></MemoryRouter>);
    await screen.findByText(/Asha Verma/);
    expect(screen.getByText('Queued automatically - Queue again')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /WhatsApp tax invoice/i }));
    await waitFor(() => expect(sendNotification).toHaveBeenCalledTimes(1));
    expect(sendNotification.mock.calls[0][0].template_id).toBe('ORDER_DELIVERED');
    expect(await screen.findByText('Queued - Queue again')).toBeTruthy();
    expect(screen.queryByText(/\bSent\b/)).toBeNull();
  });

  it('an open Billing sale claims nothing was queued', async () => {
    render(<MemoryRouter><SaleCompleteScreen orderId="o-1" /></MemoryRouter>);
    await screen.findByText(/Asha Verma/);
    expect(screen.queryByText('Queued automatically - Queue again')).toBeNull();
  });
});
