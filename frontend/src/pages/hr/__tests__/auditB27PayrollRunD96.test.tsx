// ============================================================================
// Decision D96 (#1415) - Payroll Run never hides a failed read
// ============================================================================
// A failed statutory-summary read used to remove the summary card (reads as
// "nothing to declare"); a failed salary-setup read used to leave configs = []
// with no way back but a page reload. Now each says so with Retry, and while
// the salary setup is unread Run and Preview are not offered.
//
// Every test drives the REAL page with only the API, auth and toast mocked.

import { render, screen, fireEvent } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({ user: { id: 'admin-1', name: 'ZZ Admin', roles: ['ADMIN'], activeStoreId: 'ZZ-STORE' } }),
}));
const toast = { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() };
vi.mock('../../../context/ToastContext', () => ({ useToast: () => toast }));

const payrollApi = {
  listConfigs: vi.fn(),
  listRunRows: vi.fn(),
  getSummary: vi.fn(),
  runPayroll: vi.fn(),
};
vi.mock('../../../services/api/payroll', () => ({
  payrollApi: new Proxy({}, { get: (_t, k: string) => (payrollApi as Record<string, unknown>)[k] }),
  grossOf: (c: { basic?: number; hra?: number }) => (c.basic || 0) + (c.hra || 0),
}));
vi.mock('../../../services/api/entities', () => ({
  entitiesApi: { list: vi.fn(async () => ({ entities: [], total: 0 })) },
}));

import { PayrollRunPage } from '../PayrollRunPage';

const CONFIG = { employee_id: 'EMP-1', basic: 15000, hra: 5000 };
const SUMMARY = {
  count: 1, pf_total_payable: 3000, esi_total_payable: 150, professional_tax: 200,
  tds: 0, net: 17000, employer_cost: 21500,
};
const unavailable = () => new Error('Payroll operation failed. Please try again.');

beforeEach(() => {
  vi.clearAllMocks();
  payrollApi.listConfigs.mockResolvedValue({ configs: [CONFIG], total: 1 });
  payrollApi.listRunRows.mockResolvedValue({ rows: [], total: 0, totals: {} });
  payrollApi.getSummary.mockResolvedValue({ summary: SUMMARY });
  payrollApi.runPayroll.mockResolvedValue({ rows: [], totals: { net: 17000 }, count: 1 });
});
afterEach(() => vi.restoreAllMocks());

describe('D96 statutory summary', () => {
  it('a failed read says so in place of the summary, and Retry loads it', async () => {
    payrollApi.getSummary.mockRejectedValueOnce(unavailable());
    render(<PayrollRunPage />);
    expect(await screen.findByText(/Statutory summary could not be loaded/)).toBeInTheDocument();
    expect(screen.queryByText(/PF payable/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByText(/PF payable/)).toBeInTheDocument();
    expect(screen.queryByText(/Statutory summary could not be loaded/)).not.toBeInTheDocument();
  });

  it('a healthy read shows the summary with no warning', async () => {
    render(<PayrollRunPage />);
    expect(await screen.findByText(/PF payable/)).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });
});

describe('D96 salary setup', () => {
  it('a failed read says so, offers Retry and no Run or Preview; Retry restores them', async () => {
    payrollApi.listConfigs.mockRejectedValueOnce(unavailable());
    render(<PayrollRunPage />);
    expect(await screen.findByText(/Salary setup could not be loaded/)).toBeInTheDocument();
    expect(screen.queryByText(/No salary configs in scope/)).not.toBeInTheDocument();
    expect(screen.queryByText(/0 employees/)).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Preview' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Run \(save draft\)/ })).not.toBeInTheDocument();
    expect(payrollApi.runPayroll).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByRole('button', { name: 'Preview' })).toBeInTheDocument();
    expect(screen.getByText(/1 employee$/)).toBeInTheDocument();
    expect(screen.queryByText(/Salary setup could not be loaded/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Preview' }));
    expect(payrollApi.runPayroll).toHaveBeenCalledTimes(1);
  });

  it('a genuinely empty setup still says none are in scope', async () => {
    payrollApi.listConfigs.mockResolvedValue({ configs: [], total: 0 });
    render(<PayrollRunPage />);
    expect(await screen.findByText(/No salary configs in scope/)).toBeInTheDocument();
    expect(screen.queryByText(/Salary setup could not be loaded/)).not.toBeInTheDocument();
  });
});
