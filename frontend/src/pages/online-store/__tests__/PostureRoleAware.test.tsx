// ============================================================================
// HQ-UX-08 (Codex 2026-12-05): one role-aware posture explanation
// ============================================================================
// A Design Manager's push/status read is 403 (gate details are admin-only),
// but the module summary it CAN read reports the real switch. The banner said
// "posture not visible ... does not mean writes are off" right above
// "Shopify push: OFF" -- two contradicting stories. Now: the banner points at
// the module status, and the module status says "unknown" (never OFF) when the
// server could not read the gates. No switch is changed, no gate detail shown.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

const who = vi.hoisted(() => ({ roles: ['DESIGN_MANAGER'] as string[] }));
vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({ user: { roles: who.roles }, hasRole: (r: string | string[]) => [r].flat().some((x) => who.roles.includes(x)) }),
}));
const getSummary = vi.fn();
// What push/status answers: 403 for the Design Manager; the real gates for an Admin.
const getStatus = vi.hoisted(() => vi.fn());
vi.mock('../../../services/api/onlineStore', () => ({
  pushApi: { getStatus: () => getStatus() },
  onlineStoreApi: { getSummary: () => getSummary() },
}));

import OnlineStorePage from '../OnlineStorePage';

const summary = (over: Record<string, unknown>) => ({
  available: true,
  reason: null,
  status: 'cutover-ready',
  shopify_writes_enabled: false,
  db_connected: true,
  degraded: false,
  storefronts: [{ storefront_id: 'BV', name: 'Better Vision', is_live: false }],
  counts: {},
  ...over,
});

const renderPage = () =>
  render(
    <MemoryRouter>
      <OnlineStorePage />
    </MemoryRouter>,
  );

beforeEach(() => {
  who.roles = ['DESIGN_MANAGER'];
  getStatus.mockResolvedValue({ status_reason: 'forbidden' });
});

describe('Online Store posture for a role without push/status', () => {
  it('the banner never says "not necessarily off" while the summary reports an authoritative OFF', async () => {
    getSummary.mockResolvedValue(summary({ push_known: true }));
    renderPage();
    expect(await screen.findByText('Shopify push: OFF')).toBeInTheDocument();
    expect(screen.getByText('Better Vision: DARK')).toBeInTheDocument();
    expect(screen.getByText('Push gate details are admin-only')).toBeInTheDocument();
    expect(screen.getByText(/shown in the module status on the Online\s+Store home/)).toBeInTheDocument();
    expect(screen.queryByText(/not visible to your role/)).toBeNull();
    expect(screen.queryByText(/mean\s*writes are off/)).toBeNull();
  });

  it('a summary that could not read the gates says unknown, never OFF/DARK', async () => {
    getSummary.mockResolvedValue(summary({ push_known: false }));
    renderPage();
    expect(await screen.findByText('Shopify push: unknown')).toBeInTheDocument();
    expect(screen.queryByText('Shopify push: OFF')).toBeNull();
    expect(screen.queryByText('Better Vision: DARK')).toBeNull();
  });
});

// Control: an authorised role (push/status readable, push_known true) keeps the
// real LIVE/OFF and the storefront chips, and never sees the admin-only banner.
describe('Online Store posture for ADMIN (control)', () => {
  beforeEach(() => {
    who.roles = ['ADMIN'];
    getStatus.mockResolvedValue({
      mode: { mode: 'LIVE', is_live: true, writes_enabled: true, dispatch_mode: 'live', creds_present: true },
      db_connected: true, counts: {}, status_reason: null,
    });
  });

  it.each([
    [true, 'Shopify push: LIVE', 'Better Vision: LIVE'],
    [false, 'Shopify push: OFF', 'Better Vision: DARK'],
  ])('writes_enabled=%s shows %s and the storefront chip', async (on, push, chip) => {
    getSummary.mockResolvedValue(summary({
      push_known: true, shopify_writes_enabled: on,
      storefronts: [{ storefront_id: 'BV', name: 'Better Vision', is_live: on }],
    }));
    renderPage();
    expect(await screen.findByText(push)).toBeInTheDocument();
    expect(screen.getByText(chip)).toBeInTheDocument();
    expect(screen.queryByText('Shopify push: unknown')).toBeNull();
    expect(screen.queryByText('Push gate details are admin-only')).toBeNull();
  });
});
