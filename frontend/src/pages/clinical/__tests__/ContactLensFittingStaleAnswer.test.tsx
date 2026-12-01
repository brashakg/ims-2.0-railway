// ============================================================================
// PR #1451 review (same rule as the Customers page Rx panel): a fittings
// answer that arrives after staff moved to another customer is dropped.
// ============================================================================
import { render, screen, fireEvent, waitFor, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';

const getCustomers = vi.fn();
const getPrescriptions = vi.fn();
vi.mock('../../../services/api', () => ({
  customerApi: { getCustomers: (...a: unknown[]) => getCustomers(...a) },
  prescriptionApi: {
    getPrescriptions: (...a: unknown[]) => getPrescriptions(...a),
    createPrescription: vi.fn(),
    getPrintHtml: vi.fn(),
  },
}));
vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({ user: { id: 'u1', name: 'Dr Rao', roles: ['OPTOMETRIST'], activeStoreId: 'S1' } }),
}));
vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ error: () => {}, success: () => {}, warning: () => {}, info: () => {} }),
}));

import { ContactLensFittingPage } from '../ContactLensFittingPage';

const fitting = (brand: string) => ({
  prescription_id: `cl-${brand}`, rx_kind: 'CONTACT_LENS', test_date: '2026-08-12T00:00:00',
  cl_brand: brand, modality: 'MONTHLY',
  cl_right: { cl_power: -1, base_curve: 8.6, diameter: 14.2 },
  cl_left: { cl_power: -1, base_curve: 8.6, diameter: 14.2 },
});

async function pick(name: RegExp) {
  fireEvent.change(screen.getByPlaceholderText(/Search customer/), { target: { value: 'x' } });
  fireEvent.click(screen.getByRole('button', { name: /Search/ }));
  fireEvent.click(await screen.findByRole('button', { name }));
}

let late: { resolve: (v: unknown) => void; reject: (e: unknown) => void };
beforeEach(() => {
  vi.clearAllMocks();
  getCustomers.mockResolvedValue({
    customers: [{ id: 'cA', name: 'Asha First', mobile: '9000000201' },
                { id: 'cB', name: 'Bina Second', mobile: '9000000002' }],
  });
  getPrescriptions.mockImplementation((id: string) => id === 'cA'
    ? new Promise((resolve, reject) => { late = { resolve, reject }; })
    : Promise.resolve({ prescriptions: [fitting('Brand-B')] }));
});

describe('contact-lens fittings ignore answers for a customer no longer on screen', () => {
  it('late failure for A leaves B list intact', async () => {
    render(<ContactLensFittingPage />);
    await pick(/Asha First/);
    await pick(/Bina Second/);
    await waitFor(() => expect(screen.getByText('Brand-B')).toBeTruthy());
    await act(async () => { late.reject(new Error('read failed')); });
    expect(screen.queryByText('Could not load contact-lens fittings')).toBeNull();
    expect(screen.getByText('Brand-B')).toBeTruthy();
  });

  it('late success for A does not replace B list', async () => {
    render(<ContactLensFittingPage />);
    await pick(/Asha First/);
    await pick(/Bina Second/);
    await waitFor(() => expect(screen.getByText('Brand-B')).toBeTruthy());
    await act(async () => { late.resolve({ prescriptions: [fitting('Brand-A')] }); });
    expect(screen.queryByText('Brand-A')).toBeNull();
    expect(screen.getByText('Brand-B')).toBeTruthy();
  });
});
