// ============================================================================
// Settings > Approvals never shows a pending count it did not read (F-1411-D)
// ============================================================================
// The Approval Workflows tab showed a "0 Pending Approvals" tile and "No pending
// approvals." from a list that was never loaded from anywhere: a permanent
// false zero (the same class as the approvals badge answering 0 on a failed
// read). Pending requests live in the approvals inbox; this tab now points
// there and states no count of its own.

import { describe, it, expect, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() }),
}));
vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({ user: { id: 'u-admin', roles: ['ADMIN'] } }),
}));
vi.mock('../ApprovalPinSection', () => ({ ApprovalPinSection: () => null }));
vi.mock('../../../services/api/settings', () => ({
  settingsApi: {
    getApprovalWorkflows: vi.fn().mockResolvedValue({ workflows: [] }),
    updateApprovalWorkflows: vi.fn(),
  },
}));

import { ApprovalWorkflows } from '../ApprovalWorkflows';

describe('Approval Workflows tab (F-1411-D)', () => {
  it('states no pending count; it links to the approvals inbox instead', async () => {
    render(
      <MemoryRouter>
        <ApprovalWorkflows />
      </MemoryRouter>,
    );
    const link = await screen.findByRole('link', { name: /approvals inbox/i });
    expect(link.getAttribute('href')).toBe('/approvals');
    expect(screen.queryByText(/pending approval/i)).toBeNull();
    expect(screen.queryByText(/no pending approvals/i)).toBeNull();
  });
});
