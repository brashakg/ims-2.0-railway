// ============================================================================
// IMS 2.0 - the topbar bell never shows a false zero (F-1411-D)
// ============================================================================
// The bell carries the approval requests (approval_request notifications).
// When its read failed it showed no badge and "No notifications" -- the same
// as a true zero while approvals waited. A count or list that could not be
// read is now shown as such; a later successful read shows the true count.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, act } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

const api = vi.hoisted(() => ({ unreadCount: vi.fn(), list: vi.fn(), markRead: vi.fn() }));
vi.mock('../../../services/api/notifications', () => ({ notificationsApi: api, MAX_SNOOZE: 3 }));
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() }));
vi.mock('../../../context/ToastContext', () => ({ useToast: () => toast }));

import { NotificationBell } from '../NotificationBell';
import { NotificationsPage } from '../../../pages/notifications/NotificationsPage';

const down = { response: { status: 503 } };
const note = {
  notification_id: 'N1', user_id: 'U', title: 'Approval needed', status: 'PENDING',
  created_at: '2026-11-30T09:00:00Z',
};

const mount = () => render(<MemoryRouter><NotificationBell /></MemoryRouter>);
const flush = () => act(async () => { await Promise.resolve(); await Promise.resolve(); });

describe('NotificationBell: a count it could not read is unknown, never 0', () => {
  beforeEach(() => { vi.clearAllMocks(); });

  it('shows the could-not-load mark, not a missing badge, when the count read fails', async () => {
    api.unreadCount.mockRejectedValue(down);
    mount();
    await flush();
    expect(screen.getByLabelText('Unread count unavailable')).toBeTruthy();
    expect(screen.queryByLabelText(/unread$/)).toBeNull();
  });

  it('says the list could not be loaded (not "No notifications") and recovers on Try again', async () => {
    api.unreadCount.mockResolvedValue({ unread_count: 3 });
    api.list.mockRejectedValueOnce(down);
    mount();
    await flush();
    expect(screen.getByLabelText('3 unread')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Notifications' }));
    await flush();
    expect(screen.queryByText('No notifications')).toBeNull();
    expect(screen.getByText(/Couldn't load notifications/)).toBeTruthy();
    // R40 (kept): the count came from its own successful read, so it stays.
    expect(screen.getByLabelText('3 unread')).toBeTruthy();

    api.list.mockResolvedValueOnce({ notifications: [note], unread_count: 1, total: 1 });
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await flush();
    expect(screen.getByText('Approval needed')).toBeTruthy();
    expect(screen.getByLabelText('1 unread')).toBeTruthy();
  });

  it('a later successful count read shows the true count', async () => {
    vi.useFakeTimers();
    try {
      api.unreadCount.mockRejectedValueOnce(down).mockResolvedValue({ unread_count: 2 });
      mount();
      await flush();
      expect(screen.getByLabelText('Unread count unavailable')).toBeTruthy();
      await act(async () => { vi.advanceTimersByTime(60000); });
      await flush();
      expect(screen.getByLabelText('2 unread')).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });
});


describe('NotificationsPage: a list it could not read is unknown, never "0 unread"', () => {
  beforeEach(() => { vi.clearAllMocks(); });

  it('says it could not be loaded, then shows the true list after Try again', async () => {
    api.list.mockRejectedValueOnce(down);
    render(<MemoryRouter><NotificationsPage /></MemoryRouter>);
    await flush();
    expect(screen.queryByText(/^0 unread/)).toBeNull();
    expect(screen.queryByText('No notifications yet')).toBeNull();
    expect(screen.getByText(/Unread count unavailable/)).toBeTruthy();

    api.list.mockResolvedValueOnce({ notifications: [note], unread_count: 1, total: 1 });
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await flush();
    expect(screen.getByText('Approval needed')).toBeTruthy();
    expect(screen.getByText(/^1 unread/)).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
  });
});
