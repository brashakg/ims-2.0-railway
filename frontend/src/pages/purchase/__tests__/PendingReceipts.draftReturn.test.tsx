// UXP-08: a receipt finished from "Receipts still waiting" (the door the
// blocked receive stage sends staff to) shows the same draft-return handoff as
// the receive form: a link to each draft return and the not-a-credit wording.
import { render, screen, fireEvent, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi } from 'vitest';

const api = vi.hoisted(() => ({
  getGRNs: vi.fn(),
  acceptGRN: vi.fn(),
}));
const toast = vi.hoisted(() => ({ success: vi.fn(), warning: vi.fn(), error: vi.fn(), info: vi.fn() }));
vi.mock('../../../services/api/inventory', () => ({ vendorsApi: api }));
vi.mock('../../../context/ToastContext', () => ({ useToast: () => toast }));

import { PendingReceipts } from '../PendingReceipts';

describe('Receipts still waiting: Add to stock with a rejected piece', () => {
  it('keeps the draft supplier return on screen, linked, and says it is not a credit', async () => {
    api.getGRNs.mockImplementation(async ({ status }: { status: string }) => ({
      grns: status === 'PENDING'
        ? [{ grn_id: 'G1', grn_number: 'GRN-0500', status: 'PENDING', items: [{}] }]
        : [],
    }));
    api.acceptGRN.mockResolvedValueOnce({
      grn_status: 'ACCEPTED', units_added: 2, quarantined_units: 1, rejection_return_ids: ['VR-GRN-G1-0'],
    });
    render(
      <MemoryRouter>
        <PendingReceipts storeId="S1" refreshKey={0} highlight={null} onAccepted={vi.fn()} onChanged={vi.fn()} />
      </MemoryRouter>,
    );
    fireEvent.click(await screen.findByRole('button', { name: /Add to stock/ }));
    const note = await screen.findByTestId('receipt-handoff');
    expect(note).toHaveTextContent('GRN-0500: rejected pieces are in quarantine.');
    expect(within(note).getByRole('link', { name: 'VR-GRN-G1-0' })).toHaveAttribute(
      'href', '/purchase/vendor-returns?return_id=VR-GRN-G1-0');
    expect(note).toHaveTextContent(/A draft return is not a posted credit and records no money/);
    expect(note).toHaveTextContent(/confirm replacement or credit; Accounts price it/);
    expect(note).not.toHaveTextContent(/owes/);
  });
});
