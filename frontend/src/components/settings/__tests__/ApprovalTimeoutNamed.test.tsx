// HQ-SETTINGS-A11Y-01 (Codex 2026-12-05): the Auto-Escalation Timeout input
// had visible wording but no programmatic name (input.labels=[]). Each open
// workflow card's input is now named by its own label (unique ids, so two
// open cards never share one).
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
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
// A tiny stand-in server: PUT stores what it was sent, GET answers it, so a
// remount reads back exactly what the save sent (the "reload").
const server = vi.hoisted(() => ({ stored: [] as unknown[] }));
const api = vi.hoisted(() => ({
  getApprovalWorkflows: vi.fn(async () => ({ workflows: JSON.parse(JSON.stringify(server.stored)) })),
  updateApprovalWorkflows: vi.fn(async (next: unknown[]) => { server.stored = JSON.parse(JSON.stringify(next)); return {}; }),
}));
vi.mock('../../../services/api/settings', () => ({ settingsApi: api }));

import { ApprovalWorkflows } from '../ApprovalWorkflows';

beforeEach(() => {
  api.updateApprovalWorkflows.mockClear();
  server.stored = [wf('wf-1', 'Refund Approval', 25), wf('wf-2', 'Discount Approval', 24)];
});

describe('Approval workflow trigger controls (UXP-28)', () => {
  it('the Trigger Condition select and the threshold input carry names', async () => {
    render(<MemoryRouter><ApprovalWorkflows /></MemoryRouter>);
    await screen.findByText('Refund Approval');
    fireEvent.click(screen.getAllByTitle('Configure')[0]);
    const select = screen.getByRole('combobox', { name: 'Trigger Condition' });
    fireEvent.change(select, { target: { value: 'PERCENTAGE' } });
    expect(screen.getByRole('spinbutton', { name: 'Threshold percentage' })).toBeInTheDocument();
    fireEvent.change(select, { target: { value: 'AMOUNT' } });
    expect(screen.getByRole('spinbutton', { name: /Threshold amount/ })).toBeInTheDocument();
  });
});

describe('Approval workflow timeout input', () => {
  it('is named "Auto-Escalation Timeout" in every open card, each by its own label', async () => {
    render(<MemoryRouter><ApprovalWorkflows /></MemoryRouter>);
    await screen.findByText('Refund Approval');
    screen.getAllByTitle('Configure').forEach((b) => fireEvent.click(b));
    const inputs = screen.getAllByRole('spinbutton', { name: 'Auto-Escalation Timeout' });
    expect(inputs.map((i) => (i as HTMLInputElement).value)).toEqual(['25', '24']);
    expect(new Set(inputs.map((i) => i.id)).size).toBe(2);
  });

  it('is edited by keyboard through its name, saves only that field, and reads back after a reload', async () => {
    const user = userEvent.setup();
    const before = JSON.parse(JSON.stringify(server.stored));
    render(<MemoryRouter><ApprovalWorkflows /></MemoryRouter>);
    await screen.findByText('Refund Approval');
    await user.click(screen.getAllByTitle('Configure')[0]);
    const input = screen.getByRole('spinbutton', { name: 'Auto-Escalation Timeout' });
    await user.tripleClick(input);
    await user.keyboard('48');
    expect(input).toHaveValue(48);
    await user.click(screen.getByRole('button', { name: /Save Configuration/ }));
    await waitFor(() => expect(api.updateApprovalWorkflows).toHaveBeenCalledTimes(1));
    // The payload: wf-1 differs ONLY in its timeout; wf-2 is untouched (roles,
    // enabled and threshold flags stay as they were).
    const sent = api.updateApprovalWorkflows.mock.calls[0][0] as Array<Record<string, unknown>>;
    expect(sent).toEqual([{ ...before[0], escalationTimeout: 48 }, before[1]]);

    // Reload: a fresh mount reads the saved list back.
    cleanup();
    render(<MemoryRouter><ApprovalWorkflows /></MemoryRouter>);
    await screen.findByText('Refund Approval');
    screen.getAllByTitle('Configure').forEach((b) => fireEvent.click(b));
    const inputs = screen.getAllByRole('spinbutton', { name: 'Auto-Escalation Timeout' });
    expect(inputs.map((i) => (i as HTMLInputElement).value)).toEqual(['48', '24']);
  });
});
