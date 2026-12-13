// STORE-B11-01 (Customer 360 side): an unreadable store-credit ledger is
// "Unknown" with Retry, never Rs 0 / "No credit history.", and Redeem stays
// disabled until a real balance is read.
import { beforeEach, describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';

vi.mock('../../../context/AuthContext', () => ({ useAuth: () => ({ user: { roles: ['ADMIN'] } }) }));
vi.mock('../../../context/ToastContext', () => ({ useToast: () => ({ success: vi.fn(), error: vi.fn() }) }));
const ledger = vi.fn();
const issue = vi.fn();
vi.mock('../../../services/api/customers', () => ({
  customerApi: {
    getStoreCreditLedger: (...a: unknown[]) => ledger(...a),
    issueStoreCredit: (...a: unknown[]) => issue(...a),
    redeemStoreCredit: vi.fn(),
  },
}));

import { StoreCreditLedgerCard } from '../StoreCreditLedgerCard';

beforeEach(() => { ledger.mockReset(); issue.mockReset(); sessionStorage.clear(); });

describe('StoreCreditLedgerCard unreadable ledger', () => {
  it('shows Unknown + Retry (not Rs 0), keeps Redeem disabled, then recovers the same history', async () => {
    ledger.mockRejectedValueOnce(Object.assign(new Error('Service Unavailable'), { response: { status: 503 } }));
    ledger.mockResolvedValueOnce({
      balance: 1000,
      entries: [{ entry_id: 'E1', type: 'ISSUED', amount: 1000, delta: 1000, balance_after: 1000, reason: 'return CN-1' }],
    });
    render(<StoreCreditLedgerCard customerId="CUST-1" />);
    expect(await screen.findByRole('alert')).toHaveTextContent(/could not be loaded/i);
    expect(screen.getByText('Unknown')).toBeInTheDocument();
    expect(screen.queryByText('₹0')).toBeNull();
    expect(screen.queryByText(/No credit history/)).toBeNull();
    expect((screen.getByRole('button', { name: /Redeem/ }) as HTMLButtonElement).disabled).toBe(true);

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull());
    expect(screen.getAllByText('₹1,000').length).toBeGreaterThan(0);
    expect(screen.getByText('return CN-1')).toBeInTheDocument();
    expect((screen.getByRole('button', { name: /Redeem/ }) as HTMLButtonElement).disabled).toBe(false);
  });

  it('a known Rs 1,000 whose RELOAD fails (after an Issue) turns Unknown and blocks Redeem until re-read', async () => {
    const E1 = { entry_id: 'E1', type: 'ISSUED', amount: 1000, delta: 1000, balance_after: 1000, reason: 'return CN-1' };
    ledger.mockResolvedValueOnce({ balance: 1000, entries: [E1] });
    render(<StoreCreditLedgerCard customerId="CUST-3" />);
    await screen.findByText('return CN-1');
    const redeem = () => screen.getByRole('button', { name: /Redeem/ }) as HTMLButtonElement;
    expect(redeem().disabled).toBe(false); // a real, read balance can be spent

    // Issue Rs 50 succeeds; the ledger re-read that follows is unavailable.
    issue.mockResolvedValueOnce({});
    ledger.mockRejectedValueOnce(Object.assign(new Error('Service Unavailable'), { response: { status: 503 } }));
    fireEvent.click(screen.getByRole('button', { name: /Issue/ }));
    fireEvent.change(screen.getByPlaceholderText('Amount'), { target: { value: '50' } });
    fireEvent.click(screen.getByRole('button', { name: 'Confirm' }));

    expect(await screen.findByRole('alert')).toHaveTextContent(/could not be loaded/i);
    expect(issue).toHaveBeenCalledTimes(1);
    expect(screen.getByText('Unknown')).toBeInTheDocument();
    expect(screen.queryByText('₹1,000')).toBeNull(); // the stale figure is not shown as current
    expect(screen.queryByText('₹0')).toBeNull();
    expect(redeem().disabled).toBe(true); // spending stays blocked on an unknown balance

    ledger.mockResolvedValueOnce({
      balance: 1050,
      entries: [{ entry_id: 'E2', type: 'ISSUED', amount: 50, delta: 50, balance_after: 1050, reason: '' }, E1],
    });
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull());
    expect(screen.getAllByText('₹1,050').length).toBeGreaterThan(0);
    expect(redeem().disabled).toBe(false);
    expect(issue).toHaveBeenCalledTimes(1); // Retry is a read: nothing issued twice
  });

  it('a readable empty ledger is still a real Rs 0 with "No credit history."', async () => {
    ledger.mockResolvedValueOnce({ balance: 0, entries: [] });
    render(<StoreCreditLedgerCard customerId="CUST-2" />);
    expect(await screen.findByText(/No credit history/)).toBeInTheDocument();
    expect(screen.getByText('₹0')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).toBeNull();
  });
});
