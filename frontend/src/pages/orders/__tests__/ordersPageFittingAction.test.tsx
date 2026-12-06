// ============================================================================
// DEC05-WORKSHOP-01 reachability: the fitting action is MOUNTED on the Orders
// detail and fed the order's workshop_job_id (the real OrdersPage, the real
// OrderFittingAction; only the API and heavy side cards are stubbed).
// Sales opens the order -> the action is there for a PENDING unconfirmed job;
// Workshop staff opening the same order never see it; a refused save keeps the
// action and says why.
// ============================================================================
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach } from 'vitest';

const { getOrders, getOrder, getJob, updateFittingDetails, toastError, markReady, row } = vi.hoisted(() => ({
  markReady: vi.fn(),
  getOrders: vi.fn(),
  getOrder: vi.fn(),
  getJob: vi.fn(),
  updateFittingDetails: vi.fn(),
  toastError: vi.fn(),
  row: {
    id: 'ord-fit-1',
    orderNumber: 'ORD-FIT-1',
    customerName: 'Fitting Buyer',
    customerPhone: '9000000111',
    orderStatus: 'CONFIRMED',
    paymentStatus: 'PARTIAL',
    grandTotal: 3000,
    balanceDue: 1500,
    items: [],
    createdAt: '2026-12-05T10:00:00',
    // Passed through unrenamed by order_to_frontend (no key_map entry).
    workshop_job_id: 'job-fit-1',
  },
}));

let currentUser: Record<string, unknown> = {};
vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({ user: currentUser, hasRole: () => false }),
}));
vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: toastError, info: vi.fn(), warning: vi.fn() }),
}));
vi.mock('../../../services/api', () => ({
  orderApi: {
    getOrders: (...a: unknown[]) => getOrders(...a),
    getOrder: (...a: unknown[]) => getOrder(...a),
    markReady: (...a: unknown[]) => markReady(...a),
  },
}));
vi.mock('../../../services/api/sales', () => ({
  workshopApi: {
    getJob: (...a: unknown[]) => getJob(...a),
    updateFittingDetails: (...a: unknown[]) => updateFittingDetails(...a),
  },
}));
vi.mock('../../../services/api/marketing', () => ({ marketingApi: {} }));
vi.mock('../../../services/api/printDocuments', () => ({ printDocumentsApi: {} }));
vi.mock('../../../components/orders/OrderNotificationTracker', () => ({ OrderNotificationTracker: () => null }));
vi.mock('../../../components/orders/OrderStatusTimeline', () => ({ OrderStatusTimeline: () => null }));
vi.mock('../../../components/orders/OrderShippingCard', () => ({ OrderShippingCard: () => null }));
vi.mock('../../../components/orders/OnlineOrderFacts', () => ({ OnlineOrderFacts: () => null }));
vi.mock('../../../components/orders/OrderTrackingQR', () => ({ OrderTrackingQR: () => null }));
vi.mock('../../../components/pos/LensFittingFormModal', () => ({
  LensFittingFormModal: (p: { onSave: (v: unknown) => void }) => (
    <button type="button" onClick={() => p.onSave({ dia: '65', confirmed_by_sales: true })}>save-fitting</button>
  ),
}));

import OrdersPage from '../OrdersPage';

const ACTION = /confirm fitting details/i;

async function openOrderDetail() {
  render(
    <MemoryRouter initialEntries={['/orders']}>
      <OrdersPage />
    </MemoryRouter>,
  );
  fireEvent.click(await screen.findByRole('button', { name: /^view$/i }));
  expect(await screen.findByText('Order ORD-FIT-1')).toBeInTheDocument();
}

beforeEach(() => {
  getOrders.mockReset().mockResolvedValue({ orders: [row] });
  getOrder.mockReset().mockResolvedValue(row);
  getJob.mockReset().mockResolvedValue({ status: 'PENDING', fitting_details: null });
  updateFittingDetails.mockReset().mockResolvedValue({});
  toastError.mockReset();
  markReady.mockReset().mockResolvedValue({ status: 'READY' });
});

describe('Orders detail: Confirm fitting details is reachable', () => {
  it('Sales opens the order and finds the action for its PENDING unconfirmed job', async () => {
    currentUser = { id: 'u-s', activeRole: 'SALES_STAFF', roles: ['SALES_STAFF'], activeStoreId: 'S1' };
    await openOrderDetail();
    expect(await screen.findByRole('button', { name: ACTION })).toBeInTheDocument();
    expect(getJob).toHaveBeenCalledWith('job-fit-1');
  });

  it('Workshop staff opening the same order never see it', async () => {
    currentUser = { id: 'u-w', activeRole: 'WORKSHOP_STAFF', roles: ['WORKSHOP_STAFF'], activeStoreId: 'S1' };
    await openOrderDetail();
    await new Promise((r) => setTimeout(r, 20));
    expect(getJob).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: ACTION })).toBeNull();
  });

  it('a refused save keeps the action and shows the server reason', async () => {
    currentUser = { id: 'u-s', activeRole: 'SALES_STAFF', roles: ['SALES_STAFF'], activeStoreId: 'S1' };
    updateFittingDetails.mockRejectedValue(Object.assign(new Error('Job is already started'), { detail: 'Job is already started' }));
    await openOrderDetail();
    fireEvent.click(await screen.findByRole('button', { name: ACTION }));
    fireEvent.click(screen.getByText('save-fitting'));
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    expect(String(toastError.mock.calls[0][0])).toMatch(/already started|fitting details/i);
    expect(screen.getByRole('button', { name: ACTION })).toBeInTheDocument();
  });
});

// Codex B7-08 / review round 3: a CONFIRMED order the till did not hand over
// (balance due, later date, booked slot, home delivery) or whose hold was
// cleared after QC has a visible, guarded door to the Delivery Counter queue.
describe('Orders detail: Mark ready', () => {
  it('a counter role marks a CONFIRMED order ready through the server door', async () => {
    currentUser = { id: 'u-c', activeRole: 'CASHIER', roles: ['CASHIER'], activeStoreId: 'S1' };
    await openOrderDetail();
    fireEvent.click(await screen.findByRole('button', { name: /^mark ready$/i }));
    await waitFor(() => expect(markReady).toHaveBeenCalledWith('ord-fit-1'));
  });

  it('a refusal (job not QC-cleared) is shown as the server said it', async () => {
    currentUser = { id: 'u-c', activeRole: 'CASHIER', roles: ['CASHIER'], activeStoreId: 'S1' };
    markReady.mockRejectedValue(Object.assign(new Error('x'), { detail: 'Workshop job WS-1 has not passed QC' }));
    await openOrderDetail();
    fireEvent.click(await screen.findByRole('button', { name: /^mark ready$/i }));
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    expect(String(toastError.mock.calls.at(-1)?.[0])).toMatch(/not passed QC/);
  });

  it('a READY order and a role outside the handover roles get no Mark ready', async () => {
    currentUser = { id: 'u-c', activeRole: 'CASHIER', roles: ['CASHIER'], activeStoreId: 'S1' };
    getOrder.mockResolvedValue({ ...row, orderStatus: 'READY' });
    getOrders.mockResolvedValue({ orders: [{ ...row, orderStatus: 'READY' }] });
    await openOrderDetail();
    expect(screen.queryByRole('button', { name: /^mark ready$/i })).toBeNull();
  });

  it.each([
    ['an Rx hold', { rx_pending: true, fulfillment_hold: true }],
    ['a stock hold', { fulfillment_hold: true, stock_hold_reason: 'unit not claimed' }],
  ])('an order on %s shows Mark ready disabled and never calls the server', async (_label, hold) => {
    currentUser = { id: 'u-c', activeRole: 'CASHIER', roles: ['CASHIER'], activeStoreId: 'S1' };
    getOrder.mockResolvedValue({ ...row, ...hold });
    getOrders.mockResolvedValue({ orders: [{ ...row, ...hold }] });
    await openOrderDetail();
    const button = await screen.findByRole('button', { name: /^mark ready$/i });
    expect(button).toBeDisabled();
    expect(button.getAttribute('title')).toMatch(/clear the hold before marking it ready/);
    fireEvent.click(button);
    await new Promise((r) => setTimeout(r, 20));
    expect(markReady).not.toHaveBeenCalled();
  });

  // Residual r3: an order that needs the lab with NO workshop job would pass
  // /ready's linked-job QC gate un-QC'd. The server refuses it; the screen
  // never offers it.
  it.each([
    ['no workshop job', null],
    // Residual rr4: its only job was CANCELLED -- the pointer is still set, but
    // the QC gate skips a cancelled job, so the server says it needs one first.
    ['only a cancelled workshop job', 'J-cancelled'],
  ])('a lens order with %s shows Mark ready disabled and never calls the server', async (_label, jobId) => {
    currentUser = { id: 'u-c', activeRole: 'CASHIER', roles: ['CASHIER'], activeStoreId: 'S1' };
    const jobless = { ...row, needsWorkshopJobFirst: true, workshop_job_id: jobId };
    getOrder.mockResolvedValue(jobless);
    getOrders.mockResolvedValue({ orders: [jobless] });
    await openOrderDetail();
    const button = await screen.findByRole('button', { name: /^mark ready$/i });
    expect(button).toBeDisabled();
    expect(button.getAttribute('title')).toMatch(/no live workshop job/);
    fireEvent.click(button);
    await new Promise((r) => setTimeout(r, 20));
    expect(markReady).not.toHaveBeenCalled();
  });

  it('a no-lens order with no job (needsWorkshopJobFirst false) keeps Mark ready enabled', async () => {
    currentUser = { id: 'u-c', activeRole: 'CASHIER', roles: ['CASHIER'], activeStoreId: 'S1' };
    const noLens = { ...row, needsWorkshopJobFirst: false, workshop_job_id: null };
    getOrder.mockResolvedValue(noLens);
    getOrders.mockResolvedValue({ orders: [noLens] });
    await openOrderDetail();
    const button = await screen.findByRole('button', { name: /^mark ready$/i });
    expect(button).not.toBeDisabled();
    fireEvent.click(button);
    await waitFor(() => expect(markReady).toHaveBeenCalledWith('ord-fit-1'));
  });

  it('an optometrist (not a handover role) never sees it', async () => {
    currentUser = { id: 'u-o', activeRole: 'OPTOMETRIST', roles: ['OPTOMETRIST'], activeStoreId: 'S1' };
    await openOrderDetail();
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByRole('button', { name: /^mark ready$/i })).toBeNull();
  });
});
