// D160 (owner 2026-12-05): Area Manager never sets the till variance band.
// COMPONENT-LEVEL: these cases check that PolicySchemaForm honours the
// registry's write_roles (fed the REAL entry from policy_registry.py). Area
// Manager has NO Policy Matrix screen in the app (rail hides it, the direct
// URL goes to Unauthorized -- routes/__tests__/settingsPolicyMatrixAreaManager);
// it reads the band through the API (GET) only. The reachable read-only
// persona is ACCOUNTANT (in the section's roles, not a writer of the key).
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import fs from 'node:fs';
import path from 'node:path';

const auth = vi.hoisted(() => ({ roles: [] as string[] }));
vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({ user: { id: 'u1', roles: auth.roles } }),
}));
// One stable toast object, like the real provider: the form's load() depends on it.
const toast = vi.hoisted(() => ({ success: () => {}, error: () => {}, info: () => {}, warning: () => {} }));
vi.mock('../../../context/ToastContext', () => ({ useToast: () => toast }));

const KEY = 'till.variance_tolerance_paisa';
const registrySrc = fs.readFileSync(
  path.resolve(__dirname, '../../../../../backend/api/services/policy_registry.py'), 'utf8');
const block = registrySrc.slice(registrySrc.indexOf(`key="${KEY}"`));
const writeRoles = [...block.slice(block.indexOf('write_roles=('), block.indexOf(')', block.indexOf('write_roles=(')))
  .matchAll(/"([A-Z_]+)"/g)].map((m) => m[1]);

const spec = {
  key: KEY, type: 'money_paisa', default: 10000, scopes: ['global', 'entity', 'store'],
  write_roles: writeRoles, group: 'Cash Register', label: 'Till variance tolerance',
  help: null, secret: false, minimum: 0, maximum: null, enum: null,
};
vi.mock('../../../services/api', () => ({
  policiesApi: {
    getRegistry: vi.fn(async () => ({ policies: [spec], groups: { 'Cash Register': [spec] } })),
    getAll: vi.fn(async () => ({ policies: { [KEY]: { key: KEY, value: 10000, source: 'default' } } })),
    set: vi.fn(), clear: vi.fn(),
  },
}));

import { PolicySchemaForm } from '../PolicySchemaForm';
import { policiesApi } from '../../../services/api';

async function affordance(roles: string[], scope: 'global' | 'store') {
  auth.roles = roles;
  render(<PolicySchemaForm storeId="AUDTA" />);
  await screen.findByText('Till variance tolerance');
  if (scope === 'store') {
    fireEvent.change(screen.getByRole('combobox', { name: 'Policy scope' }), { target: { value: 'store' } });
    // The scope change reloads the matrix: wait for the store-scope read to land.
    await waitFor(() => expect(policiesApi.getAll).toHaveBeenCalledWith('store:AUDTA'));
    await screen.findByRole('button', { name: /Clear the store override/ });
  }
  const input = await screen.findByRole('spinbutton', { name: 'Till variance tolerance' });
  const save = screen.getByRole('button', { name: 'Save Till variance tolerance' });
  return { editable: !(input as HTMLInputElement).disabled, savable: !(save as HTMLButtonElement).disabled };
}

beforeEach(() => { auth.roles = []; });

describe('D160 till variance tolerance in the Settings policy form', () => {
  it('the registry does not list AREA_MANAGER as a writer', () => {
    expect(writeRoles).toEqual(expect.arrayContaining(['SUPERADMIN', 'ADMIN', 'STORE_MANAGER']));
    expect(writeRoles).not.toContain('AREA_MANAGER');
  });

  it.each(['global', 'store'] as const)('ACCOUNTANT (reachable read-only persona) at %s scope: read-only, no Save', async (scope) => {
    expect(await affordance(['ACCOUNTANT'], scope)).toEqual({ editable: false, savable: false });
  });

  it.each(['global', 'store'] as const)('component-level: the form gives AREA_MANAGER no edit at %s scope (no screen in the app)', async (scope) => {
    expect(await affordance(['AREA_MANAGER'], scope)).toEqual({ editable: false, savable: false });
  });

  it('STORE_MANAGER at its own store scope: editable (control)', async () => {
    expect(await affordance(['STORE_MANAGER'], 'store')).toEqual({ editable: true, savable: true });
  });

  it('ADMIN at global scope: editable (control)', async () => {
    expect(await affordance(['ADMIN'], 'global')).toEqual({ editable: true, savable: true });
  });
});
