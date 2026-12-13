// Residual p3f3: a lift whose status write saved but whose tail did not
// finish answers a 503 (the one 5xx whose sentence the client keeps) naming the Lift re-press (409 in_progress likewise
// names what to do). The REAL client transform delivers it; the screen must
// show that sentence, not its own fixed text, and keep the row's Lift button
// on screen (no reload) so the named press can be made.
import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { buildApiError } from '../../../services/api/client';

vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({ user: { activeStoreId: 'S1' }, hasRole: () => true }),
}));
const toast = { success: vi.fn(), error: vi.fn() };
vi.mock('../../../context/ToastContext', () => ({ useToast: () => toast }));
const liftQuarantine = vi.fn();
const getQuarantinedStock = vi.fn(async () => ({
  items: [{ stock_id: 'SU-1', product_name: 'Frame', status: 'QUARANTINED' }],
  unlabeled_count: 0,
}));
vi.mock('../../../services/api/inventory', () => ({
  inventoryApi: {
    getQuarantinedStock: () => getQuarantinedStock(),
    liftQuarantine: (...a: unknown[]) => liftQuarantine(...a),
  },
}));

import { QuarantineQueue } from '../QuarantineQueue';

const ROW_UNSAVED = 'Quarantine lifted, but its stock-history row did not save. Press Lift again to finish it.';

describe('Lift shows the server sentence and keeps the row', () => {
  it.each([
    [503, ROW_UNSAVED],
    [409, { code: 'in_progress', message: 'Another Quarantine press on this unit is still finishing. Wait a moment, then refresh.' }],
  ])('a %s', async (status, detail) => {
    toast.error.mockReset();
    getQuarantinedStock.mockClear();
    vi.spyOn(window, 'prompt').mockReturnValue('put back by mistake');
    liftQuarantine.mockRejectedValueOnce(buildApiError({
      message: `Request failed with status code ${status}`,
      config: { method: 'patch', url: '/inventory/stock/SU-1/lift-quarantine' },
      response: { status, data: { detail } },
    } as Parameters<typeof buildApiError>[0]));
    render(<MemoryRouter><QuarantineQueue /></MemoryRouter>);
    fireEvent.click(await screen.findByRole('button', { name: /Lift/ }));
    const text = typeof detail === 'string' ? detail : detail.message;
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(text));
    expect(getQuarantinedStock).toHaveBeenCalledTimes(1); // no reload after the failure
    expect(screen.getByRole('button', { name: /Lift/ })).toBeTruthy();
  });
});
