// ============================================================================
// F-1430-E (D115 pattern): an unreadable Rx history says "Could not load"
// ============================================================================
// GET /prescriptions?customer_id= and the progression route now answer 503 on
// a read fault. The screens used to swallow the failure into an empty list
// ("No prescriptions on file." / "No contact-lens fittings yet") -- a false
// statement about a patient's clinical history. They must clear the rows,
// say "Could not load", and offer Retry.

import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';

const getCustomers = vi.fn();
const getPrescriptions = vi.fn();
const getProgression = vi.fn();

vi.mock('../../../services/api', () => ({
  customerApi: { getCustomers: (...a: unknown[]) => getCustomers(...a) },
  prescriptionApi: {
    getPrescriptions: (...a: unknown[]) => getPrescriptions(...a),
    getProgression: (...a: unknown[]) => getProgression(...a),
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

import { PrescriptionHistoryModal } from '../PrescriptionHistoryModal';
import { ContactLensFittingPage } from '../../../pages/clinical/ContactLensFittingPage';

const down = () => Object.assign(new Error('Prescriptions could not be loaded; try again'), { status: 503 });
const RX = { id: 'RX-1', testDate: '2026-02-01T10:00:00', optometristName: 'Dr Rao' };

beforeEach(() => {
  getCustomers.mockReset();
  getPrescriptions.mockReset();
  getProgression.mockReset();
});

describe('Prescription history modal', () => {
  it('a failed list read shows Could not load with Retry, never "No prescriptions on file."', async () => {
    getPrescriptions.mockRejectedValueOnce(down()).mockResolvedValue({ prescriptions: [RX] });
    getProgression.mockResolvedValue({ deltas: [] });
    render(<PrescriptionHistoryModal customerId="c1" isOpen onClose={() => {}} />);
    expect(await screen.findByText('Could not load prescription history')).toBeTruthy();
    expect(screen.queryByText('No prescriptions on file.')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByText(/All prescriptions \(1\)/)).toBeTruthy();
    expect(screen.queryByText('Could not load prescription history')).toBeNull();
  });

  it('a failed progression read also fails the view (no silent "no change")', async () => {
    getPrescriptions.mockResolvedValue({ prescriptions: [RX] });
    getProgression.mockRejectedValue(down());
    render(<PrescriptionHistoryModal customerId="c1" isOpen onClose={() => {}} />);
    expect(await screen.findByText('Could not load prescription history')).toBeTruthy();
    expect(screen.queryByText(/All prescriptions/)).toBeNull();
  });

  it('a truly empty history still says so', async () => {
    getPrescriptions.mockResolvedValue({ prescriptions: [] });
    getProgression.mockResolvedValue({ deltas: [] });
    render(<PrescriptionHistoryModal customerId="c1" isOpen onClose={() => {}} />);
    expect(await screen.findByText('No prescriptions on file.')).toBeTruthy();
  });
});

describe('Contact-lens fittings list', () => {
  it('a failed read shows Could not load with Retry, never "No contact-lens fittings yet"', async () => {
    getCustomers.mockResolvedValue({ customers: [{ id: 'c1', name: 'Asha Kumari', mobile: '9000000001' }] });
    getPrescriptions.mockRejectedValueOnce(down()).mockResolvedValue({
      prescriptions: [{ prescription_id: 'cl-1', rx_kind: 'CONTACT_LENS', cl_brand: 'Acuvue Oasys',
        test_date: '2026-08-12T00:00:00', cl_right: {}, cl_left: {} }],
    });
    render(<ContactLensFittingPage />);
    fireEvent.change(screen.getByPlaceholderText(/Search customer/), { target: { value: 'Asha' } });
    fireEvent.click(screen.getByRole('button', { name: /Search/ }));
    fireEvent.click(await screen.findByRole('button', { name: /Asha Kumari/ }));
    expect(await screen.findByText('Could not load contact-lens fittings')).toBeTruthy();
    expect(screen.queryByText(/No contact-lens fittings yet/)).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(screen.getByText('Acuvue Oasys')).toBeTruthy());
  });
});
