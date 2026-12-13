// UXP-08: a receipt finished from "Receipts still waiting" (the door the
// blocked receive stage sends staff to) shows the same draft-return handoff as
// the receive form: a link to each draft return and the not-a-credit wording.
import { render, screen, fireEvent, within, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, it, expect, vi } from 'vitest';

const api = vi.hoisted(() => ({
  getGRNs: vi.fn(),
  acceptGRN: vi.fn(),
  getGRN: vi.fn(),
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
    expect(note).toHaveTextContent('GRN-0500: 2 accepted pieces added to stock by this press; 1 rejected piece in quarantine.');
    expect(note).toHaveTextContent("Next, Accounts: book the vendor's bill against this receipt in Purchase Invoices (Create from GRN), for the accepted pieces only.");
    expect(within(note).getByRole('link', { name: 'VR-GRN-G1-0' })).toHaveAttribute(
      'href', '/purchase/vendor-returns?return_id=VR-GRN-G1-0');
    expect(note).toHaveTextContent(/A draft return is not a posted credit and records no money/);
    expect(note).toHaveTextContent(/confirm replacement or credit; Accounts price it/);
    expect(note).not.toHaveTextContent(/owes/);
  });

  const pendingOne = () => api.getGRNs.mockImplementation(async ({ status }: { status: string }) => ({
    grns: status === 'PENDING' ? [{ grn_id: 'G1', grn_number: 'GRN-0500', status: 'PENDING', items: [{}] }] : [],
  }));
  const mount = () => render(
    <MemoryRouter>
      <PendingReceipts storeId="S1" refreshKey={0} highlight={null} onAccepted={vi.fn()} onChanged={vi.fn()} />
    </MemoryRouter>,
  );

  it('lost acknowledgement: the retry is refused "not pending", the receipt reads back ACCEPTED, and the same draft return is linked', async () => {
    pendingOne();
    api.acceptGRN.mockRejectedValueOnce(new Error('GRN is not pending'));
    api.getGRN.mockResolvedValueOnce({
      grn_id: 'G1', status: 'ACCEPTED', units_added: 2, quarantined_units: 1, rejection_return_ids: ['VR-GRN-G1-0'],
    });
    toast.error.mockClear();
    mount();
    fireEvent.click(await screen.findByRole('button', { name: /Add to stock/ }));
    const note = await screen.findByTestId('receipt-handoff');
    expect(note).toHaveTextContent('GRN-0500: already in stock (the accept went through; nothing was added twice): 2 accepted pieces; 1 rejected piece in quarantine.');
    expect(note).toHaveTextContent(/for the accepted pieces only/);
    expect(within(note).getByRole('link', { name: 'VR-GRN-G1-0' })).toHaveAttribute(
      'href', '/purchase/vendor-returns?return_id=VR-GRN-G1-0');
    expect(toast.error).not.toHaveBeenCalled();
  });

  it('a refused accept that did NOT finish (still PENDING) stays an error, with no handoff', async () => {
    pendingOne();
    api.acceptGRN.mockRejectedValueOnce(new Error('Rejected-goods posting is incomplete.'));
    api.getGRN.mockResolvedValueOnce({ grn_id: 'G1', status: 'PENDING' });
    toast.error.mockClear();
    mount();
    fireEvent.click(await screen.findByRole('button', { name: /Add to stock/ }));
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith('Rejected-goods posting is incomplete.', 20000));
    expect(screen.queryByTestId('receipt-handoff')).toBeNull();
  });

  it('a counter role read-back without return ids still points to Vendor Returns', async () => {
    pendingOne();
    api.acceptGRN.mockRejectedValueOnce(new Error('GRN is not pending'));
    api.getGRN.mockResolvedValueOnce({ grn_id: 'G1', status: 'ACCEPTED', total_accepted: 2, total_rejected: 1 });
    mount();
    fireEvent.click(await screen.findByRole('button', { name: /Add to stock/ }));
    const note = await screen.findByTestId('receipt-handoff');
    expect(within(note).getByRole('link', { name: 'Vendor Returns' })).toHaveAttribute('href', '/purchase/vendor-returns');
  });
});
