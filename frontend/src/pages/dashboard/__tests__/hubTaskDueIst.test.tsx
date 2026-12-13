// ============================================================================
// DEC05 STORE-B4-03 sibling: the Hub's Priority tasks chip reads the saved due
// time (UTC, no zone mark) with the shared reader - "24h left" for a task due
// in 23 h 40 min, not "18h left" - and sorts by the same instants.
// ============================================================================
import { render, screen } from '@testing-library/react';
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';

vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({
    user: { id: 'u-1', name: 'Test User', activeStoreId: 'BV-DHN-02', roles: ['STORE_MANAGER'] },
    hasRole: (want: string[]) => want.includes('STORE_MANAGER'),
    hasModuleAccess: () => true,
  }),
}));
vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() }),
}));
vi.mock('../../../hooks/useIsOnlineStore', () => ({ useIsOnlineStore: () => false }));
vi.mock('../../../services/api', () => ({
  analyticsApi: { getDashboardSummary: vi.fn(async () => ({})) },
  clinicalApi: { getQueue: vi.fn(async () => []) },
  tasksApi: {
    getTaskSummary: vi.fn(async () => ({})),
    getTasks: vi.fn(async () => ({
      total: 2,
      tasks: [
        // Same priority; B is due first only when both are read as one clock.
        { task_id: 'A', title: 'Due tomorrow ten', priority: 'P2', due_at: '2026-12-06T04:30:00' },
        { task_id: 'B', title: 'Due tonight', priority: 'P2', due_at: '2026-12-06T00:00:00+05:30' },
      ],
    })),
    getSopTemplates: vi.fn(async () => ({ templates: [] })),
  },
}));
vi.mock('../../../components/handoffs/HandoffInboxCard', () => ({ default: () => null }));
vi.mock('../../../components/handoffs/HandoffUploadModal', () => ({ HandoffUploadModal: () => null }));
vi.mock('../../../components/handoffs/ClinicalHandoverCard', () => ({ default: () => null }));
vi.mock('../../../components/tasks/NewTaskModal', () => ({ NewTaskModal: () => null }));
vi.mock('../../../components/notifications/DashboardNotifications', () => ({ default: () => null }));
vi.mock('../../../components/dashboard/OwnerDigestCard', () => ({ default: () => null }));
vi.mock('../../../components/hub/TickerCard', () => ({ default: () => null }));

import HubPage from '../HubPage';

let tz: string | undefined;
beforeAll(() => { tz = process.env.TZ; process.env.TZ = 'Asia/Kolkata'; });
afterAll(() => { process.env.TZ = tz; });
afterEach(() => vi.useRealTimers());

describe('Hub Priority tasks time-left', () => {
  it('reads a zone-less due time as UTC and sorts by the real instant', async () => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(new Date('2026-12-05T04:49:52Z')); // 10:19:52 IST
    expect(new Date().getTimezoneOffset()).toBe(-330);
    render(<MemoryRouter><HubPage /></MemoryRouter>);
    const a = (await screen.findByText('Due tomorrow ten')).closest('li')!;
    const b = screen.getByText('Due tonight').closest('li')!;
    expect(a.textContent).toContain('24h left');
    expect(b.textContent).toContain('14h left'); // 13 h 40 min to IST midnight
    expect(b.compareDocumentPosition(a) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });
});
