// ============================================================================
// Pre-Codex check on PR #1470 (same defect class as STORE-F02): the Daily
// Scorecard's "Go to Footfall" link shows only to roles the /pos/footfall
// route admits (walkoutRules.FOOTFALL_ROUTE_ROLES, the route's own list).
// An Accountant keeps the banner sentence but gets no link that ends on
// Unauthorized. No access is widened: ACCOUNTANT is NOT added to the route.
// ============================================================================
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

vi.mock('../../../services/api', () => ({
  incentiveApi: {
    getSettings: vi.fn().mockResolvedValue({ eligibility_bands: [], visibility: 'self' }),
    listDaily: vi.fn().mockResolvedValue({ items: [], visibility: 'self' }),
    createBulk: vi.fn(),
    deleteDaily: vi.fn(),
  },
  walkoutsApi: {
    walkinsStatus: vi.fn().mockResolvedValue({ status: 'PENDING', staff_missing: [] }),
  },
}));
vi.mock('../../../services/api/stores', () => ({
  adminUserApi: { getUsers: vi.fn().mockResolvedValue([]) },
}));

let roles: string[] = [];
vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({
    user: { user_id: 'u1', roles, activeStoreId: 'BV-TEST-01' },
    hasRole: (r: string | string[]) =>
      roles.includes('SUPERADMIN') || roles.includes('ADMIN') ||
      (Array.isArray(r) ? r : [r]).some((x) => roles.includes(x)),
  }),
}));
vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() }),
}));

import { DailyScorecardPage } from '../DailyScorecardPage';
import { FOOTFALL_ROUTE_ROLES } from '../../walkouts/walkoutRules';

function renderPage() {
  return render(<MemoryRouter><DailyScorecardPage /></MemoryRouter>);
}

describe('Daily Scorecard footfall link follows the /pos/footfall route roles', () => {
  beforeEach(() => { roles = []; });

  it('route list is unchanged and has no Accountant', () => {
    expect(FOOTFALL_ROUTE_ROLES).toEqual(
      ['SUPERADMIN', 'ADMIN', 'AREA_MANAGER', 'STORE_MANAGER', 'CASHIER', 'SALES_STAFF', 'OPTOMETRIST'],
    );
  });

  it('ACCOUNTANT sees the banner but no Go to Footfall link', async () => {
    roles = ['ACCOUNTANT'];
    renderPage();
    await waitFor(() => expect(screen.getByText(/Conversion scores will be blocked/)).toBeTruthy());
    expect(screen.queryByRole('link', { name: /Go to Footfall/ })).toBeNull();
  });

  it('STORE_MANAGER (control) gets the link to /pos/footfall', async () => {
    roles = ['STORE_MANAGER'];
    renderPage();
    await waitFor(() => expect(screen.getByRole('link', { name: /Go to Footfall/ })).toBeTruthy());
    expect(screen.getByRole('link', { name: /Go to Footfall/ }).getAttribute('href')).toBe('/pos/footfall');
  });
});
