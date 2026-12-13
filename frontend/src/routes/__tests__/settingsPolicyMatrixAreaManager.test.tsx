// ============================================================================
// D160 (residual p3f1): Area Manager has NO Policy Matrix screen. The section
// is gated SUPERADMIN / ADMIN / ACCOUNTANT / STORE_MANAGER (settingsSections),
// so the rail hides it and a direct /settings/policies lands on Unauthorized.
// Area Manager reads the till variance band through the API (GET) only; the
// PUT stays 403 (backend rbac_policy). Control: STORE_MANAGER reaches it.
// ============================================================================
import { Suspense } from 'react';
import { render, screen, fireEvent } from '@testing-library/react';
import { describe, it, expect, beforeEach, vi } from 'vitest';

const AUTH = { roles: ['AREA_MANAGER'] as string[] };
vi.mock('../../context/AuthContext', () => ({
  useAuth: () => ({
    user: { id: 'u1', name: 'Guard User', roles: AUTH.roles, activeRole: AUTH.roles[0], activeStoreId: 'BV-BOK-01' },
    isAuthenticated: true,
    isLoading: false,
    hasRole: (roles?: string[]) => !roles || roles.some((r) => AUTH.roles.includes(r)),
    hasPermission: () => true,
    hasModuleAccess: () => true,
  }),
}));
// The form itself is covered by PolicyTillVarianceAreaManager.test.tsx.
vi.mock('../../components/settings/PolicySchemaForm', () => ({
  PolicySchemaForm: () => <div data-testid="policy-form" />,
}));

import { MemoryRouter, Routes, useLocation } from 'react-router-dom';
import { settingsRoutes } from '../settingsRoutes';
import { ToastProvider } from '../../context/ToastContext';

const FIND = { timeout: 20000 };

function LocationProbe() {
  const { pathname } = useLocation();
  return <div data-testid="location">{pathname}</div>;
}

function renderAt(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <ToastProvider>
        <LocationProbe />
        <Suspense fallback={<div data-testid="lazy-loading" />}>
          <Routes>{settingsRoutes}</Routes>
        </Suspense>
      </ToastProvider>
    </MemoryRouter>,
  );
}

beforeEach(() => { AUTH.roles = ['AREA_MANAGER']; });

describe('D160: /settings/policies by role', () => {
  it('AREA_MANAGER: direct URL ends on /unauthorized, no policy form', async () => {
    renderAt('/settings/policies');
    expect(await screen.findByText('/unauthorized', undefined, FIND)).toBeInTheDocument();
    expect(screen.queryByTestId('policy-form')).toBeNull();
  }, 30000);

  it('AREA_MANAGER: the settings rail offers no Policy Matrix link', async () => {
    renderAt('/settings/reminders');
    const search = await screen.findByPlaceholderText(/Find a setting/, undefined, FIND);
    fireEvent.change(search, { target: { value: 'Policy Matrix' } });
    expect(screen.queryByRole('link', { name: /Policy Matrix/ })).toBeNull();
  }, 30000);

  it.each([['STORE_MANAGER'], ['ACCOUNTANT']])('%s (control): reaches the Policy Matrix section and its rail link', async (role) => {
    AUTH.roles = [role];
    renderAt('/settings/policies');
    expect(await screen.findByTestId('policy-form', undefined, FIND)).toBeInTheDocument();
    expect(screen.getByTestId('location').textContent).toBe('/settings/policies');
    fireEvent.change(screen.getByPlaceholderText(/Find a setting/), { target: { value: 'Policy Matrix' } });
    expect(screen.getByRole('link', { name: /Policy Matrix/ })).toBeInTheDocument();
  }, 30000);
});
