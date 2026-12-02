// ============================================================================
// IMS 2.0 - an approvals count that could not be read shows no number (F-1411-D)
// ============================================================================
// The Pending tab carried the last count it read: after an approve/reject the
// screen re-reads the inbox, and when that read failed the tab still said
// "Pending (2)" beside "could not be read" -- a stale count (and a false 0
// once the list had emptied). A count that could not be read is now shown
// without a number; a later successful read shows the true count.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';

const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() }));
vi.mock('../../../context/ToastContext', () => ({ useToast: () => toast }));
vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({ user: { id: 'u-admin', roles: ['ADMIN'] }, hasRole: () => true }),
}));
vi.mock('../../../components/settings/ApprovalPinSection', () => ({ ApprovalPinSection: () => null }));
vi.mock('../../../components/approvals/ApprovalRequestCard', () => ({
  ApprovalRequestCard: ({ request, onApprove }: { request: { request_id: string }; onApprove: (r: unknown) => void }) => (
    <button type="button" onClick={() => onApprove(request)}>approve {request.request_id}</button>
  ),
}));
vi.mock('../../../components/approvals/PINApproveModal', () => ({
  PINApproveModal: ({ onDone }: { onDone: () => void }) => (
    <button type="button" onClick={onDone}>pin done</button>
  ),
}));
const api = vi.hoisted(() => ({ getInbox: vi.fn(), getMyRequests: vi.fn() }));
vi.mock('../../../services/api/approvals', () => ({ approvalsApi: api }));

import { ApprovalInboxPage } from '../ApprovalInboxPage';
import { PendingApprovalsPage } from '../../returns/PendingApprovalsPage';

const unreadable = { response: { status: 503, data: { detail: { error: 'approval_unreadable' } } } };
const row = (id: string) => ({
  request_id: id, action_type: 'REFUND_APPROVAL_MATRIX', status: 'REQUESTED', amount: 100,
  created_at: '2026-11-29T05:00:00Z', expires_at: '2026-11-29T06:00:00Z',
});
const two = { requests: [row('R1'), row('R2')], total: 2 };
const one = { requests: [row('R2')], total: 1 };

describe.each([
  { name: 'approvals inbox', Page: ApprovalInboxPage },
  { name: 'refund approvals', Page: PendingApprovalsPage },
])('$name Pending count (F-1411-D)', ({ Page }) => {
  beforeEach(() => vi.clearAllMocks());

  it('a failed re-read shows no number, and the next good read the true count', async () => {
    api.getInbox.mockResolvedValue(two);
    render(<Page />);
    expect(await screen.findByRole('button', { name: 'Pending (2)' })).toBeTruthy();

    api.getInbox.mockRejectedValue(unreadable);
    fireEvent.click(screen.getByRole('button', { name: 'approve R1' }));
    fireEvent.click(screen.getByRole('button', { name: 'pin done' }));
    await screen.findByRole('alert');
    expect(screen.getByRole('button', { name: 'Pending' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: /Pending \(\d+\)/ })).toBeNull();

    api.getInbox.mockResolvedValue(one);
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByRole('button', { name: 'Pending (1)' })).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
  });
});
