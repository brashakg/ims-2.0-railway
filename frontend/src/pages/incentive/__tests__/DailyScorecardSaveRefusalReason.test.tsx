// ============================================================================
// STORE-F03-SIB1: when the server REFUSES a row of the end-of-day save for a
// reason that is not a duplicate (walkouts could not be read -> 503, footfall
// missing -> 422), the toast must carry the server's own sentence. Before, it
// always said "(likely duplicates)", so a manager whose save was refused
// because the walkout read failed was told the rows were already saved.
// A plain duplicate (409) keeps the old wording.
// ============================================================================
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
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
vi.mock('../../../services/api/stores', () => ({
  adminUserApi: { getUsers: vi.fn().mockResolvedValue([{ user_id: 'u-a', name: 'Rekha Colleague' }]) },
}));
vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({ user: { user_id: 'mgr-1', roles: ['STORE_MANAGER'], activeStoreId: 'BV-TEST-01' } }),
}));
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
  beforeEach(() => vi.clearAllMocks());

  it('shows the walkouts-could-not-be-read reason, not "likely duplicates"', async () => {
    const msg = await saveAll([{ status_code: 503, detail: UNREADABLE }]);
    expect(msg).toContain('0 saved, 1 failed');
    expect(msg).toContain('Walkouts could not be read');
    expect(msg).toContain('this entry was not saved');
    expect(msg).not.toMatch(/duplicate/i);
  });

  it('keeps the duplicate wording when every failure is a 409', async () => {
    const msg = await saveAll([{ status_code: 409, detail: 'Already logged. Delete first to re-save.' }]);
    expect(msg).toBe('0 saved, 1 failed (likely duplicates).');
  });
});
