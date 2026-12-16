// HQ-UX-02 (UXP-15), second door - the imported-product editor (Needs-review
// drawer) draws its Brand Name list from the same category registry as Add
// product. That registry used to be fetched once per page session, so a brand
// an Admin had just added to Brand Master stayed missing from the drawer until
// a full page reload. The drawer now refetches the registry every time it opens.
// The REAL registry module runs here; only the HTTP-facing productApi is faked.

import { cleanup, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it, vi } from 'vitest';

vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({
    user: { id: 'USR-CM', roles: ['CATALOG_MANAGER'] },
    hasRole: (r: string | string[]) => (Array.isArray(r) ? r : [r]).includes('CATALOG_MANAGER'),
  }),
}));
vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() }),
}));
vi.mock('../../../services/api/onlineStore', () => ({ pushApi: { pushProduct: vi.fn() } }));
vi.mock('../../../services/api/catalog', () => ({
  catalogProductsApi: {
    get: vi.fn(async () => ({})),
    update: vi.fn(async () => ({})),
    promote: vi.fn(),
    promoteDryRun: vi.fn(async () => ({ ok: false, gaps: [], duplicate_warnings: [] })),
  },
  catalogBulkApi: { restore: vi.fn() },
}));

const getCategoryRegistry = vi.hoisted(() => vi.fn());
vi.mock('../../../services/api/products', () => ({
  DuplicateProductError: class DuplicateProductError extends Error {},
  productApi: { getCategoryRegistry: () => getCategoryRegistry() },
}));

import { CatalogProductDrawer } from '../CatalogProductDrawer';

const registry = (brands: string[]) => ({
  categories: [
    {
      code: 'FRAME',
      sku_prefix: 'FR',
      name: 'Frame',
      required_fields: ['brand_name', 'model_no', 'colour_code'],
      optional_fields: [],
      fields: [{ name: 'brand_name', label: 'Brand Name', required: true, options: brands }],
      forced_discount_category: null,
    },
  ],
});
const IMPORT = { id: 'T-IMP', sku: 'IMP-1', title: 'Imported frame', category: 'FRAME', needs_review: true };

function openDrawer() {
  render(
    <MemoryRouter>
      <CatalogProductDrawer item={{ kind: 'imported', doc: IMPORT }} onClose={() => {}} onUpdated={vi.fn()} />
    </MemoryRouter>
  );
}

describe('HQ-UX-02 - reopening the imported-product editor shows a brand the Admin just added', () => {
  it('same page session: brand missing, Admin adds it, close and reopen the drawer -> brand offered', async () => {
    getCategoryRegistry.mockResolvedValue(registry(['Old Brand']));
    openDrawer();
    const first = await screen.findByTitle('Brand Name');
    await waitFor(() => expect(within(first).getByRole('option', { name: 'Old Brand' })).toBeInTheDocument());
    expect(within(first).queryByRole('option', { name: 'Acme Frames' })).not.toBeInTheDocument();

    // The Admin adds the brand; the cataloguer closes the drawer and opens it
    // again - same module state, no page reload.
    cleanup();
    getCategoryRegistry.mockResolvedValue(registry(['Old Brand', 'Acme Frames']));
    openDrawer();
    const again = await screen.findByTitle('Brand Name');
    await waitFor(() => expect(within(again).getByRole('option', { name: 'Acme Frames' })).toBeInTheDocument());
    expect(getCategoryRegistry).toHaveBeenCalledTimes(2);
  });
});
