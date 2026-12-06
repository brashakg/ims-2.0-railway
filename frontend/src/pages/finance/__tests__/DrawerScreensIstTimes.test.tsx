// ============================================================================
// DEC05-TILL-TIME-01 page-level: Cash Register (history opened/closed and the
// "Open since" KPI) and Cash Reconciliation (Closed at, reviewed-at title)
// show a naive-UTC till instant (06:10:33) as India time 11:40 am. Controls:
// the same instant spelt Z / +05:30 reads the same clock.
// ============================================================================
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';

vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() }),
}));
vi.mock('../../../services/api/cashRegister', () => ({
  cashRegisterApi: { sessions: vi.fn(), open: vi.fn(), close: vi.fn() },
}));
const recon = vi.hoisted(() => ({ summary: vi.fn(), signoff: vi.fn() }));
vi.mock('../../../services/api/cashReconciliation', () => ({ cashReconciliationApi: recon }));
vi.mock('../../../services/api/stores', () => ({ storeApi: { getStores: vi.fn(async () => ({ stores: [] })) } }));
vi.mock('../../../hooks/usePOSQueries', () => ({ useStores: () => ({ data: [] }) }));
vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({
    user: { user_id: 'u-sm', id: 'u-sm', roles: ['STORE_MANAGER'], activeRole: 'STORE_MANAGER', activeStoreId: 'BV-1' },
  }),
}));
vi.mock('../../../hooks/useIsOnlineStore', () => ({ useIsOnlineStore: () => false }));

import CashRegisterPage from '../CashRegisterPage';
import CashReconciliationPage from '../CashReconciliationPage';
import { cashRegisterApi } from '../../../services/api/cashRegister';

const api = cashRegisterApi as unknown as Record<string, ReturnType<typeof vi.fn>>;
const NAIVE_OPEN = '2026-12-05T06:10:33.123000';
const NAIVE_CLOSE = '2026-12-05T06:21:45.456000';

beforeEach(() => vi.clearAllMocks());

describe('Cash Register shows till times in IST', () => {
  it('Open since, and the history opened/closed, read 11:40 / 11:51 am', async () => {
    const open = { session_id: 'CR-OPEN', store_id: 'BV-1', status: 'OPEN', opening_float: 0,
      opening_denominations: [], opened_at: NAIVE_OPEN };
    api.sessions.mockResolvedValue({
      open_session: open, expected_preview: null,
      sessions: [
        { ...open, session_id: 'CR-NAIVE', status: 'CLOSED', closed_at: NAIVE_CLOSE },
        // Control: the same instants spelt Z / +05:30.
        { ...open, session_id: 'CR-ZONED', status: 'CLOSED', opened_at: '2026-12-05T06:10:33Z',
          closed_at: '2026-12-05T11:51:45+05:30' },
      ],
    });
    render(<CashRegisterPage />);
    expect(await screen.findByText('11:40 am')).toBeInTheDocument(); // Open since
    expect(await screen.findAllByText('05 Dec, 11:40 am')).toHaveLength(2);
    expect(screen.getAllByText('05 Dec, 11:51 am')).toHaveLength(2);
    expect(screen.queryByText(/06:10|06:21/)).toBeNull();
  });
});

describe('Cash Reconciliation shows till times in IST', () => {
  it('Closed at reads 11:51 am and the reviewed-at title 11:40 am', async () => {
    recon.summary.mockResolvedValue({
      totals: {},
      rows: [{
        session_id: 'TILL-1', session_date: '2026-12-05', store_name: 'Shop', source: 'till',
        blind: true, locked: true, variance_status: 'BALANCED', variance: 0, by_mode: {},
        closed_at: NAIVE_CLOSE, closed_by_name: 'Manager',
        signoff: { reviewed: true, reviewed_by_name: 'Admin', reviewed_at: NAIVE_OPEN },
      }],
    });
    render(<CashReconciliationPage />);
    const reviewed = await screen.findByText('Reviewed');
    expect(reviewed.closest('[title]')?.getAttribute('title')).toBe('Reviewed by Admin · 05 Dec, 11:40 am');
    fireEvent.click(screen.getByRole('button', { name: 'Expand' }));
    expect((await screen.findByText('Closed at')).nextElementSibling?.textContent).toBe('05 Dec, 11:51 am');
    expect(screen.queryByText(/06:10|06:21/)).toBeNull();
  });
});
