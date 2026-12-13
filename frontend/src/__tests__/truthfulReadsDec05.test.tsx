// ============================================================================
// Dec-05 re-audit L6: an unavailable read is never shown as empty / zero
// ============================================================================
// STORE-F03       walkout list read fails  -> not "0 total / No walkouts"
// STORE-B4-01     own leave read fails     -> not "Taken 0 / Pending 0 / No leaves"
// HQ-FINAL-HR-01  manager leave list fails -> not "No leave requests"
// HQ-UX10         campaign list fails      -> not "No campaigns yet" + zero figures
// Each: a lasting notice with Retry; Retry brings back the SAME stored row;
// a genuine successful empty result still says empty. Only the network is
// mocked -- the real screens render.

import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { MemoryRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

const listWalkouts = vi.fn();
const getMyLeaves = vi.fn();
const getLeaves = vi.fn();
const campaignList = vi.fn();

vi.mock('../services/api', () => ({
  walkoutsApi: { listWalkouts: (...a: unknown[]) => listWalkouts(...a) },
  hrApi: {
    getMyAttendance: vi.fn().mockResolvedValue(null),
    getMyCommission: vi.fn().mockResolvedValue(null),
    getMyPayslip: vi.fn().mockResolvedValue({ payslip: null }),
    getMyLeaves: (...a: unknown[]) => getMyLeaves(...a),
    getLeaves: (...a: unknown[]) => getLeaves(...a),
    approveLeave: vi.fn(),
  },
}));
vi.mock('../services/api/marketing', () => ({
  campaignsApi: {
    list: (...a: unknown[]) => campaignList(...a),
    listSegments: vi.fn().mockResolvedValue({ segments: [] }),
    previewSegment: vi.fn().mockResolvedValue({ count: 0 }),
    create: vi.fn(), schedule: vi.fn(), send: vi.fn(), pause: vi.fn(), resume: vi.fn(),
    duplicate: vi.fn(), remove: vi.fn(), analytics: vi.fn(),
  },
}));
vi.mock('../context/AuthContext', () => ({
  useAuth: () => ({
    user: { id: 'u1', name: 'Asha', roles: ['STORE_MANAGER'], activeStoreId: 'BV-BOK-01' },
    hasRole: () => true,
  }),
}));
vi.mock('../context/ToastContext', () => {
  const toast = { error: vi.fn(), success: vi.fn(), warning: vi.fn(), info: vi.fn() };
  return { useToast: () => toast };
});
// The walkout intake modal is not under test.
vi.mock('../pages/walkouts/WalkoutIntakeModal', () => ({ WalkoutIntakeModal: () => null }));

import { WalkoutsPage } from '../pages/walkouts/WalkoutsPage';
import { EmployeeSelfService } from '../pages/hr/EmployeeSelfService';
import { HRLeavePage } from '../pages/hr/HRLeavePage';
import { CampaignManager } from '../pages/customers/CampaignManager';

const down = () => Object.assign(new Error('503'), { response: { status: 503 } });

beforeEach(() => {
  listWalkouts.mockReset();
  getMyLeaves.mockReset();
  getLeaves.mockReset();
  campaignList.mockReset();
});

// ---------------------------------------------------------------- STORE-F03
const WALKOUT = {
  walkout_id: 'WO-1', date_str: '2026-12-05', customer_name: 'Ravi Stored', mobile: '9000000001',
  product_interested: 'Frames', primary_walkout_reason: 'PRICE', sales_person_id: 'u1', result: null,
};
describe('STORE-F03 walkout list', () => {
  const renderWalkouts = () => render(<MemoryRouter><WalkoutsPage /></MemoryRouter>);

  it('a failed read says so with Retry, no "0 total" / "No walkouts"; Retry restores the stored row', async () => {
    listWalkouts.mockResolvedValueOnce({ items: [WALKOUT], total: 1 });
    renderWalkouts();
    await screen.findByText('Ravi Stored');
    listWalkouts.mockRejectedValue(down());
    fireEvent.click(screen.getByTitle('Refresh'));
    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toMatch(/could not be loaded/i);
    expect(screen.queryByText(/0 total/)).toBeNull();
    expect(screen.getByText(/Total unknown/)).toBeTruthy();
    expect(screen.queryByText('No walkouts match the current filter.')).toBeNull();
    listWalkouts.mockResolvedValue({ items: [WALKOUT], total: 1 });
    fireEvent.click(within(alert).getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull());
    expect(screen.getByText('Ravi Stored')).toBeTruthy();
    expect(screen.getByText(/1 total in the current view/)).toBeTruthy();
  });

  it('a first load that fails is not an empty list', async () => {
    listWalkouts.mockRejectedValue(down());
    renderWalkouts();
    await screen.findByRole('alert');
    expect(screen.queryByText('No walkouts match the current filter.')).toBeNull();
    expect(screen.queryByText(/0 total/)).toBeNull();
  });

  it('a genuine empty result still says empty', async () => {
    listWalkouts.mockResolvedValue({ items: [], total: 0 });
    renderWalkouts();
    await screen.findByText('No walkouts match the current filter.');
    expect(screen.getByText(/0 total in the current view/)).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
  });
});

// -------------------------------------------------------------- STORE-B4-01
const MY_LEAVES = {
  year: 2026,
  leaves: [{
    leave_id: 'lv-1', leave_type: 'CASUAL', from_date: '2026-12-07', to_date: '2026-12-07',
    days: 1, status: 'PENDING', reason: 'x', applied_at: '2026-12-05',
  }],
  summary: { approved_days: 0, pending_days: 1, by_type: { CASUAL: 1 } },
};
describe('STORE-B4-01 own leave history', () => {
  it('a failed read shows unknown counts + Retry, not Taken 0 / No leaves; Retry restores the pending day', async () => {
    getMyLeaves.mockRejectedValueOnce(down());
    render(<EmployeeSelfService />);
    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toMatch(/leave history could not be loaded/i);
    expect(screen.queryByText('No leaves recorded this year.')).toBeNull();
    const taken = screen.getByText('Taken (approved)').parentElement!;
    const pending = screen.getByText('Pending').parentElement!;
    expect(taken.textContent).toContain('—');
    expect(pending.textContent).toContain('—');
    getMyLeaves.mockResolvedValue(MY_LEAVES);
    fireEvent.click(within(alert).getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(screen.queryByText(/leave history could not be loaded/i)).toBeNull());
    expect(screen.getAllByText('casual').length).toBeGreaterThan(0);
    expect(screen.getByText('Pending').parentElement!.textContent).toContain('1');
    expect(screen.queryByText(/leave history could not be loaded/i)).toBeNull();
  });

  it('a genuine empty year still says "No leaves recorded"', async () => {
    getMyLeaves.mockResolvedValue({ year: 2026, leaves: [], summary: { approved_days: 0, pending_days: 0, by_type: {} } });
    render(<EmployeeSelfService />);
    await screen.findByText('No leaves recorded this year.');
    expect(screen.queryByText(/leave history could not be loaded/i)).toBeNull();
  });
});

// ----------------------------------------------------------- HQ-FINAL-HR-01
// hrApi.getLeaves already maps the server's snake_case to this shape.
const LEAVE = {
  id: 'L-1', userId: 'E-1', userName: 'Sunil Stored', leaveType: 'CASUAL',
  startDate: '2026-12-07', endDate: '2026-12-07', days: 1, status: 'APPROVED', reason: 'family',
};
describe('HQ-FINAL-HR-01 manager leave list', () => {
  const renderLeaves = () =>
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <HRLeavePage />
      </QueryClientProvider>,
    );

  it('a failed read is not "No leave requests"; Retry restores the approved request', async () => {
    getLeaves.mockRejectedValueOnce(down());
    renderLeaves();
    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toMatch(/could not be loaded/i);
    expect(screen.queryByText('No leave requests')).toBeNull();
    getLeaves.mockResolvedValue({ leaves: [LEAVE] });
    fireEvent.click(within(alert).getByRole('button', { name: 'Retry' }));
    await screen.findByText('Reason: family');
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('a genuine empty list still says "No leave requests"', async () => {
    getLeaves.mockResolvedValue({ leaves: [] });
    renderLeaves();
    await screen.findByText('No leave requests');
    expect(screen.queryByRole('alert')).toBeNull();
  });
});

// ------------------------------------------------------------------ HQ-UX10
const DRAFT = {
  campaign_id: 'CMP-20261205-C778B04C', name: 'Stored draft', type: 'custom', segment_key: 'by_store',
  channels: ['WHATSAPP'], template_id: 'BIRTHDAY_WISH', status: 'DRAFT', audience_count: 0,
  sent_count: 0, failed_count: 0, skipped_count: 0, opened_count: 0, converted_count: 0,
  created_at: '2026-12-05T00:00:00Z', updated_at: '2026-12-05T00:00:00Z',
};
describe('HQ-UX10 campaign list', () => {
  it('a failed read keeps a lasting notice + unknown figures, not "No campaigns yet"; Retry restores the same draft', async () => {
    campaignList.mockRejectedValueOnce(down());
    render(<CampaignManager />);
    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toMatch(/could not be loaded/i);
    expect(screen.queryByText(/No campaigns yet/)).toBeNull();
    // ALL four figures are unknown -- none may read as a zero count / 0%.
    // [0] = the summary card (a loaded campaign row repeats some labels below it).
    const card = (label: string) => screen.getAllByText(label)[0].parentElement!.textContent;
    for (const label of ['Active', 'Total Sent', 'Open Rate', 'Conversion']) {
      expect(card(label)).toBe(`${label}—`);
    }
    campaignList.mockResolvedValue({ campaigns: [DRAFT], summary: { active: 1, total_sent: 240, open_rate: 35, conversion: 12 } });
    fireEvent.click(within(alert).getByRole('button', { name: 'Retry' }));
    await screen.findByText('Stored draft');
    expect(screen.queryByRole('alert')).toBeNull();
    // After Retry the cards carry the server's real figures again.
    expect(card('Active')).toBe('Active1');
    expect(card('Total Sent')).toBe('Total Sent240');
    expect(card('Open Rate')).toBe('Open Rate35%');
    expect(card('Conversion')).toBe('Conversion12%');
    // Recovery is a READ only: nothing sent, scheduled or resumed.
    const api = (await import('../services/api/marketing')).campaignsApi;
    expect(api.send).not.toHaveBeenCalled();
    expect(api.schedule).not.toHaveBeenCalled();
    expect(api.resume).not.toHaveBeenCalled();
  });

  it('a genuine empty list still says "No campaigns yet"', async () => {
    campaignList.mockResolvedValue({ campaigns: [], summary: null });
    render(<CampaignManager />);
    await screen.findByText(/No campaigns yet/);
    expect(screen.queryByRole('alert')).toBeNull();
  });
});
