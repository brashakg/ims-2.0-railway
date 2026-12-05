// DEC05-SALES-01: the Billing +Lens window must tell a refused read, an
// unreachable server and a genuinely empty Lens Master apart. It used to turn
// every failed read into an empty list and say "No lens configuration found
// ... Settings", which sent Sales staff (403 on the Admin-only reads) to a
// screen they cannot open while the masters were in fact configured.
//
// Real path: the real adminLensApi adapter over a mocked axios client, so the
// test also pins the read routes the wizard calls. A failed read rejects the
// way the real client's response interceptor does: with buildApiError's
// ApiError (.status, no .response) - never a hand-built axios shape, which a
// `.response.status` reader would pass while the real 403 shows "unavailable".
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import type { AxiosError } from 'axios';
import { buildApiError } from '../../../services/api/client';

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
const httpError = (status: number) =>
  buildApiError({ isAxiosError: true, message: `HTTP ${status}`, config: { method: 'get' },
                  response: { status, data: {} } } as unknown as AxiosError);
const networkError = () =>
  buildApiError({ isAxiosError: true, message: 'Network Error', config: { method: 'get' } } as unknown as AxiosError);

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

  it('the rejection is the real client ApiError (status on .status, no .response)', () => {
    const e = httpError(403) as unknown as Record<string, unknown>;
    expect(e.status).toBe(403);
    expect(e.response).toBeUndefined();
  });

  it('an unreachable server says retry, not "no configuration"', async () => {
    get.mockImplementation(async (url: string) => {
      if (url === '/lens-masters/indices') throw networkError();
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

  it.each([500, 503])('a server error (%i) says unavailable, not "no configuration"', async (status) => {
    get.mockImplementation(async (url: string) => {
      if (url === '/lens-masters/brands') throw httpError(status);
      return { data: ok[url] };
    });
    open();
    expect(await screen.findByText(LENS_LOAD_MESSAGES.unavailable)).toBeInTheDocument();
    expect(screen.queryByText(LENS_LOAD_MESSAGES.empty)).not.toBeInTheDocument();
  });

  it.each([403, 503])('after a %i, Retry on a healthy server shows the brands and clears the error', async (status) => {
    let healthy = false;
    get.mockImplementation(async (url: string) => {
      if (!healthy && url === '/lens-masters/brands') throw httpError(status);
      return { data: ok[url] };
    });
    open();
    const msg = status === 403 ? LENS_LOAD_MESSAGES.denied : LENS_LOAD_MESSAGES.unavailable;
    expect(await screen.findByText(msg)).toBeInTheDocument();
    healthy = true;
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByText('Synth Lens')).toBeInTheDocument();
    expect(screen.queryByText(msg)).not.toBeInTheDocument();
  });

  it('empty, then an Admin configures, then Retry shows the brands', async () => {
    let configured = false;
    get.mockImplementation(async (url: string) => ({ data: configured ? ok[url] : {} }));
    open();
    expect(await screen.findByText(LENS_LOAD_MESSAGES.empty)).toBeInTheDocument();
    configured = true;
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByText('Synth Lens')).toBeInTheDocument();
    expect(screen.queryByText(LENS_LOAD_MESSAGES.empty)).not.toBeInTheDocument();
  });
});
