// ============================================================================
// DEC05-TILL-TIME-01 (STORE-B7-01): till instants are stored NAIVE UTC
// ("2026-12-05T06:10:33"); the drawer screens show them in India time
// (11:40 am), whatever the browser's zone. Z / +05:30 spellings of the same
// instant show the same clock; the session's business day is untouched.
// ============================================================================
import { describe, it, expect, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import { formatDayTimeIST } from '../../../utils/datetime';

vi.mock('../../../services/api/till', () => ({
  tillApi: {
    open: vi.fn(), blindSubmit: vi.fn(), lock: vi.fn(), reopen: vi.fn(),
    list: vi.fn(), get: vi.fn(), zread: vi.fn(),
  },
  paisaToInr: (p?: number | null) => `Rs ${((Math.round(Number(p) || 0)) / 100).toFixed(2)}`,
}));
vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({ user: { user_id: 'u-mgr', roles: ['STORE_MANAGER'], activeStoreId: 'BV-1' } }),
}));
vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() }),
}));
vi.mock('../../../hooks/useIsOnlineStore', () => ({ useIsOnlineStore: () => false }));

import BlindEodTallyPage from '../BlindEodTallyPage';
import { tillApi } from '../../../services/api/till';

const api = tillApi as unknown as Record<string, ReturnType<typeof vi.fn>>;

describe('till times show India time', () => {
  it('naive UTC, Z and +05:30 spellings of one instant read the same IST clock', () => {
    expect(formatDayTimeIST('2026-12-05T06:10:33')).toBe('05 Dec, 11:40 am');
    expect(formatDayTimeIST('2026-12-05T06:10:33Z')).toBe('05 Dec, 11:40 am');
    expect(formatDayTimeIST('2026-12-05T11:40:33+05:30')).toBe('05 Dec, 11:40 am');
    // Midnight boundary: 18:30 UTC is already the next India day.
    expect(formatDayTimeIST('2026-12-04T18:30:00')).toBe('05 Dec, 12:00 am');
    expect(formatDayTimeIST(null)).toBe('—');
  });

  it('the Blind EOD screen shows opened 11:40 am / locked 11:51 am, not 06:10 / 06:21', async () => {
    const submitted = {
      session_id: 'TILL-AUDTA-SUBMITTED', store_id: 'BV-1', session_date: '2026-12-05',
      status: 'BLIND_SUBMITTED', shift: 'FULL', cashier_name: 'Cashier', opening_float_paisa: 50000,
      opening_denominations: [], opened_at: '2026-12-05T06:10:33.123000',
      blind_count_paisa: 646800, blind_denominations: [], expected_cash_paisa: 646800,
      variance_paisa: 0, variance_status: 'BALANCED',
    };
    api.list.mockResolvedValue([submitted, {
      session_id: 'TILL-AUDTA-20261205061033-295445', store_id: 'BV-1', session_date: '2026-12-05',
      status: 'LOCKED', shift: 'FULL', cashier_name: 'Cashier', opening_float_paisa: 50000,
      opening_denominations: [], opened_at: '2026-12-05T06:10:33.123000',
      blind_count_paisa: 646800, blind_denominations: [], expected_cash_paisa: 646800,
      variance_paisa: 0, variance_status: 'BALANCED', zread_number: 'AUDTA/2026-12-05/001',
      locked_at: '2026-12-05T06:21:45.456000', locked_by: 'u-mgr', locked_by_name: 'Manager',
    }]);
    api.zread.mockResolvedValue({});
    render(<BlindEodTallyPage />);
    expect(await screen.findByText(/opened 05 Dec, 11:40 am/)).toBeInTheDocument();
    expect(screen.getByText(/locked 05 Dec, 11:51 am/)).toBeInTheDocument();
    expect(screen.queryByText(/06:10|06:21/)).toBeNull();
  });
});
