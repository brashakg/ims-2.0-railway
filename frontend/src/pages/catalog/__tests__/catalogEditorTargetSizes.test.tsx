// ============================================================================
// F-1435-B (D74, UI-02): the catalogue editor's small targets reach the size
// ============================================================================
// The browser audit measured the product drawer's Previous / Next / Close at
// 28 x 28 px, the review queue's chevrons the same, and the editor's jump
// pills and the list's row actions at 32 px. The app's control height is 36 px
// (.input-field) and an icon-only chevron gets the 44 x 44 px of the variant
// chevron beside it (family-toggle, h-11 w-11). jsdom does no layout, so these
// pin the classes that produce those sizes; the measured pixels are in the PR
// (real Chrome at 390 / 1024 / 1440).

import { readFileSync } from 'node:fs';
import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it, vi } from 'vitest';

vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({ user: { id: 'u-me', roles: ['ADMIN'] }, hasRole: () => true }),
}));
vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() }),
}));
vi.mock('../../../services/api/onlineStore', () => ({ pushApi: { pushProduct: vi.fn() } }));
vi.mock('../../../services/api/catalog', () => ({
  catalogProductsApi: {
    get: vi.fn(async () => ({ id: 'T-1', title: 'Frame', category: 'FRAME' })),
    update: vi.fn(async () => ({})),
    promote: vi.fn(),
    promoteDryRun: vi.fn(async () => ({ ok: false, gaps: [], duplicate_warnings: [] })),
  },
  catalogBulkApi: { restore: vi.fn() },
}));
vi.mock('../productAddShared', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../productAddShared')>()),
  loadCategoryRegistry: vi.fn(async () => undefined),
}));

import { CatalogProductDrawer } from '../CatalogProductDrawer';
import { ReviewQueueBar } from '../quickadd/ReviewQueueBar';

const is44 = (el: HTMLElement) =>
  expect(el.className.split(/\s+/)).toEqual(expect.arrayContaining(['h-11', 'w-11']));

describe('F-1435-B: icon-only chevrons are 44 x 44 px', () => {
  it('the product drawer Previous / Next / Close', () => {
    render(
      <MemoryRouter>
        <CatalogProductDrawer
          item={{ kind: 'imported', doc: { id: 'T-1', sku: 'F-1', title: 'Frame', category: 'FRAME' } }}
          onClose={() => {}}
          onUpdated={() => {}}
          onPrev={() => {}}
          onNext={() => {}}
        />
      </MemoryRouter>,
    );
    for (const name of ['Previous product', 'Next product', 'Close']) {
      is44(screen.getByRole('button', { name }));
    }
  });

  it('the review queue Previous / Next', () => {
    render(
      <ReviewQueueBar
        positionLabel="1 of 3" canPrev dirty={false} saving={false} approving={false}
        dryLoading={false} dryOk={null} gapChips={[]} otherIssues={[]} dupCount={0}
        onPrev={() => {}} onNext={() => {}} onSave={() => {}} onApprove={() => {}}
        {...({} as never)}
      />,
    );
    is44(screen.getByRole('button', { name: 'Previous review item' }));
    is44(screen.getByRole('button', { name: 'Next review item' }));
  });
});

describe('F-1435-B: text pills and row actions are at least the 36 px control height', () => {
  const src = (f: string) => readFileSync(`${process.cwd()}/src/pages/catalog/${f}`, 'utf8');
  it('no editor pill or list row action is left at h-8 / min-h-8 / py-0.5-only', () => {
    // Walks from `<button` to its className, stepping over `=>` in an
    // arrow-function onClick (a bare [^>] stopped there and never reached the
    // class). Icons with h-8 are not buttons, so they do not match.
    const smallButton = /<button\b(?:=>|[^>])*?\bclassName="[^"]*\b(?:min-)?h-8\b/;
    for (const f of ['CatalogManagerPage.tsx', 'quickadd/SaveBar.tsx', 'quickadd/OnlineStrip.tsx', 'quickadd/IdentitySection.tsx']) {
      expect(src(f), f).not.toMatch(smallButton);
    }
    // Positive pins for the raised classes, so a revert of any one file fails here too.
    expect(src('CatalogManagerPage.tsx').match(/className="inline-flex h-9 items-center gap-1 rounded-lg border/g) ?? []).toHaveLength(3);
    expect(src('quickadd/SaveBar.tsx')).toMatch(/className="inline-flex min-h-9 items-center rounded-full bg-red-50/);
    expect(src('quickadd/OnlineStrip.tsx')).toMatch(/className="inline-flex min-h-9 items-center rounded-full bg-amber-50/);
    expect(src('quickadd/IdentitySection.tsx')).toMatch(/className="mb-3 inline-flex min-h-9 items-center gap-1.5 rounded-full/);
    for (const f of ['quickadd/ColourNameSuggest.tsx', 'quickadd/IdentitySection.tsx']) {
      // The colour / suggestion apply buttons.
      expect(src(f), f).toMatch(/className="inline-flex min-h-9 items-center gap-1 rounded-md border border-blue-200/);
    }
  });
});
