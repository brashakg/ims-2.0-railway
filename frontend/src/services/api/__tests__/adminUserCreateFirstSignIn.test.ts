// UXP-14: what each door's first sign-in is decided by the REAL payload
// mapping in adminUserApi.createUser (the Settings > Users test mocks it).
// Add User sends the typed password and no flag -> must_change_password false
// (their own password); Staff Onboarding sends mustChangePassword: true; no
// password -> a temporary one that must be changed. The server stores the flag
// as sent (backend tests/test_user_role_guards.py
// test_create_must_change_password_honoured / _defaults_true); a reset stores
// true and signs out other logins (test_user_role_guards reset tests,
// test_session_credential_boundary test_admin_reset_signs_out_the_users_open_logins).
import { vi, beforeEach, describe, it, expect } from 'vitest';

vi.mock('../client', () => ({
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

import api from '../client';
import { adminUserApi } from '../stores';

const mockPost = api.post as unknown as ReturnType<typeof vi.fn>;
const sent = () => mockPost.mock.calls[0][1] as Record<string, unknown>;

beforeEach(() => {
  vi.clearAllMocks();
  mockPost.mockResolvedValue({ data: { user_id: 'u1' } });
});

describe('adminUserApi.createUser: the first sign-in each door sets', () => {
  it('Add User (8+ characters, no flag): their own password, not asked to change it', async () => {
    await adminUserApi.createUser({ name: 'Ravi Kumar', email: 'ravi@example.com', password: 'Own@Pass1', roles: ['SALES_STAFF'] });
    expect(mockPost).toHaveBeenCalledWith('/users', expect.anything());
    expect(sent()).toMatchObject({ password: 'Own@Pass1', must_change_password: false });
  });

  it('Staff Onboarding (mustChangePassword: true): a temporary password they must change', async () => {
    await adminUserApi.createUser({ name: 'Ravi Kumar', email: 'ravi@example.com', password: 'Temp@1234', mustChangePassword: true });
    expect(sent()).toMatchObject({ password: 'Temp@1234', must_change_password: true });
  });

  it('no usable password: the default temporary one, which must be changed', async () => {
    await adminUserApi.createUser({ name: 'Ravi Kumar', email: 'ravi@example.com', password: 'short' });
    expect(sent()).toMatchObject({ password: 'Welcome@123', must_change_password: true });
  });
});
