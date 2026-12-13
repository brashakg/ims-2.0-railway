// ============================================================================
// STORE-F01 / D161 + STORE-F02 (Codex re-audit 2026-12-05).
//
// F01: the follow-up picker offers exactly the server's
// `allowed_followup_modes` - a no-phone walkout gets In person only (default
// selected, warning shown), so the form can no longer submit a WhatsApp round
// the walkout cannot reach. The server refuses it too
// (backend/tests/test_walkouts_followup_destination.py).
// F02: the Walkouts page shows the Dashboard link only to roles the
// /walkouts/dashboard route admits (one list: walkoutRules.WALKOUT_DASHBOARD_ROLES);
// Sales Staff / Cashier no longer get a link that ends on Unauthorized.
//
// Discriminating power: with FollowUpPanel / WalkoutsPage reverted to base,
// the no-phone and Sales Staff cases fail (WHATSAPP option present and
// default; Dashboard link rendered).
// ============================================================================
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { Walkout } from '../../../types';

const appendFollowUp = vi.fn();
const listWalkouts = vi.fn();
const getStoreUsers = vi.fn();

vi.mock('../../../services/api', () => ({
  walkoutsApi: {
    appendFollowUp: (...a: unknown[]) => appendFollowUp(...a),
    listWalkouts: (...a: unknown[]) => listWalkouts(...a),
  },
}));
vi.mock('../../../services/api/stores', () => ({
  adminUserApi: { getUsers: vi.fn().mockResolvedValue([]) },
  adminStoreApi: { getStoreUsers: (...a: unknown[]) => getStoreUsers(...a) },
}));

let roles: string[] = [];
vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({
    user: { id: 'u1', roles, activeRole: roles[0], activeStoreId: 'S1' },
    // Same semantics as AuthContext.hasRole (SUPERADMIN/ADMIN pass everything).
    hasRole: (r: string | string[]) => {
      if (roles.includes('SUPERADMIN') || roles.includes('ADMIN')) return true;
      return (Array.isArray(r) ? r : [r]).some((x) => roles.includes(x));
    },
  }),
}));
vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() }),
}));

import { FollowUpPanel } from '../FollowUpPanel';
import { WalkoutsPage } from '../WalkoutsPage';
import { WALKOUT_DASHBOARD_ROLES } from '../walkoutRules';

function renderList() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter><WalkoutsPage /></MemoryRouter>
    </QueryClientProvider>,
  );
}

function walkout(over: Partial<Walkout>): Walkout {
  return {
    walkout_id: 'WO-T-1', store_id: 'S1', date: '2026-12-06', date_str: '2026-12-06',
    customer_id: null, customer_name: 'Visitor', mobile: '',
    age_group: 'NOT KNOWN', gender: 'NOT KNOWN', product_interested: 'FRAME',
    has_prescription: 'NOT KNOWN', displayed_price_range: 'NOT KNOWN',
    required_price_range: 'NOT KNOWN', primary_walkout_reason: 'BUDGET/PRICE',
    secondary_walkout_reason: null, brand_interest: '', competitor_mentioned: '',
    purchase_planned_in: 'NOT KNOWN', sales_person_id: 'u1', followups: [],
    result: null, result_set_at: null, converted_order_id: null, action_remarks: '',
    created_at: '', created_by: 'u1', updated_at: '',
    ...over,
  };
}

function openRound1(w: Walkout) {
  render(<FollowUpPanel walkout={w} canEdit onChanged={vi.fn()} storeId="S1" />);
  fireEvent.click(screen.getByRole('button', { name: /Schedule round 1/ }));
  // Found by content (not the new aria-label) so the base build is measured fairly.
  const select = screen.getAllByRole('combobox').find((el) =>
    within(el).queryAllByRole('option').some((o) => (o as HTMLOptionElement).value === 'IN-PERSON'),
  ) as HTMLSelectElement;
  return { select, options: within(select).getAllByRole('option').map((o) => (o as HTMLOptionElement).value) };
}

describe('STORE-F01 follow-up picker uses the server destination rule', () => {
  beforeEach(() => {
    roles = ['SALES_STAFF'];
    appendFollowUp.mockReset().mockResolvedValue(walkout({}));
  });

  it('no-phone walkout: only In person is offered, selected and submitted, with the reason shown', async () => {
    const { select, options } = openRound1(walkout({ mobile: '', allowed_followup_modes: ['IN-PERSON'] }));
    expect(options).toEqual(['IN-PERSON']);
    expect(select.value).toBe('IN-PERSON');
    expect(screen.getByText(/only follow-up you can schedule is In person/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Schedule' }));
    await waitFor(() => expect(appendFollowUp).toHaveBeenCalledTimes(1));
    expect(appendFollowUp.mock.calls[0][1].mode).toBe('IN-PERSON');
  });

  it('phone walkout (control): server modes offered (no Email), WhatsApp default, no warning', () => {
    const { select, options } = openRound1(walkout({
      mobile: '9876501234',
      allowed_followup_modes: ['CALL', 'WHATSAPP', 'SMS', 'IN-PERSON'],
    }));
    expect(options).toEqual(['CALL', 'WHATSAPP', 'SMS', 'IN-PERSON']);
    expect(select.value).toBe('WHATSAPP');
    expect(screen.queryByText(/only follow-up you can schedule is In person/)).toBeNull();
  });
});

describe('STORE-F02 Dashboard link follows the dashboard route roles', () => {
  beforeEach(() => {
    listWalkouts.mockReset().mockResolvedValue({ items: [], total: 0, skip: 0, limit: 50 });
    getStoreUsers.mockReset().mockResolvedValue([]);
  });

  it('route list itself is unchanged: managers + accounts, not Sales Staff / Cashier', () => {
    expect(WALKOUT_DASHBOARD_ROLES).toEqual(['SUPERADMIN', 'ADMIN', 'AREA_MANAGER', 'STORE_MANAGER', 'ACCOUNTANT']);
  });

  it.each([['SALES_STAFF'], ['CASHIER']])('%s sees no Dashboard link', async (role) => {
    roles = [role];
    renderList();
    await waitFor(() => expect(listWalkouts).toHaveBeenCalled());
    expect(screen.queryByRole('link', { name: /Dashboard/ })).toBeNull();
    expect(screen.getByRole('button', { name: /Log Walkout/ })).toBeTruthy();
  });

  it.each([['STORE_MANAGER'], ['ACCOUNTANT'], ['AREA_MANAGER']])('%s still gets the Dashboard link', async (role) => {
    roles = [role];
    renderList();
    await waitFor(() => expect(listWalkouts).toHaveBeenCalled());
    expect(screen.getByRole('link', { name: /Dashboard/ }).getAttribute('href')).toBe('/walkouts/dashboard');
  });
});

describe('UXP-26 Walkouts list filters by staff NAME, not a typed user ID', () => {
  beforeEach(() => {
    roles = ['STORE_MANAGER'];
    listWalkouts.mockReset().mockResolvedValue({ items: [], total: 0, skip: 0, limit: 50 });
    getStoreUsers.mockReset().mockResolvedValue({ users: [
      { user_id: 'user-akshay', name: 'Akshay Kumar' },
      { user_id: 'user-rekha', name: 'Rekha Shah' },
    ] });
  });

  it('lists the store staff by name and sends the chosen user id', async () => {
    renderList();
    await waitFor(() => expect(screen.getByRole('option', { name: 'Akshay Kumar' })).toBeTruthy());
    expect(getStoreUsers).toHaveBeenCalledWith('S1', { activeOnly: true });
    expect(screen.queryByPlaceholderText('user-akshay')).toBeNull();
    expect(screen.queryByText('Sales person ID')).toBeNull();
    const select = screen.getByRole('option', { name: 'Akshay Kumar' }).closest('select') as HTMLSelectElement;
    expect(within(select).getAllByRole('option').map((o) => o.textContent)).toEqual(['All staff', 'Akshay Kumar', 'Rekha Shah']);
    fireEvent.change(select, { target: { value: 'user-rekha' } });
    await waitFor(() => expect(listWalkouts).toHaveBeenLastCalledWith(expect.objectContaining({ sales_person_id: 'user-rekha' })));
  });
});
