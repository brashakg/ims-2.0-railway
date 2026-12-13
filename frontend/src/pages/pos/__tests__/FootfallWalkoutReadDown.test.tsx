// ============================================================================
// Dec-05 re-audit (STORE-F03 sibling): /walkouts/conversion-feed and
// /walkouts/dashboard/per-staff now answer 503 when the walkout read fails.
// The Footfall sheet must keep the roster and walk-in entry, show walkouts
// and conversion as unknown with a lasting Retry, and never say
// "No active salespeople". A genuine empty feed still shows real zeros.
// ============================================================================
import { beforeEach, describe, it, expect, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

const api = vi.hoisted(() => ({
  walkinsStatus: vi.fn(),
  conversionFeed: vi.fn(),
  dashboardPerStaff: vi.fn(),
}));
vi.mock('../../../services/api', () => ({ walkoutsApi: api }));
vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({ user: { id: 'sm', roles: ['STORE_MANAGER'], activeRole: 'STORE_MANAGER', activeStoreId: 'AUDTA' } }),
}));
vi.mock('../../../hooks/useIsOnlineStore', () => ({ useIsOnlineStore: () => false }));
vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() }),
}));

import { FootfallPage } from '../FootfallPage';

const STATUS = {
  store_id: 'AUDTA', date_str: '2026-12-13', status: 'PARTIAL',
  staff_with_data: [{ staff_id: 'S1', walk_ins: 10 }], staff_missing: ['S2'],
  staff_names: { S1: 'Asha', S2: 'Bina' },
  total_walk_ins: 10, store_conversion_pct: null,
};
const down = () => Object.assign(new Error('503'), { response: { status: 503, data: { detail: 'Walkout data is unavailable' } } });
const row = (name: string) => screen.getByText(name).closest('tr') as HTMLElement;

beforeEach(() => {
  api.walkinsStatus.mockReset().mockResolvedValue(STATUS);
  api.conversionFeed.mockReset().mockResolvedValue([]);
  api.dashboardPerStaff.mockReset().mockResolvedValue({ items: [] });
});

describe('Footfall when the walkout read is down', () => {
  it('keeps the roster and entry, walkouts unknown, lasting Retry, never "No active salespeople"', async () => {
    api.conversionFeed.mockRejectedValue(down());
    api.dashboardPerStaff.mockRejectedValue(down());
    render(<MemoryRouter><FootfallPage /></MemoryRouter>);
    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toMatch(/Walkouts and conversion are unknown/);
    expect(screen.queryByText(/No active salespeople/)).toBeNull();
    expect(within(row('Asha')).getAllByText('—').length).toBeGreaterThanOrEqual(2);
    expect(within(row('Asha')).queryByText('0')).toBeNull();
    expect(within(row('Store total')).queryByText('0')).toBeNull();
    expect(screen.getAllByRole('spinbutton').length).toBe(2); // entry still possible
    // Healthy again: Retry fills the figures in.
    api.conversionFeed.mockResolvedValue([{ sales_person_id: 'S1', name: 'Asha', walkouts_today: 3, conversion_score: 14 }]);
    api.dashboardPerStaff.mockResolvedValue({ items: [] });
    fireEvent.click(within(alert).getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull());
    expect(within(row('Asha')).getByText('3')).toBeTruthy();
  });

  it('the roster read itself fails: Retry, and no "No active salespeople"', async () => {
    api.walkinsStatus.mockRejectedValue(down());
    render(<MemoryRouter><FootfallPage /></MemoryRouter>);
    const alert = await screen.findByRole('alert');
    expect(within(alert).getByRole('button', { name: 'Retry' })).toBeTruthy();
    expect(screen.queryByText(/No active salespeople/)).toBeNull();
  });

  it('control: an empty feed that loaded is real zeros, no alert', async () => {
    render(<MemoryRouter><FootfallPage /></MemoryRouter>);
    await screen.findByText('Asha');
    await waitFor(() => expect(within(row('Asha')).getByText('0')).toBeTruthy());
    expect(screen.queryByRole('alert')).toBeNull();
  });
});
