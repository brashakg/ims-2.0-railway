// STORE-B4-02 (Codex 2026-12-05): the manager's Leave Requests card showed no
// one. The server now names each row (employee_name, falling back to the id);
// the card renders that name, and if a row still arrives with no name it shows
// the stable id, and with neither "Unknown employee" -- never a blank.
// Real hrApi mapping; only the HTTP client is stubbed with the server's shape.
import { describe, it, expect, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

const ROWS = [
  { leave_id: 'L1', employee_id: 'E1', employee_name: 'Asha Kumari', leave_type: 'CASUAL', from_date: '2026-12-21', to_date: '2026-12-21', status: 'PENDING' },
  { leave_id: 'L2', employee_id: 'GHOST', employee_name: '', leave_type: 'CASUAL', from_date: '2026-12-22', to_date: '2026-12-22', status: 'PENDING' },
  { leave_id: 'L3', leave_type: 'SICK', from_date: '2026-12-23', to_date: '2026-12-23', status: 'APPROVED' },
];
vi.mock('../../../services/api/client', () => ({
  default: { get: vi.fn(async (url: string) => ({ data: url === '/hr/leaves' ? { leaves: ROWS, total: 3 } : {} })) },
}));
vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({ user: { id: 'M1', roles: ['STORE_MANAGER'], activeStoreId: 'AUDTA' }, hasRole: () => true }),
}));

import { HRLeavePage } from '../HRLeavePage';

describe('HRLeavePage names who asked for leave', () => {
  it('shows the server name, else the employee id, else "Unknown employee"', async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={qc}><HRLeavePage /></QueryClientProvider>);
    expect(await screen.findByText('Asha Kumari')).toBeInTheDocument();
    expect(screen.getByText('GHOST')).toBeInTheDocument();
    expect(screen.getByText('Unknown employee')).toBeInTheDocument();
    // The pending ones are still decided from the same card.
    expect(screen.getAllByRole('button', { name: /Approve/ }).length).toBeGreaterThanOrEqual(2);
  });
});
