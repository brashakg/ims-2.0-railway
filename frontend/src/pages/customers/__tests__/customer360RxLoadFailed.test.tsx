// ============================================================================
// F-1430-E (D115 pattern): Customer 360's Prescriptions tab never shows
// "No prescriptions recorded." when the Rx history could not be read.
// ============================================================================
import { render, screen, fireEvent } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({ user: { id: 'u-1', roles: ['STORE_MANAGER'] }, hasRole: () => false }),
}));
vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() }),
}));
const fetchCustomerOrders = vi.hoisted(() => vi.fn());
const getPrescriptions = vi.hoisted(() => vi.fn());
vi.mock('../../../hooks/useCustomerDues', () => ({ fetchCustomerOrders }));
vi.mock('../../../services/api', () => ({
  customerApi: {
    getCustomer: vi.fn().mockResolvedValue({
      customer_id: 'C1', name: 'Asha', phone: '9', created_at: '2024-01-01', store_id: 'S1',
    }),
    getCustomers: vi.fn(),
    updateCustomer: vi.fn(),
  },
  prescriptionApi: { getPrescriptions },
}));
vi.mock('../../../services/api/loyalty', () => ({
  loyaltyApi: { getAccount: vi.fn().mockRejectedValue(new Error('not enrolled')) },
}));
vi.mock('../../../services/api/marketing', () => ({
  marketingApi: { getNpsDashboard: vi.fn().mockResolvedValue({ responses: [] }) },
}));
vi.mock('../../../components/customers/StoreCreditLedgerCard', () => ({ default: () => null }));
vi.mock('../../../components/customers/VipInterveneModal', () => ({ VipInterveneModal: () => null }));
vi.mock('../../../components/customers/CustomerTagsPanel', () => ({ CustomerTagsPanel: () => null }));
vi.mock('../../../components/clinical/PrescriptionVersionsEditor', () => ({ PrescriptionVersionsEditor: () => null }));
vi.mock('../../../components/clinical/PrescriptionHistoryModal', () => ({ PrescriptionHistoryModal: () => null }));

import { Customer360Dashboard } from '../Customer360Dashboard';

async function openRxTab() {
  render(
    <MemoryRouter initialEntries={['/customers/C1/360']}>
      <Routes>
        <Route path="/customers/:customerId/360" element={<Customer360Dashboard />} />
      </Routes>
    </MemoryRouter>,
  );
  fireEvent.click(await screen.findByRole('button', { name: /prescriptions/i }));
}

beforeEach(() => {
  vi.clearAllMocks();
  fetchCustomerOrders.mockResolvedValue([]);
});

describe('Customer 360 Prescriptions tab', () => {
  it('a failed Rx read says Could not load with Retry, never "No prescriptions recorded."', async () => {
    getPrescriptions
      .mockRejectedValueOnce(Object.assign(new Error('Prescriptions could not be loaded'), { status: 503 }))
      .mockResolvedValue({ prescriptions: [] });
    await openRxTab();
    expect(await screen.findByText('Could not load prescriptions')).toBeInTheDocument();
    expect(screen.queryByText('No prescriptions recorded.')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await openRxTabAfterReload();
    expect(await screen.findByText('No prescriptions recorded.')).toBeInTheDocument();
  });
});

// Retry reloads the whole customer (the page shows its spinner), so the tab
// is re-selected once the reload lands.
async function openRxTabAfterReload() {
  const tab = await screen.findByRole('button', { name: /prescriptions/i });
  fireEvent.click(tab);
}
