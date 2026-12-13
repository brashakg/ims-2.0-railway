// ============================================================================
// Dec-05 re-audit L6, residual pass 3: sibling reads of the same rule
// ============================================================================
// "An unavailable read is never shown as empty / zero" on the screens next to
// the ones Codex named:
//   STORE-F03 sibling       walkouts DASHBOARD (one click from the list)
//   STORE-B4-01 sibling     My Work: attendance + commission cards
//   HQ-FINAL-HR-01 sibling  HR header counts + Today's Attendance
// Each: a lasting notice with Retry, no false zero / "No ..." text; Retry
// restores the stored figures; a genuine successful empty still says empty.
// Only the network is mocked -- the real screens render.

import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { MemoryRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

const api = vi.hoisted(() => ({
  dashboardPerStaff: vi.fn(), dashboardTopReasons: vi.fn(), dashboardResultBreakdown: vi.fn(),
  dashboardFuStatus: vi.fn(), walkinsToday: vi.fn(),
  getMyAttendance: vi.fn(), getMyCommission: vi.fn(), getAttendance: vi.fn(),
}));
vi.stubGlobal('requestIdleCallback', () => 0);
vi.mock('../services/api', () => ({
  walkoutsApi: {
    dashboardPerStaff: api.dashboardPerStaff, dashboardTopReasons: api.dashboardTopReasons,
    dashboardResultBreakdown: api.dashboardResultBreakdown, dashboardFuStatus: api.dashboardFuStatus,
    walkinsToday: api.walkinsToday, walkinsManualTopup: vi.fn(),
  },
  hrApi: {
    getMyAttendance: api.getMyAttendance,
    getMyCommission: api.getMyCommission,
    getMyPayslip: vi.fn(async () => ({ payslip: null })),
    getMyLeaves: vi.fn(async () => ({ year: 2026, leaves: [], summary: { approved_days: 0, pending_days: 0, by_type: {} } })),
    getAttendance: api.getAttendance,
    getLeaves: vi.fn(async () => ({ leaves: [] })),
    checkIn: vi.fn(), checkOut: vi.fn(),
  },
  storeApi: { getStore: vi.fn() },
}));
vi.mock('../context/AuthContext', () => ({
  useAuth: () => ({
    user: { id: 'u1', name: 'Asha', roles: ['STORE_MANAGER'], activeRole: 'STORE_MANAGER', activeStoreId: 'BV-BOK-01' },
    hasRole: () => true,
  }),
}));
vi.mock('../hooks/useIsOnlineStore', () => ({ useIsOnlineStore: () => false }));
vi.mock('../context/ToastContext', () => {
  const toast = { error: vi.fn(), success: vi.fn(), warning: vi.fn(), info: vi.fn() };
  return { useToast: () => toast };
});

import { WalkoutsDashboardPage } from '../pages/walkouts/WalkoutsDashboardPage';
import { EmployeeSelfService } from '../pages/hr/EmployeeSelfService';
import { HRLayout } from '../pages/hr/HRLayout';
import { HRTodayPage } from '../pages/hr/HRTodayPage';

const down = () => Object.assign(new Error('503'), { response: { status: 503, data: { detail: 'Walkouts could not be loaded. Please try again.' } } });
const text = () => document.body.textContent || '';
// [0]: the tile comes before any legend entry of the same name.
const tile = (label: string) => (screen.getAllByText(label)[0].parentElement as HTMLElement).textContent || '';

beforeEach(() => {
  for (const fn of Object.values(api)) fn.mockReset();
});

// ------------------------------------------------- STORE-F03 sibling
describe('walkouts dashboard', () => {
  const healthy = (total: number) => {
    api.dashboardPerStaff.mockResolvedValue({
      items: total ? [{ sales_person_id: 'u1', sales_person_name: 'Asha Stored', walkouts_mtd: 3, walkouts_today: 1, walk_ins_today: 4, walk_ins_mtd: 9, converted_mtd: 1, fu_due_today: 0 }] : [],
    });
    api.dashboardTopReasons.mockResolvedValue({ items: total ? [{ reason: 'PRICE', count: 3 }] : [] });
    api.dashboardResultBreakdown.mockResolvedValue({
      total, buckets: { DUE: 0, NEGATIVE: 0, CONVERTED: total ? 1 : 0, no_result: total ? 2 : 0 },
    });
    api.dashboardFuStatus.mockResolvedValue({ fu1: {}, fu2: {}, fu3: {} });
    api.walkinsToday.mockResolvedValue({ total: total ? 4 : 0, pos_auto_count: total ? 4 : 0, manual_topup: 0 });
  };
  const renderDash = () => render(<MemoryRouter><WalkoutsDashboardPage /></MemoryRouter>);

  it('a failed read: lasting notice with Retry, no zero tiles, no "No ..." text, no stuck Loading', async () => {
    healthy(3);
    api.dashboardResultBreakdown.mockRejectedValue(down());
    renderDash();
    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toMatch(/Walkouts could not be loaded/);
    expect(alert.textContent).toMatch(/not zero/);
    expect(text()).not.toMatch(/Walkouts last 30d/);
    expect(text()).not.toContain('Converted');
    expect(text()).not.toContain('No salesperson activity yet this month.');
    expect(text()).not.toContain('No data.');
    expect(text()).not.toMatch(/Loading/);

    // Retry restores the SAME stored figures.
    healthy(3);
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(tile('Walkouts last 30d')).toContain('3'));
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByText('Asha Stored')).toBeTruthy();
    expect(screen.getByText('PRICE')).toBeTruthy();
    expect(api.dashboardResultBreakdown).toHaveBeenCalledTimes(2);
  });

  it('a Retry that fails again keeps the notice; zeros never flash in between', async () => {
    healthy(3);
    api.dashboardPerStaff.mockRejectedValue(down());
    renderDash();
    await screen.findByRole('alert');
    let release: (v: unknown) => void = () => undefined;
    api.dashboardPerStaff.mockImplementation(() => new Promise((_, reject) => { release = reject; }));
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(api.dashboardPerStaff).toHaveBeenCalledTimes(2));
    expect(screen.getByRole('alert')).toBeTruthy(); // still shown while loading
    expect(text()).not.toMatch(/Walkouts last 30d/);
    release(down());
    await waitFor(() => expect(screen.getByRole('button', { name: 'Refresh' })).not.toBeDisabled());
    expect(screen.getByRole('alert')).toBeTruthy();
  });

  it('control: a genuine empty result still shows the zeros and "No ..." texts, with no notice', async () => {
    healthy(0);
    renderDash();
    await screen.findByText('No salesperson activity yet this month.');
    expect(tile('Walkouts last 30d')).toContain('0');
    expect(text()).toContain('No data.');
    expect(screen.queryByRole('alert')).toBeNull();
  });
});

// ------------------------------------------------- STORE-B4-01 sibling
describe('My Work: attendance + commission', () => {
  const ATT = {
    month: 12, year: 2026, days: { '2026-12-01': 'P' },
    summary: { present: 7, absent: 1, late: 0, half_day: 0, leave: 0, week_off: 2 },
  };
  const COMM = { month: 12, year: 2026, sales_count: 4, revenue: 20000, commission_rate_percent: 2, commission_amount: 400 };

  it('failed attendance read: dashes + notice with Retry, never Present 0; Retry restores the counts', async () => {
    api.getMyAttendance.mockRejectedValue(down());
    api.getMyCommission.mockResolvedValue(COMM);
    render(<EmployeeSelfService />);
    const alert = await screen.findByText(/Your attendance could not be loaded/);
    expect(alert.closest('[role="alert"]')).not.toBeNull();
    for (const label of ['Present', 'Absent', 'Late', 'Half Day', 'On Leave', 'Week Off']) {
      expect(tile(label)).toBe(`—${label}`);
    }
    expect(text()).not.toContain('Daily record');
    // The healthy card beside it is untouched.
    expect(text()).not.toMatch(/Your commission could not be loaded/);

    api.getMyAttendance.mockResolvedValue(ATT);
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(tile('Present')).toBe('7Present'));
    expect(tile('Absent')).toBe('1Absent');
    expect(screen.queryByText(/Your attendance could not be loaded/)).toBeNull();
    expect(text()).toContain('Daily record');
  });

  it('failed commission read: notice with Retry, never "No sales recorded"; Retry restores the figures', async () => {
    api.getMyAttendance.mockResolvedValue(ATT);
    api.getMyCommission.mockRejectedValue(down());
    render(<EmployeeSelfService />);
    const alert = await screen.findByText(/Your commission could not be loaded/);
    expect(alert.closest('[role="alert"]')).not.toBeNull();
    expect(text()).not.toContain('No sales recorded this month yet.');
    expect(tile('Present')).toBe('7Present');

    api.getMyCommission.mockResolvedValue(COMM);
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await screen.findByText('Commission @ 2%');
    expect(text()).toContain('₹400');
    expect(screen.queryByText(/Your commission could not be loaded/)).toBeNull();
  });

  it('control: genuine empty month reads show 0 tiles and "No sales recorded", with no notice', async () => {
    api.getMyAttendance.mockResolvedValue({ ...ATT, days: {}, summary: { present: 0, absent: 0, late: 0, half_day: 0, leave: 0, week_off: 0 } });
    api.getMyCommission.mockResolvedValue({ ...COMM, sales_count: 0, revenue: 0, commission_amount: 0 });
    render(<EmployeeSelfService />);
    await screen.findByText('No sales recorded this month yet.');
    expect(tile('Present')).toBe('0Present');
    expect(text()).not.toMatch(/could not be loaded/);
  });
});

// ------------------------------------------------- HQ-FINAL-HR-01 sibling
describe('HR header counts + Today\'s Attendance', () => {
  const ROW = { id: 'A1', userId: 'E1', userName: 'Ravi Stored', role: 'SALES_STAFF', checkInTime: '10:01', checkOutTime: null, status: 'PRESENT', lateMinutes: 0 };
  const wrap = (ui: React.ReactElement) =>
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter initialEntries={['/hr/today']}>{ui}</MemoryRouter>
      </QueryClientProvider>,
    );
  const card = (label: string) => (screen.getByText(label).nextElementSibling as HTMLElement).textContent;

  it('failed roster read: the three header cards say "—", never 0', async () => {
    api.getAttendance.mockRejectedValue(down());
    wrap(<HRLayout />);
    await screen.findByText('Present Today');
    await waitFor(() => expect(card('Present Today')).toBe('—'));
    expect(card('Absent')).toBe('—');
    expect(card('On Leave')).toBe('—');
    expect(card('Pending Leaves')).toBe('0'); // the healthy read beside it is a real 0
  });

  it('control: a successful empty roster shows real zeros', async () => {
    api.getAttendance.mockResolvedValue({ records: [] });
    wrap(<HRLayout />);
    await screen.findByText('Present Today');
    await waitFor(() => expect(card('Present Today')).toBe('0'));
    expect(card('Absent')).toBe('0');
  });

  it('Today page, failed read: notice with Retry, not "No attendance records"; Retry shows the stored row', async () => {
    api.getAttendance.mockRejectedValue(down());
    wrap(<HRTodayPage />);
    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toMatch(/could not be loaded\. This is not an empty list/);
    expect(text()).not.toContain('No attendance records for today');

    api.getAttendance.mockResolvedValue({ records: [ROW] });
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await screen.findByText('Ravi Stored');
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('Today page control: a successful empty roster says "No attendance records for today", no notice', async () => {
    api.getAttendance.mockResolvedValue({ records: [] });
    wrap(<HRTodayPage />);
    await screen.findByText('No attendance records for today');
    expect(screen.queryByRole('alert')).toBeNull();
  });
});
