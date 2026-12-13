// UXP-27: a Find-a-setting hit says who it is open to, from the same role array
// the rail and the route gate use; a role that cannot open a section still
// never sees it in the results.
import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

const auth = vi.hoisted(() => ({ roles: ['SUPERADMIN'] as string[] }));
vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({ user: { id: 'u', roles: auth.roles, activeRole: auth.roles[0] } }),
}));

import { SettingsLayout } from '../SettingsLayout';

const find = (q: string) => {
  render(<MemoryRouter initialEntries={['/settings/profile']}><SettingsLayout /></MemoryRouter>);
  fireEvent.change(screen.getByLabelText('Find a setting'), { target: { value: q } });
};
const hit = (label: string) => screen.getByRole('link', { name: new RegExp(`^${label}`) });

describe('Find a setting: who each hit is open to', () => {
  it('a Superadmin-only section', () => {
    auth.roles = ['SUPERADMIN'];
    find('shopify live');
    expect(hit('Shopify live sync')).toHaveTextContent('Open to: Superadmin only');
  });

  it('an Admin + Superadmin section', () => {
    auth.roles = ['ADMIN'];
    find('company info');
    expect(hit('Business Profile')).toHaveTextContent('Open to: Superadmin (CEO), Admin (Director)');
  });

  it('a mixed-role section', () => {
    auth.roles = ['ADMIN'];
    find('policy matrix');
    expect(hit('Policy Matrix')).toHaveTextContent(
      'Open to: Superadmin (CEO), Admin (Director), Accountant, Store Manager');
  });

  it('a role that cannot open a section does not see it in the results', () => {
    auth.roles = ['STORE_MANAGER'];
    find('shopify');
    expect(screen.queryByRole('link', { name: /Shopify live sync/ })).toBeNull();
    expect(screen.queryByRole('link', { name: /Integrations/ })).toBeNull();
  });

  it('without a search the rail shows no extra line', () => {
    auth.roles = ['ADMIN'];
    render(<MemoryRouter initialEntries={['/settings/business']}><SettingsLayout /></MemoryRouter>);
    expect(screen.queryByText(/^Open to:/)).toBeNull();
  });
});
