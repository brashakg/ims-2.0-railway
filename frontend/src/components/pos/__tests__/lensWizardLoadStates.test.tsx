// DEC05-SALES-01: the Billing +Lens window must tell a refused read, an
// unreachable server and a genuinely empty Lens Master apart. It used to turn
// every failed read into an empty list and say "No lens configuration found
// ... Settings", which sent Sales staff (403 on the Admin-only reads) to a
// screen they cannot open while the masters were in fact configured.
//
// Real path: the real adminLensApi adapter over a mocked axios client, so the
// test also pins the read routes the wizard calls.
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen } from '@testing-library/react';

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock('../../../services/api/client', async (original) => ({
  ...(await original<object>()),
  default: { get },
}));

import { LensDetailsModal, LENS_LOAD_MESSAGES } from '../LensDetailsModal';

const ok = {
  '/lens-masters/brands': { brands: [{ brand_id: 'LB-1', name: 'Synth Lens', code: 'SYN' }] },
  '/lens-masters/indices': { indices: [{ index_id: 'LI-1', value: '1.60', multiplier: 1 }] },
  '/lens-masters/coatings': { coatings: [] },
  '/lens-masters/addons': { addons: [] },
} as Record<string, unknown>;
const httpError = (status: number) => Object.assign(new Error(`HTTP ${status}`), { response: { status } });

const open = () => render(<LensDetailsModal onClose={() => undefined} onSave={() => undefined} />);

describe('+Lens window load states', () => {
  beforeEach(() => get.mockReset());

  it('reads the sale-role lens-master routes and offers the configured brands', async () => {
    get.mockImplementation(async (url: string) => ({ data: ok[url] }));
    open();
    expect(await screen.findByText('Synth Lens')).toBeInTheDocument();
    expect(get.mock.calls.map((c) => c[0]).sort()).toEqual(Object.keys(ok).sort());
  });

  it('a refused read (403) says so, not "no configuration"', async () => {
    get.mockImplementation(async (url: string) => {
      if (url === '/lens-masters/brands') throw httpError(403);
      return { data: ok[url] };
    });
    open();
    expect(await screen.findByText(LENS_LOAD_MESSAGES.denied)).toBeInTheDocument();
    expect(screen.queryByText(LENS_LOAD_MESSAGES.empty)).not.toBeInTheDocument();
  });

  it('an unreachable server says retry, not "no configuration"', async () => {
    get.mockImplementation(async (url: string) => {
      if (url === '/lens-masters/indices') throw new Error('Network Error');
      return { data: ok[url] };
    });
    open();
    expect(await screen.findByText(LENS_LOAD_MESSAGES.unavailable)).toBeInTheDocument();
  });

  it('a readable but empty Lens Master names the Admin who sets it up', async () => {
    get.mockImplementation(async () => ({ data: {} }));
    open();
    expect(await screen.findByText(LENS_LOAD_MESSAGES.empty)).toBeInTheDocument();
    expect(LENS_LOAD_MESSAGES.empty).toMatch(/Admin/);
  });
});
