// L1-F03 + L1-F04 (audit 2026-11-04): the two staff-creation doors -- Settings
// > Users (User Management) and Staff Onboarding (the wizard) -- must share one
// rule for (a) the default discount authority and (b) the roles on offer.
//   L1-F03: User Management started every new person at a 10% discount
//   override (an Accountant became effectively 10%), and its Discount Cap box
//   showed `value || 10`, so a typed or stored 0 read as 10.
//   L1-F04: User Management offered no Cashier / Design Manager; the wizard
//   offered Cashier but no Design Manager.
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import userEvent from '@testing-library/user-event';

let currentRoles: string[] = [];
let listed: Record<string, unknown>[] = [];
const createUser = vi.fn();

vi.mock('../../../context/AuthContext', async (orig) => ({
  ...(await orig<Record<string, unknown>>()),
  useAuth: () => ({
    user: { id: 'me', roles: currentRoles, activeRole: currentRoles[0], storeIds: ['S1'], activeStoreId: 'S1' },
    hasRole: (want: string | string[]) =>
      currentRoles.includes('SUPERADMIN') || currentRoles.includes('ADMIN') || [want].flat().some((r) => currentRoles.includes(r)),
  }),
}));

vi.mock('../../../services/api', async (orig) => ({
  ...(await orig<Record<string, unknown>>()),
  adminUserApi: {
    getUsers: () => Promise.resolve(listed),
    createUser: (...a: unknown[]) => createUser(...a),
    updateUser: vi.fn(),
    resetPassword: vi.fn(),
    setPassword: vi.fn(),
    getPermissionOptions: () => Promise.resolve({
      schema_version: 1,
      discount_cap_field: '__discount_cap__',
      grantable: [],
      role_deltas: {
        SALES_STAFF: { defaults: [], commonOverrides: [
          { key: '__discount_cap__', label: 'Maximum discount this person can give', type: 'number', default: 10, hard_floor_note: null },
        ] },
      },
    }),
  },
  adminStoreApi: { getStores: () => Promise.resolve({ stores: [] }) },
}));

import { ToastProvider } from '../../../context/ToastContext';
import { UserManagementSection } from '../SettingsAuth';
import SetupPage from '../SetupPage';

beforeEach(() => {
  createUser.mockReset();
  createUser.mockResolvedValue({ user_id: 'new-1' });
  listed = [];
});

const norm = (s: string) => s.trim().toLowerCase();

async function userManagementRoleLabels(role: string): Promise<string[]> {
  currentRoles = [role];
  const { unmount } = render(<ToastProvider><UserManagementSection /></ToastProvider>);
  fireEvent.click(await screen.findByRole('button', { name: /Add User/ }));
  const heading = screen.getByRole('heading', { name: 'Add New User' });
  const modal = heading.closest('div.bg-white') as HTMLElement;
  const rolesBlock = within(modal).getByText('Roles *').parentElement as HTMLElement;
  const labels = [...rolesBlock.querySelectorAll('label span')].map((s) => norm(s.textContent || ''));
  unmount();
  return labels;
}

async function wizardRoleLabels(role: string): Promise<string[]> {
  currentRoles = [role];
  const { unmount } = render(<MemoryRouter><ToastProvider><SetupPage /></ToastProvider></MemoryRouter>);
  fireEvent.click(screen.getByRole('button', { name: /Onboard Employee/ }));
  fireEvent.change(screen.getByLabelText('Full Name *'), { target: { value: 'Priya Sharma' } });
  fireEvent.change(screen.getByLabelText('Mobile Number *'), { target: { value: '9876543210' } });
  fireEvent.change(screen.getByLabelText('Email *'), { target: { value: 'priya@example.com' } });
  fireEvent.click(screen.getByRole('button', { name: /Continue/ }));
  await screen.findByText('What will they do?');
  const labels = [...document.querySelectorAll('button span.text-sm.font-semibold')].map((s) => norm(s.textContent || ''));
  unmount();
  return labels;
}

describe('L1-F04: both doors offer the same roles for the same actor', () => {
  it.each(['ADMIN', 'SUPERADMIN'])('%s sees one role list in User Management and Staff Onboarding', async (role) => {
    const um = await userManagementRoleLabels(role);
    const wiz = await wizardRoleLabels(role);
    expect(um).toContain('cashier');
    expect(um).toContain('design manager');
    expect(wiz).toContain('design manager');
    expect([...um].sort()).toEqual([...wiz].sort());
    // SUPERADMIN is never offered to an ADMIN by either door.
    if (role === 'ADMIN') expect(um.some((l) => l.startsWith('superadmin'))).toBe(false);
  });
});

describe('L1-F03: User Management creates with the role default, never a silent 10%', () => {
  it('a new Accountant is sent with NO discount override (server stores the role baseline, 0%)', async () => {
    currentRoles = ['SUPERADMIN'];
    render(<ToastProvider><UserManagementSection /></ToastProvider>);
    fireEvent.click(await screen.findByRole('button', { name: /Add User/ }));
    const modal = screen.getByRole('heading', { name: 'Add New User' }).closest('div.bg-white') as HTMLElement;
    const texts = modal.querySelectorAll('input[type="text"]');
    fireEvent.change(texts[0], { target: { value: 'acct1' } });
    fireEvent.change(texts[1], { target: { value: 'Asha Accountant' } });
    fireEvent.change(modal.querySelector('input[type="email"]')!, { target: { value: 'asha@example.com' } });
    fireEvent.change(modal.querySelector('input[type="password"]')!, { target: { value: 'Temp@1234' } });
    fireEvent.click(within(modal).getByText(/^accountant$/i).closest('label')!.querySelector('input')!);
    fireEvent.click(within(modal).getByRole('button', { name: 'Create User' }));
    await waitFor(() => expect(createUser).toHaveBeenCalledTimes(1));
    const sent = createUser.mock.calls[0][0] as Record<string, unknown>;
    expect(sent.roles).toEqual(['ACCOUNTANT']);
    expect(sent.discountCap).toBeUndefined();
  });

  it('a stored 0 shows as 0 in the list and in the edit form (not 10)', async () => {
    currentRoles = ['SUPERADMIN'];
    listed = [
      { user_id: 'u-1', username: 'ravi', full_name: 'Ravi Sales', roles: ['SALES_STAFF'], store_ids: ['S1'],
        discount_cap: 0, effective_discount_cap: 10 },
      { user_id: 'u-2', username: 'asha', full_name: 'Asha Books', roles: ['ACCOUNTANT'], store_ids: [],
        discount_cap: 0, effective_discount_cap: 0 },
    ];
    render(<ToastProvider><UserManagementSection /></ToastProvider>);
    const ashaRow = (await screen.findByText('Asha Books')).closest('tr')!;
    // The list states the cap actually enforced (server rule): Accountant 0%.
    expect(within(ashaRow).getByText('0%')).toBeTruthy();
    const raviRow = screen.getByText('Ravi Sales').closest('tr')!;
    expect(within(raviRow).getByText('10%')).toBeTruthy();

    fireEvent.click(within(raviRow).getByTitle('Edit user'));
    const modal = screen.getByRole('heading', { name: 'Edit User' }).closest('div.bg-white') as HTMLElement;
    await within(modal).findByText('Maximum discount this person can give');
    const caps = [...modal.querySelectorAll('input[type="number"]')] as HTMLInputElement[];
    expect(caps.map((c) => c.value)).toEqual(['0']);
  });
});


describe('Codex 2026-12-05 naming residuals on these two doors', () => {
  it('HQ-UX-01: onboarding names the real maintenance screen and links to it', () => {
    currentRoles = ['ADMIN'];
    render(<MemoryRouter><ToastProvider><SetupPage /></ToastProvider></MemoryRouter>);
    expect(screen.queryByText(/Users & Roles/)).toBeNull();
    const link = screen.getByRole('link', { name: /Settings → User Management/ });
    expect(link.getAttribute('href')).toBe('/settings/users');
  });

  // HQ-FINAL-A11Y-01: the X is reached and pressed from the KEYBOARD (Shift+Tab
  // out of the first field, then Space / Enter), is announced as "Close", and
  // closing a FILLED draft -- by the X or by Cancel -- creates nobody and the
  // next Add User opens empty.
  async function openFilledDraft(user: ReturnType<typeof userEvent.setup>) {
    await user.click(await screen.findByRole('button', { name: /Add User/ }));
    await user.type(screen.getByLabelText('Username *'), 'draft.person');
    await user.type(screen.getByLabelText('Full Name *'), 'Draft Person');
    await user.type(screen.getByLabelText('Email *'), 'draft@example.invalid');
  }
  const expectClosedAndClean = async (user: ReturnType<typeof userEvent.setup>) => {
    expect(screen.queryByRole('heading', { name: 'Add New User' })).toBeNull();
    expect(createUser).not.toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: /Add User/ }));
    expect((screen.getByLabelText('Username *') as HTMLInputElement).value).toBe('');
    expect((screen.getByLabelText('Full Name *') as HTMLInputElement).value).toBe('');
    expect((screen.getByLabelText('Email *') as HTMLInputElement).value).toBe('');
  };

  it.each([['{Enter}'], [' ']])('HQ-FINAL-A11Y-01: the X closes a filled draft from the keyboard (%s)', async (key) => {
    currentRoles = ['ADMIN'];
    const user = userEvent.setup();
    render(<ToastProvider><UserManagementSection /></ToastProvider>);
    await openFilledDraft(user);
    const modal = screen.getByRole('heading', { name: 'Add New User' }).closest('div.bg-white') as HTMLElement;
    const close = within(modal).getByRole('button', { name: 'Close' });
    expect(close).toHaveAttribute('type', 'button');
    expect(close.querySelector('svg')).toHaveAttribute('aria-hidden', 'true');
    screen.getByLabelText('Username *').focus();
    await user.tab({ shift: true });
    expect(close).toHaveFocus();
    await user.keyboard(key);
    await expectClosedAndClean(user);
  });

  it('HQ-FINAL-A11Y-01: Cancel closes a filled draft from the keyboard, nothing created', async () => {
    currentRoles = ['ADMIN'];
    const user = userEvent.setup();
    render(<ToastProvider><UserManagementSection /></ToastProvider>);
    await openFilledDraft(user);
    const cancel = screen.getByRole('button', { name: 'Cancel' });
    cancel.focus();
    await user.keyboard('{Enter}');
    await expectClosedAndClean(user);
  });
});

describe('UXP-28 (residual p3f1): every Staff Onboarding field is named by its visible label', () => {
  it('login and statutory steps: Username, Temporary Password, Aadhaar, PAN, UAN, ESIC', async () => {
    currentRoles = ['SUPERADMIN'];
    render(<MemoryRouter><ToastProvider><SetupPage /></ToastProvider></MemoryRouter>);
    fireEvent.click(screen.getByRole('button', { name: /Onboard Employee/ }));
    const name = screen.getByLabelText('Full Name *');
    fireEvent.change(name, { target: { value: 'Priya Sharma' } });
    // The placeholder is gone once typed; the label still names the box.
    expect(screen.getByLabelText('Full Name *')).toBe(name);
    fireEvent.change(screen.getByLabelText('Mobile Number *'), { target: { value: '9876543210' } });
    fireEvent.change(screen.getByLabelText('Email *'), { target: { value: 'priya@example.com' } });
    const next = () => fireEvent.click(screen.getByRole('button', { name: /Continue/ }));
    next();
    await screen.findByText('What will they do?');
    fireEvent.click(screen.getByText(/^Accountant$/).closest('button')!);
    next(); next(); next(); // role -> store -> permissions -> login
    const user = await screen.findByLabelText('Username *');
    expect((user as HTMLInputElement).value).not.toBe('');
    expect(screen.getByLabelText('Temporary Password *')).toBeInTheDocument();
    next();
    for (const lab of ['Aadhaar No.', 'PAN No.', 'PF / UAN No.', 'ESIC No.']) {
      expect(await screen.findByLabelText(lab)).toBeInTheDocument();
    }
    const pan = screen.getByLabelText('PAN No.');
    fireEvent.change(pan, { target: { value: 'ABCDE1234F' } });
    expect(screen.getByLabelText('PAN No.')).toBe(pan);
  });
});
