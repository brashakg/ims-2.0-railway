// HQ-FINAL-HR-01: hrQueries no longer turns a failed leave read into an empty
// list, so the HR header's "Pending Leaves" card must say "—" (unknown), never
// 0, and the Leave Requests nav must not show a count it does not have.
import { describe, it, expect, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

vi.stubGlobal('requestIdleCallback', () => 0);
vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({ user: { id: 'u-1', roles: ['STORE_MANAGER'], activeStoreId: 'S1' }, hasRole: () => true }),
}));
vi.mock('../../../context/ToastContext', () => ({ useToast: () => ({ success: vi.fn(), error: vi.fn() }) }));
const getLeaves = vi.fn();
vi.mock('../../../services/api', () => ({
  hrApi: {
    getAttendance: vi.fn(async () => ({ records: [] })),
    getLeaves: (...a: unknown[]) => getLeaves(...a),
    checkIn: vi.fn(),
    checkOut: vi.fn(),
  },
  storeApi: { getStore: vi.fn() },
}));

import { HRLayout } from '../HRLayout';

const renderLayout = () =>
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={['/hr/today']}>
        <HRLayout />
      </MemoryRouter>
    </QueryClientProvider>,
  );
const pendingCard = () => screen.getByText('Pending Leaves').nextElementSibling as HTMLElement;
const navBtn = () => screen.getByRole('button', { name: /Leave Requests/ });

describe('HRLayout Pending Leaves card', () => {
  it('a failed leave read shows "—" and no nav badge, never 0', async () => {
    getLeaves.mockRejectedValue(Object.assign(new Error('503'), { response: { status: 503 } }));
    renderLayout();
    await screen.findByText('Pending Leaves');
    await vi.waitFor(() => expect(pendingCard().textContent).toBe('—'));
    expect(navBtn().textContent).toBe('Leave Requests');
  });

  it('a successful empty read shows a real 0', async () => {
    getLeaves.mockResolvedValue({ leaves: [] });
    renderLayout();
    await screen.findByText('Pending Leaves');
    await vi.waitFor(() => expect(pendingCard().textContent).toBe('0'));
  });

  it('a successful read with pending rows counts them on the card and the nav badge', async () => {
    getLeaves.mockResolvedValue({ leaves: [
      { leave_id: 'L1', status: 'PENDING', employee_id: 'E1', from_date: '2026-12-01', to_date: '2026-12-01' },
      { leave_id: 'L2', status: 'APPROVED', employee_id: 'E2', from_date: '2026-12-01', to_date: '2026-12-01' },
    ] });
    renderLayout();
    await screen.findByText('Pending Leaves');
    await vi.waitFor(() => expect(pendingCard().textContent).toBe('1'));
    expect(navBtn().textContent).toBe('Leave Requests1');
  });
});
