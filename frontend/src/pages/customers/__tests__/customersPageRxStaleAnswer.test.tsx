// ============================================================================
// PR #1451 review: on the Customers page an Rx answer (failure OR success)
// that arrives after staff moved to another customer must not land on the new
// customer's panel, and Retry must reload the customer on screen.
// ============================================================================
import { render, screen, fireEvent, waitFor, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { MemoryRouter } from 'react-router-dom';

vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({
    user: { id: 'u-1', name: 'Meena', activeStoreId: 'BV-BOK-01', roles: ['SUPERADMIN'] },
    hasRole: () => true,
  }),
}));
vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() }),
}));

const getPrescriptions = vi.hoisted(() => vi.fn());
const { CUSTOMERS } = vi.hoisted(() => ({
  CUSTOMERS: [
    { customer_id: 'cA', name: 'Asha First', mobile: '9000000201', phone: '9000000201',
      customer_type: 'B2C', customerType: 'B2C', patients: [{ patient_id: 'pA', name: 'Ravi Kid' }] },
    { customer_id: 'cB', name: 'Bina Second', mobile: '9000000002', phone: '9000000002',
      customer_type: 'B2C', customerType: 'B2C', patients: [{ patient_id: 'pB', name: 'Mohan Kid' }] },
  ],
}));

vi.mock('../../../services/api', () => ({
  customerApi: { getCustomers: vi.fn().mockResolvedValue({ customers: CUSTOMERS }) },
  prescriptionApi: { getPrescriptions },
  orderApi: { getOrders: vi.fn().mockResolvedValue({ orders: [] }) },
}));
vi.mock('../../../services/api/loyalty', () => ({
  loyaltyApi: { getAccount: vi.fn().mockResolvedValue({ account: null }) },
}));
vi.mock('../../../components/customers/AddCustomerModal', () => ({ AddCustomerModal: () => null }));
vi.mock('../../../components/common/AutoSearch', () => ({ AutoSearch: () => null }));
vi.mock('../../../components/common/Pagination', () => ({ Pagination: () => null }));
vi.mock('../../../components/crm/CustomerPurchaseHistory', () => ({ CustomerPurchaseHistory: () => null }));
vi.mock('../../../components/crm/PrescriptionQRCode', () => ({
  PrescriptionQRCode: ({ prescription }: { prescription: { id: string } }) => <div>QR {prescription.id}</div>,
}));
vi.mock('../../../components/pos/PrescriptionForm', () => ({ PrescriptionForm: () => null }));

import { CustomersPage } from '../CustomersPage';

const rx = (id: string) => ({ id, testDate: '2026-11-01', optometristName: 'Dr X' });

function deferred<T>() {
  let resolve!: (v: T) => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

async function openAThenB() {
  render(<MemoryRouter><CustomersPage /></MemoryRouter>);
  fireEvent.click(await screen.findByRole('button', { name: /Asha First/ }));
  await waitFor(() => expect(getPrescriptions).toHaveBeenCalledWith('pA'));
  fireEvent.click(screen.getByRole('button', { name: 'Back to customer list' }));
  fireEvent.click(await screen.findByRole('button', { name: /Bina Second/ }));
  expect(await screen.findByText('QR rx-B')).toBeInTheDocument();
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe('CustomersPage Rx panel ignores answers for a customer no longer on screen', () => {
  it('a late FAILURE for the previous customer does not show Could not load, and Retry never loads the other Rx', async () => {
    const late = deferred<unknown>();
    getPrescriptions.mockImplementation((pid: string) =>
      pid === 'pA' ? late.promise : Promise.resolve({ prescriptions: [rx('rx-B')] }));
    await openAThenB();
    await act(async () => { late.reject(Object.assign(new Error('read failed'), { status: 503 })); });
    expect(screen.queryByText('Could not load prescriptions')).toBeNull();
    expect(screen.getByText('QR rx-B')).toBeInTheDocument();
    expect(screen.queryByText('QR rx-A')).toBeNull();
  });

  it('a late SUCCESS for the previous customer does not replace the new customer Rx', async () => {
    const late = deferred<unknown>();
    getPrescriptions.mockImplementation((pid: string) =>
      pid === 'pA' ? late.promise : Promise.resolve({ prescriptions: [rx('rx-B')] }));
    await openAThenB();
    await act(async () => { late.resolve({ prescriptions: [rx('rx-A')] }); });
    expect(screen.getByText('QR rx-B')).toBeInTheDocument();
    expect(screen.queryByText('QR rx-A')).toBeNull();
  });

  it('Retry after a failure for the customer on screen reloads that customer', async () => {
    getPrescriptions
      .mockRejectedValueOnce(Object.assign(new Error('read failed'), { status: 503 }))
      .mockResolvedValue({ prescriptions: [rx('rx-B')] });
    render(<MemoryRouter><CustomersPage /></MemoryRouter>);
    fireEvent.click(await screen.findByRole('button', { name: /Bina Second/ }));
    expect(await screen.findByText('Could not load prescriptions')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByText('QR rx-B')).toBeInTheDocument();
    expect(getPrescriptions).toHaveBeenLastCalledWith('pB');
  });
});
