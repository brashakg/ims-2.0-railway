// HQ-UX-02 (UXP-15) - the empty Brand Master hint tells a Catalogue Manager to
// "ask your Admin to add this brand, then reopen Add product". The Brand Name
// list comes from the category registry, which used to be fetched once and kept
// for the whole page session, so reopening Add product in the same tab showed
// the same empty list and the same hint until a full page reload. Add product
// now refetches the registry every time it opens.

import { cleanup, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { MemoryRouter } from 'react-router-dom';

vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({
    user: { id: 'USR-CM', name: 'Catalogue Manager', roles: ['CATALOG_MANAGER'], activeStoreId: 'S1' },
    hasRole: (want: string | string[]) => (Array.isArray(want) ? want : [want]).includes('CATALOG_MANAGER'),
  }),
}));
vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() }),
}));

const registry = (brands: string[]) => ({
  categories: [
    {
      code: 'FRAME',
      sku_prefix: 'FR',
      name: 'Frame',
      required_fields: ['brand_name', 'model_no', 'colour_code'],
      optional_fields: [],
      // The server sends brand_name options even when Brand Master is empty.
      fields: [{ name: 'brand_name', label: 'Brand Name', required: true, options: brands }],
      forced_discount_category: null,
    },
  ],
});
const getCategoryRegistry = vi.hoisted(() => vi.fn());
vi.mock('../../../services/api/products', () => ({
  DuplicateProductError: class DuplicateProductError extends Error {},
  productApi: {
    getCategoryRegistry: () => getCategoryRegistry(),
    getBrandOptions: vi.fn(async () => ({ brands: [] })),
    previewSku: vi.fn(async () => ({ category: 'FRAME', sku: '' })),
    getWebsiteVerdict: vi.fn(async (brand: string) => ({ brand, online: true, reason: null })),
  },
}));
vi.mock('../../../services/api/inventory', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../../services/api/inventory')>()),
  reorderApi: { setShopLevel: vi.fn(async () => ({})) },
}));
vi.mock('../../../services/api/catalog', () => ({
  CatalogRequestError: class CatalogRequestError extends Error { status = 0; },
  catalogProductsApi: { get: vi.fn(), list: vi.fn(async () => ({ products: [] })), promoteDryRun: vi.fn() },
}));
vi.mock('../SimilarProductsHint', () => ({ SimilarProductsHint: () => null }));
vi.mock('../useSimilarProducts', () => ({ useSimilarProducts: vi.fn() }));
vi.mock('../../../constants/gstRuntime', () => ({
  hsnOptions: () => [{ value: '900311', label: '900311 - Frames (5%)', gstRate: 5 }],
  resolveHsn: () => '900311',
  resolveGstRate: () => 5,
}));

import { QuickAddPage } from '../QuickAddPage';

async function openAddProductAndPickFrame() {
  render(
    <MemoryRouter initialEntries={['/catalog/add']}>
      <QuickAddPage />
    </MemoryRouter>,
  );
  await userEvent.setup().click(await screen.findByText('Frame'));
}

beforeEach(() => {
  Element.prototype.scrollIntoView = vi.fn() as unknown as typeof Element.prototype.scrollIntoView;
  window.scrollTo = vi.fn() as unknown as typeof window.scrollTo;
});

describe('HQ-UX-02 - reopening Add product shows a brand the Admin just added', () => {
  it('same page session: empty Brand Master hint, Admin adds the brand, reopen -> brand offered, hint gone', async () => {
    // 1) Brand Master has no frame brand: the Catalogue Manager sees the hint.
    getCategoryRegistry.mockResolvedValue(registry([]));
    await openAddProductAndPickFrame();
    expect(await screen.findByTestId('qa-no-brands-ask-admin')).toHaveTextContent(/then reopen Add product/);

    // 2) The Admin adds the brand (server now returns it); the Catalogue Manager
    //    leaves Add product and reopens it - same module state, no page reload.
    cleanup();
    getCategoryRegistry.mockResolvedValue(registry(['Acme Frames']));
    await openAddProductAndPickFrame();

    const brand = await screen.findByLabelText(/^Brand Name/);
    await waitFor(() => expect(within(brand).getByRole('option', { name: 'Acme Frames' })).toBeInTheDocument());
    expect(screen.queryByTestId('qa-no-brands-ask-admin')).not.toBeInTheDocument();
    expect(getCategoryRegistry).toHaveBeenCalledTimes(2);
  });

  it('a failed refetch keeps the last good brand list (no fall back to an empty or hardcoded list)', async () => {
    cleanup();
    getCategoryRegistry.mockRejectedValue(new Error('network'));
    await openAddProductAndPickFrame();
    const brand = await screen.findByLabelText(/^Brand Name/);
    expect(within(brand).getByRole('option', { name: 'Acme Frames' })).toBeInTheDocument();
  });
});
