// Residual f2 (rr1 4): a damaged unit's Mark-quarantine press whose write-off
// was not taken back answers a 503 naming the press that finishes it. The
// REAL client transform delivers it; the modal must show that sentence, not
// its own fixed text.
import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { buildApiError } from '../../../services/api/client';

vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({ user: { activeStoreId: 'S1' }, hasRole: () => true }),
}));
const toast = { success: vi.fn(), error: vi.fn() };
vi.mock('../../../context/ToastContext', () => ({ useToast: () => toast }));
const quarantineStock = vi.fn();
vi.mock('../../../services/api/inventory', () => ({
  inventoryApi: {
    getQuarantinedStock: vi.fn(async () => ({ items: [], unlabeled_count: 0 })),
    quarantineStock: (...a: unknown[]) => quarantineStock(...a),
  },
}));

import { QuarantineQueue } from '../QuarantineQueue';

const UNFINISHED = 'Quarantined, but its damage write-off was not taken back. Press Quarantine again to finish it.';

describe('Mark quarantine shows the server sentence', () => {
  it.each([
    [503, UNFINISHED],
    [409, { code: 'in_progress', message: 'Another Quarantine press on this unit is still finishing. Wait a moment, then refresh.' }],
  ])('a %s', async (status, detail) => {
    toast.error.mockReset();
    quarantineStock.mockRejectedValueOnce(buildApiError({
      message: `Request failed with status code ${status}`,
      config: { method: 'patch', url: '/inventory/stock/SU-1/quarantine' },
      response: { status, data: { detail } },
    } as Parameters<typeof buildApiError>[0]));
    render(<MemoryRouter><QuarantineQueue /></MemoryRouter>);
    fireEvent.click(await screen.findByRole('button', { name: /Mark quarantine/ }));
    fireEvent.change(screen.getByPlaceholderText(/Scan or type/), { target: { value: 'SU-1' } });
    const buttons = screen.getAllByRole('button', { name: /Mark quarantine/ });
    fireEvent.click(buttons[buttons.length - 1]);
    const text = typeof detail === 'string' ? detail : detail.message;
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(text));
  });
});
