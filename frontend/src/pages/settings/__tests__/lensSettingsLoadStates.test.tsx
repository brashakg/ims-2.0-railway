// DEC05-SALES-01 / HQ-UX-02, Settings side. Settings > Lens Master and
// Settings > Lens Pricing turned every failed read into an empty list: a
// refused read or an outage showed "No lens brands configured" / "No active
// ranges yet" over masters an Admin had saved, with Add buttons on top. And
// both tabs were offered to CATALOG_MANAGER, whom the server refuses.
// The real adminLensApi runs; only the HTTP client's get is faked, and a
// failure rejects as the real interceptor does (buildApiError -> ApiError).
import { fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { AxiosError } from 'axios';

vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn() }),
}));
vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({ hasRole: () => true }),
}));
vi.mock('../../../services/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../../services/api/client')>()),
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

import api, { buildApiError } from '../../../services/api/client';
import { LensMasterSection, LENS_SETTINGS_LOAD_MESSAGES } from '../SettingsLens';
import { LensRangePricingSection } from '../../../components/settings/LensRangePricing';
import { SETTINGS_SECTIONS } from '../settingsSections';

const get = api.get as unknown as ReturnType<typeof vi.fn>;
const httpError = (status: number) =>
  buildApiError({ isAxiosError: true, message: `HTTP ${status}`, config: { method: 'get' },
                  response: { status, data: {} } } as unknown as AxiosError);
const networkError = () =>
  buildApiError({ isAxiosError: true, message: 'Network Error', config: { method: 'get' } } as unknown as AxiosError);

const OK: Record<string, unknown> = {
  '/lens-masters/brands': { brands: [{ brand_id: 'LB-1', name: 'Zeiss', code: 'ZEISS' }] },
  '/lens-masters/indices': { indices: [{ index_id: 'LI-1', value: '1.60', description: 'Thin' }] },
  '/lens-masters/coatings': { coatings: [] },
  '/lens-masters/addons': { addons: [] },
  '/admin/lens/pricing-ranges': { ranges: [], total: 0 },
};
const failOn = (bad: string, err: () => unknown) =>
  get.mockImplementation(async (url: string) => {
    if (url === bad) throw err();
    return { data: OK[url] };
  });

beforeEach(() => get.mockReset());

describe('Settings > Lens Master load states', () => {
  it.each([
    [403, LENS_SETTINGS_LOAD_MESSAGES.denied],
    [503, LENS_SETTINGS_LOAD_MESSAGES.unavailable],
    [0, LENS_SETTINGS_LOAD_MESSAGES.unavailable],
  ])('a failed read (%i) is reported, never shown as an empty master', async (status, msg) => {
    failOn('/lens-masters/brands', () => (status ? httpError(status) : networkError()));
    render(<LensMasterSection />);
    expect(await screen.findByText(msg)).toBeInTheDocument();
    expect(screen.queryByText(/No lens brands configured/)).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Add Brand/ })).not.toBeInTheDocument();
  });

  it('Retry on a healthy server shows the saved masters', async () => {
    failOn('/lens-masters/brands', () => httpError(503));
    render(<LensMasterSection />);
    await screen.findByText(LENS_SETTINGS_LOAD_MESSAGES.unavailable);
    get.mockImplementation(async (url: string) => ({ data: OK[url] }));
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByText('Zeiss')).toBeInTheDocument();
    expect(screen.queryByText(LENS_SETTINGS_LOAD_MESSAGES.unavailable)).not.toBeInTheDocument();
  });

  it('a save that is stored but whose re-read fails is never reported as "nothing changed"', async () => {
    get.mockImplementation(async (url: string) => ({ data: OK[url] }));
    (api.post as unknown as ReturnType<typeof vi.fn>).mockResolvedValue({ data: { brand_id: 'LB-2' } });
    vi.spyOn(window, 'prompt').mockReturnValue('Hoya');
    render(<LensMasterSection />);
    await screen.findByText('Zeiss');
    failOn('/lens-masters/brands', () => httpError(503)); // the refresh after the save fails
    fireEvent.click(screen.getByRole('button', { name: /Add Brand/ }));
    const banner = await screen.findByRole('alert');
    expect(api.post).toHaveBeenCalledWith('/admin/lens/brands', expect.objectContaining({ name: 'Hoya' }));
    expect(banner).toHaveTextContent(/Could not load the lens masters/);
    expect(banner).not.toHaveTextContent(/nothing (has been|was) changed|not (been )?saved/i);
  });

  it('a readable empty master still says none configured', async () => {
    get.mockImplementation(async () => ({ data: {} }));
    render(<LensMasterSection />);
    expect(await screen.findByText(/No lens brands configured/)).toBeInTheDocument();
  });
});

describe('Settings > Lens Pricing load states', () => {
  it.each([
    ['/admin/lens/pricing-ranges', 403, LENS_SETTINGS_LOAD_MESSAGES.denied],
    ['/lens-masters/indices', 503, LENS_SETTINGS_LOAD_MESSAGES.unavailable],
  ])('a failed read of %s (%i) is reported, not "No active ranges yet"', async (url, status, msg) => {
    failOn(url, () => httpError(status));
    render(<LensRangePricingSection />);
    expect(await screen.findByText(msg)).toBeInTheDocument();
    expect(screen.queryByText(/No active ranges yet/)).not.toBeInTheDocument();
  });

  it('a readable empty list still says no ranges yet', async () => {
    get.mockImplementation(async (url: string) => ({ data: OK[url] }));
    render(<LensRangePricingSection />);
    expect(await screen.findByText(/No active ranges yet/)).toBeInTheDocument();
  });
});

describe('Lens settings tabs match the server gate (HQ-UX-02)', () => {
  it.each(['lens-master', 'lens-pricing'])('%s is offered to SUPERADMIN/ADMIN only (not CATALOG_MANAGER)', (id) => {
    expect(SETTINGS_SECTIONS.find((s) => s.id === id)?.role).toEqual(['SUPERADMIN', 'ADMIN']);
  });
});
