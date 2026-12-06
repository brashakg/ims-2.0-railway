// HQ-SETTINGS-A11Y-01 (Codex 2026-12-05): the Auto-Escalation Timeout input
// had visible wording but no programmatic name (input.labels=[]). Each open
// workflow card's input is now named by its own label (unique ids, so two
// open cards never share one).
import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() }),
}));
vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({ user: { id: 'u-admin', roles: ['ADMIN'] } }),
}));
vi.mock('../ApprovalPinSection', () => ({ ApprovalPinSection: () => null }));
const { wf } = vi.hoisted(() => ({
  wf: (id: string, name: string, escalationTimeout: number) => ({
    id, type: 'REFUND', name, description: '', isEnabled: true, thresholdType: 'ALWAYS',
    approverRoles: ['ADMIN'], escalationTimeout, notifyOnRequest: true, notifyOnApproval: true,
  }),
}));
vi.mock('../../../services/api/settings', () => ({
  settingsApi: {
    getApprovalWorkflows: vi.fn().mockResolvedValue({
      workflows: [wf('wf-1', 'Refund Approval', 25), wf('wf-2', 'Discount Approval', 24)],
    }),
    updateApprovalWorkflows: vi.fn(),
  },
}));

import { ApprovalWorkflows } from '../ApprovalWorkflows';

describe('Approval workflow timeout input', () => {
  it('is named "Auto-Escalation Timeout" in every open card, each by its own label', async () => {
    render(<MemoryRouter><ApprovalWorkflows /></MemoryRouter>);
    await screen.findByText('Refund Approval');
    screen.getAllByTitle('Configure').forEach((b) => fireEvent.click(b));
    const inputs = screen.getAllByRole('spinbutton', { name: 'Auto-Escalation Timeout' });
    expect(inputs.map((i) => (i as HTMLInputElement).value)).toEqual(['25', '24']);
    expect(new Set(inputs.map((i) => i.id)).size).toBe(2);
  });
});
