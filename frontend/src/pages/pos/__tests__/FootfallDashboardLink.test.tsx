// ============================================================================
// STORE-F02 (second entry point): the Footfall page's "Walkouts dashboard"
// back-link shows only for roles the /walkouts/dashboard route admits
// (walkoutRules.WALKOUT_DASHBOARD_ROLES). Sales Staff / Cashier reach Footfall
// but not the dashboard, so they must not get a link that ends on Unauthorized.
//
// Discriminating power: with FootfallPage reverted to base the link renders
// unconditionally and the SALES_STAFF / CASHIER cases fail.
// ============================================================================
import { describe, it, expect, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

const walkinsStatus = vi.fn();
vi.mock('../../../services/api', () => ({
  walkoutsApi: {
    walkinsStatus: (...a: unknown[]) => walkinsStatus(...a),
    conversionFeed: vi.fn().mockResolvedValue([]),
    dashboardPerStaff: vi.fn().mockResolvedValue({ items: [] }),
  },
}));

let roles: string[] = [];
vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({
    user: { id: 'u1', roles, activeRole: roles[0], activeStoreId: 'AUDTA' },
    // Same semantics as AuthContext.hasRole (SUPERADMIN/ADMIN pass everything).
    hasRole: (r: string | string[]) => {
      if (roles.includes('SUPERADMIN') || roles.includes('ADMIN')) return true;
      return (Array.isArray(r) ? r : [r]).some((x) => roles.includes(x));
    },
  }),
}));
vi.mock('../../../hooks/useIsOnlineStore', () => ({ useIsOnlineStore: () => false }));
vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() }),
}));

import { FootfallPage } from '../FootfallPage';

async function renderAs(role: string) {
  roles = [role];
  walkinsStatus.mockReset().mockResolvedValue({
    store_id: 'AUDTA', date_str: '2026-12-06', status: 'PENDING',
    staff_with_data: [], staff_missing: [], staff_names: {},
    total_walk_ins: 0, store_conversion_pct: null,
  });
  render(<MemoryRouter><FootfallPage /></MemoryRouter>);
  await waitFor(() => expect(walkinsStatus).toHaveBeenCalled());
  expect(screen.getByRole('heading', { name: /Footfall tracking/ })).toBeTruthy();
}

describe('STORE-F02 Footfall back-link follows the dashboard route roles', () => {
  it.each([['SALES_STAFF'], ['CASHIER']])('%s sees no Walkouts dashboard link', async (role) => {
    await renderAs(role);
    expect(screen.queryByRole('link', { name: /Walkouts dashboard/ })).toBeNull();
  });

  it.each([['STORE_MANAGER'], ['ACCOUNTANT']])('%s still gets the Walkouts dashboard link', async (role) => {
    await renderAs(role);
    expect(screen.getByRole('link', { name: /Walkouts dashboard/ }).getAttribute('href')).toBe('/walkouts/dashboard');
  });
});
