// ============================================================================
// STORE-F03-SIB1: when the server REFUSES a row of the end-of-day save for a
// reason that is not a duplicate (walkouts could not be read -> 503, footfall
// missing -> 422), the toast must carry the server's own sentence. Before, it
// always said "(likely duplicates)", so a manager whose save was refused
// because the walkout read failed was told the rows were already saved.
// A plain duplicate (409) keeps the old wording.
// ============================================================================
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, fireEvent, act } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

const createBulk = vi.fn();
const toast = { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() };

vi.mock('../../../services/api', () => ({
  incentiveApi: {
    getSettings: vi.fn().mockResolvedValue({
      store_id: 'BV-TEST-01',
      eligibility_bands: [{ min: 0, max: 70, value: 0 }, { min: 70, max: 1000, value: 1 }],
      visufit_gate_threshold: 0.9,
      visufit_gate_enabled: true,
    }),
    listDaily: vi.fn().mockResolvedValue({ items: [], visibility: 'self' }),
    createBulk: (...args: unknown[]) => createBulk(...args),
    deleteDaily: vi.fn(),
  },
  walkoutsApi: { walkinsStatus: vi.fn().mockResolvedValue(null) },
}));
const getUsers = vi.fn().mockResolvedValue([{ user_id: 'u-a', name: 'Rekha Colleague' }]);
vi.mock('../../../services/api/stores', () => ({
  adminUserApi: { getUsers: (...args: unknown[]) => getUsers(...args) },
}));
// one object, like the real context: a fresh user per render would re-run
// the page's load effects on every render and never let it settle. A store
// switch replaces `user` (as the real SET_ACTIVE_STORE does).
const MANAGER = { user_id: 'mgr-1', roles: ['STORE_MANAGER'], activeStoreId: 'BV-TEST-01' };
const auth = vi.hoisted(() => ({ user: {} as Record<string, unknown> }));
vi.mock('../../../context/AuthContext', () => ({ useAuth: () => auth }));
vi.mock('../../../context/ToastContext', () => ({ useToast: () => toast }));

import { DailyScorecardPage } from '../DailyScorecardPage';

const UNREADABLE =
  'Walkouts could not be read for 2026-12-13, so the conversion score could not be filled in ' +
  'and this entry was not saved. Try again, or supply an explicit conversion score.';

async function saveAll(failures: Array<{ status_code: number; detail: string }>) {
  createBulk.mockResolvedValue({
    saved: [], saved_count: 0, failed_count: failures.length,
    failures: failures.map(f => ({ staff_id: 'u-a', date: '2026-12-13', ...f })),
  });
  render(<MemoryRouter><DailyScorecardPage /></MemoryRouter>);
  await waitFor(() => expect(screen.getByText('Rekha Colleague')).toBeInTheDocument());
  fireEvent.click(screen.getByRole('button', { name: /save all/i }));
  await waitFor(() => expect(toast.warning).toHaveBeenCalledTimes(1));
  return toast.warning.mock.calls[0][0] as string;
}

describe('DailyScorecardPage -- a refused save says why (STORE-F03-SIB1)', () => {
  beforeEach(() => { vi.clearAllMocks(); auth.user = { ...MANAGER }; });

  it('shows the walkouts-could-not-be-read reason, not "likely duplicates"', async () => {
    const msg = await saveAll([{ status_code: 503, detail: UNREADABLE }]);
    expect(msg).toContain('0 saved, 1 failed');
    expect(msg).toContain('Walkouts could not be read');
    expect(msg).toContain('this entry was not saved');
    expect(msg).not.toMatch(/duplicate/i);
  });

  // Residual verifier nit: a mixed batch (walkouts unreadable for one row,
  // footfall missing for another) must name both reasons, each once.
  it('a mixed batch names every distinct refusal reason once', async () => {
    const FOOTFALL = 'Footfall missing for 2026-12-13. Enter the walk-in count or supply an explicit conversion score.';
    const msg = await saveAll([
      { status_code: 503, detail: UNREADABLE },
      { status_code: 422, detail: FOOTFALL },
      { status_code: 503, detail: UNREADABLE },
      { status_code: 409, detail: 'Already logged. Delete first to re-save.' },
    ]);
    expect(msg).toContain('0 saved, 4 failed');
    expect(msg).toContain('Walkouts could not be read');
    expect(msg).toContain('Footfall missing');
    expect(msg.split('Walkouts could not be read').length - 1).toBe(1);
  });

  it('keeps the duplicate wording when every failure is a 409', async () => {
    const msg = await saveAll([{ status_code: 409, detail: 'Already logged. Delete first to re-save.' }]);
    expect(msg).toBe('0 saved, 1 failed (likely duplicates).');
  });

  // Residual review: the refusal says "Try again", so the reload after it must
  // not reset the refused row to zeros -- the second press has to send what
  // the manager typed, or a zero-score money row gets saved.
  it('a second Save all after a 503 refusal still sends the typed scores', async () => {
    createBulk.mockResolvedValue({
      saved: [], saved_count: 0, failed_count: 1,
      failures: [{ staff_id: 'u-a', date: '2026-12-13', status_code: 503, detail: UNREADABLE }],
    });
    const { container } = render(<MemoryRouter><DailyScorecardPage /></MemoryRouter>);
    await waitFor(() => expect(screen.getByText('Rekha Colleague')).toBeInTheDocument());
    const cells = container.querySelectorAll('tbody input[type="number"]');
    fireEvent.change(cells[0], { target: { value: '9' } }); // attendance
    fireEvent.change(cells[1], { target: { value: '8' } }); // task
    const save = screen.getByRole('button', { name: /save all/i });
    fireEvent.click(save);
    await waitFor(() => expect(toast.warning).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(save).not.toBeDisabled());
    // let the reload's re-hydrate effect run before the second press
    await act(async () => { await new Promise(r => setTimeout(r, 50)); });
    fireEvent.click(save);
    await waitFor(() => expect(createBulk).toHaveBeenCalledTimes(2));
    for (const call of createBulk.mock.calls) {
      const scores = call[0].rows[0].scores;
      expect(scores.attendance).toBe(9);
      expect(scores.task).toBe(8);
    }
  });

  // Residual review p3ef3: a store switch updates the user without remounting
  // the page. Scores typed for a floating staff member under store A must not
  // ride into store B's Save all (the server files the row under the token's
  // store, B).
  it('a store switch does not carry scores typed under the first store', async () => {
    createBulk.mockResolvedValue({ saved: [], saved_count: 1, failed_count: 0, failures: [] });
    const { container, rerender } = render(<MemoryRouter><DailyScorecardPage /></MemoryRouter>);
    await waitFor(() => expect(screen.getByText('Rekha Colleague')).toBeInTheDocument());
    const cells = container.querySelectorAll('tbody input[type="number"]');
    fireEvent.change(cells[0], { target: { value: '9' } }); // attendance, typed under BV-TEST-01
    fireEvent.change(cells[1], { target: { value: '8' } }); // task
    auth.user = { ...MANAGER, activeStoreId: 'BV-TEST-02' };
    rerender(<MemoryRouter><DailyScorecardPage /></MemoryRouter>);
    await waitFor(() => expect(getUsers).toHaveBeenLastCalledWith({ storeId: 'BV-TEST-02' }));
    await act(async () => { await new Promise(r => setTimeout(r, 50)); });
    await waitFor(() => expect(screen.getByText('Rekha Colleague')).toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: /save all/i }));
    await waitFor(() => expect(createBulk).toHaveBeenCalledTimes(1));
    const scores = createBulk.mock.calls[0][0].rows[0].scores;
    expect(scores.attendance).toBe(0);
    expect(scores.task).toBe(0);
  });
});
