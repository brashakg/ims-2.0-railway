// Clip-on sets (D156): the form shows the HSN/rate the server will force.
// A frame with its clip(s) in the box (or a Clip-On accessory) reads 900410 /
// 18%; switching it off puts the category's own pair back; the import review
// editor applies no local overwrite (the server re-derives on save). The
// pricing panel's ex-GST margin reads this rate, so a broken effect would show
// staff 5% and the wrong margin while the server stores 18%.

import { act, renderHook, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { MemoryRouter } from 'react-router-dom';
import type { ReactNode } from 'react';

vi.mock('../../../../context/AuthContext', () => ({
  useAuth: () => ({
    user: { id: 'USR-1', name: 'Cat', roles: ['ADMIN'], activeStoreId: 'BV-DHN-02', storeIds: ['BV-DHN-02'] },
    hasRole: () => true,
  }),
}));
vi.mock('../../../../context/ToastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() }),
}));
vi.mock('../../../../services/api/products', () => ({
  DuplicateProductError: class DuplicateProductError extends Error {},
  productApi: new Proxy({}, {
    get: (_t, key: string) =>
      key === 'getCategoryRegistry'
        ? async () => { throw new Error('offline'); }
        : key === 'getBrandOptions'
          ? async () => ({ brands: [] })
          : key === 'getSimilarProducts' ? async () => null : async () => ({}),
  }),
}));
vi.mock('../../../../services/api/catalog', () => ({
  CatalogRequestError: class CatalogRequestError extends Error { status = 0; },
  catalogProductsApi: {
    get: vi.fn(async (id: string) => ({
      id, sku: 'BVI-1', category: 'FRAME', needs_review: true,
      hsn_code: '900311', gst_rate: 5,
      attributes: { brand_name: 'Vogue', model_no: 'VO5286', colour_code: 'W44' },
    })),
    list: vi.fn(async () => ({ products: [], total: 0 })),
    promoteDryRun: vi.fn(async () => ({ ok: true, gaps: [], duplicate_warnings: [] })),
  },
}));
// The server's HSN/rate tables (GET /products/gst-rates), as served.
vi.mock('../../../../constants/gstRuntime', () => ({
  hsnOptions: () => [],
  resolveHsn: (c?: string | null) => ({ FR: '900311', FRAME: '900311', ACC: '9004' } as Record<string, string>)[c ?? ''] ?? '',
  resolveGstRate: (_c?: string | null, h?: string | null) => (h === '900410' ? 18 : h === '900311' ? 5 : 18),
}));

import { useQuickAddForm } from '../useQuickAddForm';

const IN_BOX = 'Clip(s) in box';
const at = (url: string) => ({ children }: { children: ReactNode }) =>
  <MemoryRouter initialEntries={[url]}>{children}</MemoryRouter>;

beforeEach(() => {
  window.sessionStorage.clear();
  window.scrollTo = vi.fn() as unknown as typeof window.scrollTo;
});

describe('the form HSN/rate follows the clip-on set', () => {
  it('a frame with its clip in the box reads 900410 / 18; clearing it restores 900311 / 5', async () => {
    const { result } = renderHook(() => useQuickAddForm(), { wrapper: at('/catalog/add') });
    act(() => result.current.setSelectedCategory('FR'));
    await waitFor(() => expect(result.current.hsnCode).toBe('900311'));
    expect(result.current.gstRate).toBe('5');

    act(() => result.current.setAttr('clip_on', IN_BOX));
    await waitFor(() => expect(result.current.hsnCode).toBe('900410'));
    expect(result.current.gstRate).toBe('18');

    act(() => result.current.setAttr('clip_on', ''));
    await waitFor(() => expect(result.current.hsnCode).toBe('900311'));
    expect(result.current.gstRate).toBe('5');
  });

  it('a Clip-On accessory reads 900410 / 18', async () => {
    const { result } = renderHook(() => useQuickAddForm(), { wrapper: at('/catalog/add') });
    act(() => result.current.setSelectedCategory('ACC'));
    act(() => result.current.setAttr('accessory_type', 'Clip-On'));
    await waitFor(() => expect(result.current.hsnCode).toBe('900410'));
    expect(result.current.gstRate).toBe('18');
  });

  it('the import review editor applies no local overwrite', async () => {
    const { result } = renderHook(() => useQuickAddForm(), { wrapper: at('/catalog/add?review=CAT-1') });
    await waitFor(() => expect(result.current.selectedCategory).toBe('FR'));
    await waitFor(() => expect(result.current.hsnCode).toBe('900311'));
    act(() => result.current.setAttr('clip_on', IN_BOX));
    await new Promise((r) => setTimeout(r, 50));
    expect(result.current.hsnCode).toBe('900311');
    expect(result.current.gstRate).toBe('5');
  });
});
