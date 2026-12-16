// ============================================================================
// DEC05 HQ-UX09: a follow-up due on today's IST date says "due today", never
// "-1 days overdue"; yesterday is 1 day overdue; tomorrow carries no badge.
// Row and card agree: the server sends due_today 2 (today OR earlier) and
// overdue 1; the Due Today card shows 2 - 1 = 1, the Overdue card 1. Includes
// the IST-midnight boundary (00:30 IST is still 19:00 UTC the previous day).
// ============================================================================
import { afterEach, describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';

vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({ user: { id: 'u-1', roles: ['STORE_MANAGER'], activeStoreId: 'S1' } }),
}));
vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() }),
}));
const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), patch: vi.fn(), put: vi.fn(), delete: vi.fn() }));
vi.mock('../../../services/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../../services/api/client')>();
  return { ...actual, default: api, api };
});

import { FollowUpDashboard } from '../FollowUpDashboard';

const row = (id: string, name: string, scheduled_date: string) => ({
  follow_up_id: id, customer_id: id, customer_name: name, customer_phone: '9', store_id: 'S1',
  type: 'general', scheduled_date, status: 'pending', outcome: null, notes: '', created_at: '2026-12-01',
});

async function badges(now: string) {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(new Date(now));
  api.get.mockImplementation((url: string) => Promise.resolve({ data: url.includes('summary')
    ? { due_today: 2, this_week: 2, overdue: 1, completed_this_month: 0, pending_total: 3 }
    : [row('A', 'Yesterday', '2026-12-04'), row('B', 'Today', '2026-12-05'), row('C', 'Tomorrow', '2026-12-06')] }));
  const view = render(<FollowUpDashboard />);
  await screen.findByText('Today');
  const cell = (name: string) => screen.getByText(name).closest('tr')!.textContent || '';
  const card = (label: string) => screen.getByText(label).parentElement!.textContent || '';
  const out = {
    y: cell('Yesterday'), t: cell('Today'), m: cell('Tomorrow'),
    dueCard: card('Due Today'), overdueCard: card('Overdue'),
  };
  view.unmount();
  return out;
}

afterEach(() => vi.useRealTimers());

describe('follow-up due wording is by IST calendar date', () => {
  it.each([
    ['13:40 IST', '2026-12-05T08:10:12Z'],
    ['00:30 IST (19:00 UTC the day before)', '2026-12-04T19:00:00Z'],
    ['23:50 IST', '2026-12-05T18:20:00Z'],
  ])('at %s', async (_label, now) => {
    const { y, t, m, dueCard, overdueCard } = await badges(now);
    expect(dueCard).toBe('Due Today1'); // one "(due today)" row
    expect(overdueCard).toBe('Overdue1'); // one "(1 day overdue)" row
    expect(t).toContain('(due today)');
    expect(t).not.toMatch(/overdue/);
    expect(y).toContain('(1 day overdue)');
    expect(y).not.toMatch(/-\d+ days? overdue/);
    expect(m).not.toMatch(/overdue|due today/);
  });
});
