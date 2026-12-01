// ============================================================================
// IMS 2.0 - the Hub Notifications card never says "all caught up" on a failed read (F-1411-D)
// ============================================================================
// The card reads the same /notifications list as the bell. A failed read used
// to leave it empty, so it said "You're all caught up." while approval
// requests waited. A failed read now says so and offers a retry; a later good
// read shows the true list and count. Wording is audit R40's (one implementation).

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, act } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

const api = vi.hoisted(() => ({ list: vi.fn() }));
vi.mock('../../../services/api/notifications', () => ({ notificationsApi: api }));

import { DashboardNotifications } from '../DashboardNotifications';

const down = { response: { status: 503 } };
const note = (id: string) => ({
  notification_id: id, user_id: 'U', title: 'Approval required', status: 'PENDING',
  created_at: '2026-11-30T09:00:00Z',
});
const flush = () => act(async () => { await Promise.resolve(); await Promise.resolve(); });
const mount = () => render(<MemoryRouter><DashboardNotifications /></MemoryRouter>);

describe('DashboardNotifications: a failed read is never "all caught up"', () => {
  beforeEach(() => { vi.clearAllMocks(); });

  it('says it could not be loaded, shows no count, then the true list after Try again', async () => {
    api.list.mockRejectedValueOnce(down);
    mount();
    await flush();
    expect(screen.getByRole('alert').textContent).toMatch(/Couldn't load notifications/);
    expect(screen.queryByText(/all caught up/i)).toBeNull();
    expect(screen.queryByText('0')).toBeNull();

    api.list.mockResolvedValueOnce({
      notifications: [note('N1'), note('N2'), note('N3')], unread_count: 3,
    });
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await flush();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getAllByText('Approval required')).toHaveLength(3);
    expect(screen.getByText('3')).toBeTruthy();
  });

  it('still says "all caught up" for a true empty read', async () => {
    api.list.mockResolvedValueOnce({ notifications: [], unread_count: 0 });
    mount();
    await flush();
    expect(screen.getByText(/all caught up/i)).toBeTruthy();
  });
});
