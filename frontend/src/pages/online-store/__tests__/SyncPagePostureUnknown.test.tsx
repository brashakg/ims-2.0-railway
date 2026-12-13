// ============================================================================
// HQ-UX-08 (residual p3f1): the Shopify sync page must not print gate values
// taken from a REFUSED push/status read. A Design Manager's read is 403; the
// page fell back to a placeholder (SIMULATED, no creds) and showed "DRY-RUN",
// "writes off", "not configured" -- an unknown shown as an authoritative OFF.
// ============================================================================
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';

const who = vi.hoisted(() => ({ roles: ['DESIGN_MANAGER'] as string[] }));

vi.mock('../../../services/api/onlineStore', () => ({
  pushApi: {
    getStatus: vi.fn(),
    getLocations: vi.fn().mockResolvedValue({ mode: 'SIMULATED', reason: null, locations: [] }),
    pushAllPending: vi.fn(),
    getHistory: vi.fn().mockResolvedValue({ entries: [], count: 0, available: true }),
    syncLiveNow: vi.fn(),
  },
  syncHealthApi: {
    getSyncHealth: vi.fn().mockResolvedValue({ unavailable: true }),
    getParity: vi.fn().mockResolvedValue({ unavailable: true }),
    getDrift: vi.fn().mockResolvedValue({ unavailable: true }),
  },
}));
vi.mock('../../../components/online-store/OnlineStoreSyncBanner', () => ({
  __esModule: true,
  default: () => <div>Push gate details are admin-only</div>,
  formatPushResult: (label: string) => label,
}));
vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({
    user: { user_id: 'u1', roles: who.roles, activeStoreId: 'ZZ-SOLO' },
    hasRole: (r: string | string[]) => [r].flat().some((x) => who.roles.includes(x)),
  }),
}));
vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() }),
}));
vi.mock('react-router-dom', () => ({
  Link: ({ children }: { children: React.ReactNode }) => <span>{children}</span>,
}));

import OnlineShopifySyncPage from '../OnlineShopifySyncPage';
import { pushApi } from '../../../services/api/onlineStore';

const FORBIDDEN = { mode: { mode: 'SIMULATED', is_live: false }, db_connected: false, counts: {}, status_reason: 'forbidden' };
const ADMIN_DARK = {
  mode: { mode: 'SIMULATED', is_live: false, writes_enabled: false, dispatch_mode: 'off', creds_present: true },
  db_connected: true, counts: {}, status_reason: null, live_sync: null,
};

beforeEach(() => { vi.mocked(pushApi.getStatus).mockReset(); });

describe('Shopify sync page posture', () => {
  it('DESIGN_MANAGER (status 403): no gate values, only the admin-only banner', async () => {
    who.roles = ['DESIGN_MANAGER'];
    vi.mocked(pushApi.getStatus).mockResolvedValue(FORBIDDEN as never);
    render(<OnlineShopifySyncPage />);
    await waitFor(() => expect(pushApi.getStatus).toHaveBeenCalled());
    expect(await screen.findByText('Push gate details are admin-only')).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText('Push gates')).toBeNull());
    const text = document.body.textContent || '';
    for (const s of ['DRY-RUN', 'writes off', 'not configured', 'NOT resolved', 'no DB', 'website writes are off']) {
      expect(text).not.toContain(s);
    }
    expect(screen.getByRole('button', { name: 'Push all pending' })).toBeDisabled();
  });

  it('ADMIN control: a readable status still shows the gates panel and DRY-RUN', async () => {
    who.roles = ['ADMIN'];
    vi.mocked(pushApi.getStatus).mockResolvedValue(ADMIN_DARK as never);
    render(<OnlineShopifySyncPage />);
    expect(await screen.findByText('Push gates')).toBeInTheDocument();
    expect(await screen.findByText(/DRY-RUN — preview only/)).toBeInTheDocument();
    expect(screen.getByText(/Push all pending \(website writes are off\)/)).toBeInTheDocument();
  });
});
