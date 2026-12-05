// HQ-UX-02: with an empty Brand Master, Add product told a Catalogue Manager to
// "add them in Settings -> Brand Master", a screen only SUPERADMIN/ADMIN can
// open (Unauthorized; POST /admin/brands 403). Non-admins are now told who adds
// brands; an Admin still gets the direct link.
import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it, vi } from 'vitest';
import type { QuickAddForm } from '../useQuickAddForm';

vi.mock('../../../../services/api/products', () => ({
  productApi: { suggestColourName: vi.fn(), generateDescription: vi.fn() },
}));
vi.mock('../../../../context/ToastContext', () => ({
  useToast: () => ({ error: vi.fn(), success: vi.fn(), warning: vi.fn(), info: vi.fn() }),
}));
vi.mock('../../SimilarProductsHint', () => ({ SimilarProductsHint: () => null }));
vi.mock('../../productAddShared', async (original) => {
  const mod = await original<Record<string, unknown>>();
  const real = mod.getCategoryFields as (c: string) => Array<{ name: string }>;
  return {
    ...mod,
    getCategoryFields: (c: string) =>
      real(c).map((f) => (f.name === 'brand_name' ? { ...f, type: 'select', options: [] } : f)),
  };
});

import AuthContext from '../../../../context/AuthContext';
import { IdentitySection } from '../IdentitySection';

const form = {
  registryReady: true, selectedCategory: 'FR', setSelectedCategory: vi.fn(),
  attributes: {}, setAttr: vi.fn(), description: '', setDescription: vi.fn(),
  hsnCode: '', setHsnCode: vi.fn(), gstRate: '', setGstRate: vi.fn(), hsnMatchesCategory: true,
  weight: '', setWeight: vi.fn(), storedAttributes: {}, displayName: '', setDisplayName: vi.fn(),
  reviewTags: [], setReviewTags: vi.fn(), subbrandsByBrand: {}, errors: {}, showAdvanced: false,
  setShowAdvanced: vi.fn(), openSections: { identity: true }, toggleSection: vi.fn(), liveErrors: {},
  sectionIssues: { identity: 0 }, firstFieldRef: { current: null }, editMode: null, isReviewMode: false,
  variantCtx: null, flaggedFields: new Set<string>(), clearFlag: vi.fn(), reviewSnapshot: null,
  handleSimilarPick: vi.fn(), handleSimilarOpen: vi.fn(), handleFamilyFound: vi.fn(),
  setHintBrandInModel: vi.fn(), copyFromLastFields: {}, copyFromLast: vi.fn(), lastSaved: null, images: [],
} as unknown as QuickAddForm;

const renderAs = (roles: string[] | null) => {
  const hasRole = (want: string | string[]) =>
    roles !== null && (roles.includes('SUPERADMIN') || roles.includes('ADMIN') ||
      (Array.isArray(want) ? want : [want]).some((r) => roles.includes(r)));
  const ui = <MemoryRouter><IdentitySection form={form} /></MemoryRouter>;
  return render(
    roles === null ? ui : (
      <AuthContext.Provider value={{ hasRole } as never}>{ui}</AuthContext.Provider>
    ),
  );
};

describe('empty Brand Master prerequisite (HQ-UX-02)', () => {
  it('Catalogue Manager is told an Admin adds brands, with no link to the Admin-only screen', () => {
    renderAs(['CATALOG_MANAGER']);
    expect(screen.getByTestId('qa-no-brands-ask-admin').textContent).toMatch(/added by an Admin/);
    expect(screen.queryByRole('link', { name: /Brand Master/ })).not.toBeInTheDocument();
  });

  it('Admin keeps the direct link to Settings -> Brand Master', () => {
    renderAs(['ADMIN']);
    expect(screen.getByRole('link', { name: /Brand Master/ }).getAttribute('href')).toBe('/settings/brands');
    expect(screen.queryByTestId('qa-no-brands-ask-admin')).not.toBeInTheDocument();
  });
});
