// ============================================================================
// IMS 2.0 - the bulk press must show what it did NOT do
// ============================================================================
// The owner's original complaint was a screen that said "pending: 0" while
// nothing had been queued. The same lie moved into the sweep panel: the backend
// counts a photo-less product as `refused_no_photo` and a product that reached
// Shopify but was never made visible as `publish_withheld` -- and the screen
// rendered NEITHER, showing only "N processed". A sweep of 30 good products and
// 10 photo-less ones read as "35 processed" with a green toast.
//
// These tests drive the REAL page (the api module is mocked), because a test of
// a badge component on its own would pass even if nobody ever wired the counts
// into the screen -- which is precisely the bug.
//
// BOTH DIRECTIONS: a panel that always shows the line is as useless as one that
// never does, so the clean-sweep case asserts it is ABSENT.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

const toastCalls: { kind: string; msg: string }[] = [];

vi.mock('../../../services/api/onlineStore', () => ({
  pushApi: {
    getStatus: vi.fn(),
    getLocations: vi.fn().mockResolvedValue({ mode: 'SIMULATED', reason: null, locations: [] }),
    pushAllPending: vi.fn(),
    getHistory: vi.fn(),
  },
  syncHealthApi: {
    getSyncHealth: vi.fn(),
    getParity: vi.fn(),
    getDrift: vi.fn(),
  },
}));

// The banner itself is stubbed out, but `pushToastLevel` is kept REAL: the
// sweep panel decides its per-row tick with it, and a hand-rolled copy in the
// mock would be exactly the second implementation this page just stopped
// carrying.
vi.mock('../../../components/online-store/OnlineStoreSyncBanner', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  __esModule: true,
  default: () => null,
  formatPushResult: (label: string) => label,
}));

vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => ({
    user: { user_id: 'u1', roles: ['ADMIN'], activeStoreId: 'ZZ-SOLO' },
    hasRole: (roles: string[]) => roles.includes('ADMIN'),
  }),
}));

vi.mock('../../../context/ToastContext', () => ({
  useToast: () => ({
    success: (m: string) => toastCalls.push({ kind: 'success', msg: m }),
    error: (m: string) => toastCalls.push({ kind: 'error', msg: m }),
    info: (m: string) => toastCalls.push({ kind: 'info', msg: m }),
    warning: (m: string) => toastCalls.push({ kind: 'warning', msg: m }),
  }),
}));

vi.mock('react-router-dom', () => ({
  Link: ({ children }: { children: React.ReactNode }) => <span>{children}</span>,
}));

import OnlineShopifySyncPage from '../OnlineShopifySyncPage';
import { pushApi, syncHealthApi } from '../../../services/api/onlineStore';

const LIVE_MODE = {
  mode: 'LIVE' as const,
  is_live: true,
  writes_enabled: true,
  dispatch_mode: 'live',
  creds_present: true,
  online_store_publication_id: 'gid://shopify/Publication/1',
  online_store_publication_source: 'pinned',
};

function status(overrides: Record<string, any> = {}) {
  return {
    mode: { ...LIVE_MODE, ...overrides },
    db_connected: true,
    counts: {
      products: { staged: 40, pushed: 0, pending: 40 },
      collections: { total: 0, pushed: 0, pending: 0 },
      menus: { total: 0, pushed: 0, pending: 0 },
      images: { approved: 0, pushed: 0, pending: 0 },
    },
    status_reason: null,
  };
}

function sweep(summary: Record<string, any>, pushed_count: number) {
  return {
    mode: LIVE_MODE,
    db_connected: true,
    pushed_count,
    limit_reached: false,
    batch_cap: 25,
    offset: 0,
    next_offset: null,
    eligible_total: null,
    summary: { products: summary },
    results: [],
  };
}

async function pressEntity(index: number) {
  render(<OnlineShopifySyncPage />);
  await waitFor(() => expect(pushApi.getStatus).toHaveBeenCalled());
  const buttons = await screen.findAllByRole('button', { name: /^Push$/ });
  await userEvent.click(buttons[index]);
  await waitFor(() => expect(pushApi.pushAllPending).toHaveBeenCalled());
}

async function pressProducts() {
  render(<OnlineShopifySyncPage />);
  await waitFor(() => expect(pushApi.getStatus).toHaveBeenCalled());
  const buttons = await screen.findAllByRole('button', { name: /^Push$/ });
  await userEvent.click(buttons[0]); // the Products card is the first entity
  await waitFor(() => expect(pushApi.pushAllPending).toHaveBeenCalled());
}

beforeEach(() => {
  toastCalls.length = 0;
  vi.clearAllMocks();
  (pushApi.getStatus as any).mockResolvedValue(status());
  (pushApi.getHistory as any).mockResolvedValue({ entries: [], db_connected: true });
  (syncHealthApi.getSyncHealth as any).mockResolvedValue({ unavailable: true });
  (syncHealthApi.getParity as any).mockResolvedValue({ unavailable: true });
  (syncHealthApi.getDrift as any).mockResolvedValue({ unavailable: true });
});

describe('the bulk press reports what it refused', () => {
  it('reports omitted sibling options as an amber catalogue warning', async () => {
    (pushApi.pushAllPending as any).mockResolvedValue(
      sweep({ pushed: 1, failed: 0, noop: 0, variants_held: 1 }, 1),
    );
    await pressProducts();
    expect(await screen.findByText(/1 colours\/sizes left off \(incomplete options\)/)).toBeTruthy();
    expect(screen.queryByText(/NO stock written/)).toBeNull();
    expect(toastCalls.some((t) => t.kind === 'warning' && /incomplete options/.test(t.msg))).toBe(true);
  });

  it('gives a colour held for a catalogue reason its own line, never "NO stock written"', async () => {
    // Review of #1276.
    (pushApi.pushAllPending as any).mockResolvedValue(
      sweep({ pushed: 1, failed: 0, noop: 0, catalogue_held: 1 }, 1),
    );
    await pressProducts();
    expect(await screen.findByText(/1 with a colour\/size held/)).toBeTruthy();
    expect(screen.queryByText(/NO stock written/)).toBeNull();
    expect(toastCalls.some((t) => t.kind === 'warning' && /colour\/size held back/.test(t.msg))).toBe(true);
  });

  it('shows the photo refusals and does not fold them into "processed"', async () => {
    // 25 went to Shopify; 10 were refused for having no photograph.
    (pushApi.pushAllPending as any).mockResolvedValue(
      sweep({ pushed: 25, failed: 0, noop: 0, refused_no_photo: 10 }, 25),
    );

    await pressProducts();

    expect(await screen.findByText(/10 refused \(no photograph\)/i)).toBeTruthy();
    expect(screen.getByText(/25 processed/)).toBeTruthy();
    expect(screen.queryByText(/35 processed/)).toBeNull();
    const msg = toastCalls.map((t) => t.msg).join(' | ');
    expect(msg).toMatch(/10 refused \(no photograph\)/i);
  });

  it('shows the products that reached Shopify but were never made visible', async () => {
    (pushApi.pushAllPending as any).mockResolvedValue(
      sweep({ pushed: 0, failed: 0, noop: 0, publish_withheld: 5 }, 0),
    );

    await pressProducts();

    expect(await screen.findByText(/5 NOT made visible/i)).toBeTruthy();
    // ...and the toast is NOT a green success over five invisible products.
    expect(toastCalls.some((t) => t.kind === 'success')).toBe(false);
  });

  // PANEL ROUND 7 (first-push). The bulk press SWALLOWED the stock code: a
  // product that published with its quantities written NOWHERE tallied as a
  // plain `pushed`, so refused/withheld/failed all read 0 and this screen fired
  // toast.success with a green tick beside each row. On prod's day-1 state that
  // is the NORMAL path -- Gangadham Pune fulfils online orders and is mapped to
  // no shop by the owner's own decision, so every one of the 121 presses carries
  // a stock code, and the owner could not tell from the sweep whether 1 or 121
  // listings went live reading SOLD OUT.
  //
  // RECHECK ROUND 1: that bucket was "stock not OK", not "nothing written", so
  // on day 1 (Pune ticked + unmapped, the three mapped shops WRITTEN) the toast
  // read "12 live with NO stock written (sold out)" beside a line quoting the
  // opposite. The backend now splits on what Shopify accepted; this screen
  // says which it was.
  it('shows the listings that went live with a stock WARNING (their shops were written), and does not call it green', async () => {
    (pushApi.pushAllPending as any).mockResolvedValue({
      ...sweep({ pushed: 12, failed: 0, noop: 0, stock_warning: 12 }, 12),
      results: [
        {
          entity: 'product',
          target_id: 'P1',
          ok: true,
          code: 'SHOPIFY_LOCATION_UNMAPPED',
          error: 'Shopify location(s) that fulfil online orders but map to no shop: Gangadham Pune',
        },
      ],
    });

    await pressProducts();

    expect(await screen.findByText(/12 live with a stock warning/i)).toBeTruthy();
    expect(screen.queryByText(/NO stock written/i)).toBeNull();
    expect(toastCalls.some((t) => t.kind === 'success')).toBe(false);
    const msg = toastCalls.map((t) => t.msg).join(' | ');
    expect(msg).toMatch(/12 live with a stock warning/i);
    expect(msg).not.toMatch(/sold out/i);
    expect(msg).toMatch(/SHOPIFY_LOCATION_UNMAPPED/);
    // ...and the row itself is not ticked green. `r.ok` alone painted it that
    // way; the rule is pushToastLevel, the same one the drawer press uses.
    const row = (await screen.findByText('product P1')).closest('li') as HTMLElement;
    expect(row.querySelector('.text-green-600')).toBeNull();
    expect(row.querySelector('.text-amber-600')).toBeTruthy();
  });

  // RECHECK ROUND 2 (one rule, display). A clean press whose every accepted
  // number was 0 landed in `pushed` and the summary line said nothing, while
  // the drawer toast for the same press said "live and SOLD OUT" from its own
  // TypeScript re-derivation. The backend writer now stamps `sold_out` and the
  // tally counts it; this line prints the count. Drop the `sold_out` term from
  // the summary line -> this fails.
  it('shows the listings that went live cleanly but SOLD OUT (0 at every shop)', async () => {
    (pushApi.pushAllPending as any).mockResolvedValue(
      sweep({ pushed: 7, failed: 0, noop: 0, sold_out: 7 }, 7),
    );

    await pressProducts();

    const msg = toastCalls.map((t) => t.msg).join(' | ');
    expect(msg).toMatch(/7 live and SOLD OUT \(0 at every shop\)/);
    expect(msg).not.toMatch(/NO stock written/i);
  });

  it('shows the listings that went live with NO stock written (sold out), and does not call it green', async () => {
    (pushApi.pushAllPending as any).mockResolvedValue({
      ...sweep({ pushed: 3, failed: 0, noop: 0, stock_not_written: 3 }, 3),
      results: [
        {
          entity: 'product',
          target_id: 'P1',
          ok: true,
          code: 'STORE_UNMAPPED',
          error: 'no shop has a Shopify location -- nothing written',
        },
      ],
    });

    await pressProducts();

    expect(await screen.findByText(/3 live with NO stock written/i)).toBeTruthy();
    expect(toastCalls.some((t) => t.kind === 'success')).toBe(false);
    const msg = toastCalls.map((t) => t.msg).join(' | ');
    expect(msg).toMatch(/3 live with NO stock written \(sold out\)/i);
    expect(msg).toMatch(/STORE_UNMAPPED/);
  });

  // Photo order (owner 2026-10-12): live, but a photo step failed, so the
  // website's photos are not IMS's. Its own line, still queued, never green,
  // and never filed as a stock warning.
  it('shows the listings whose photos did not reach Shopify, and does not call it green', async () => {
    (pushApi.pushAllPending as any).mockResolvedValue(
      sweep({ pushed: 2, failed: 0, noop: 0, photos_not_synced: 2 }, 2),
    );

    await pressProducts();

    expect(await screen.findByText(/2 photos still attaching/)).toHaveClass('text-amber-700');
    expect(toastCalls.some((t) => t.kind === 'success')).toBe(false);
    const msg = toastCalls.map((t) => t.msg).join(' | ');
    expect(msg).toMatch(/2 photos still attaching — will finish on the next sync/);
    expect(msg).not.toMatch(/stock/i);
  });

  // Review of #1277: a live product whose photos FAILED is in `pushed`, not
  // `failed` -- so it needs its own red line or the press reads clean.
  it('names the listings whose photos FAILED in red, and does not call it green', async () => {
    (pushApi.pushAllPending as any).mockResolvedValue(
      sweep({ pushed: 1, failed: 0, noop: 0, photos_failed: 1 }, 1),
    );

    await pressProducts();

    expect(await screen.findByText(/1 with photos FAILED/)).toHaveClass('text-red-700');
    expect(toastCalls.some((t) => t.kind === 'success')).toBe(false);
    const msg = toastCalls.map((t) => t.msg).join(' | ');
    expect(msg).toMatch(/1 live with photos FAILED \(check the photographs\)/);
  });

  // RECHECK ROUND 1: the products press ends with its OWN whole-catalogue stock
  // pass, whose verdict is over EVERY listing -- a stray SKU on an UNCHANGED
  // listing lives there and in no product row. The backend returned it as
  // `stock`; the screen read it nowhere and toasted "25 processed" over it.
  it("renders the press's own stock pass and never calls a NOT-ok one green", async () => {
    (pushApi.pushAllPending as any).mockResolvedValue({
      ...sweep({ pushed: 25, failed: 0, noop: 0 }, 25),
      stock: {
        mode: 'LIVE',
        entity: 'stock',
        action: 'noop',
        ok: false,
        code: 'STOCK_BASELINE_STRAY',
        error: 'the website is still showing a quantity for SP-1-L, which this listing no longer lists',
        payload: { changed: 0, synced: 0, failed: 0 },
      },
    });

    await pressProducts();

    const line = await screen.findByTestId('sweep-stock-line');
    expect(line.textContent).toMatch(/NOT ok/);
    expect(line.textContent).toMatch(/STOCK_BASELINE_STRAY/);
    expect(line.textContent).toMatch(/0 changed · 0 written · 0 failed/);
    expect(toastCalls.some((t) => t.kind === 'success')).toBe(false);
    const msg = toastCalls.map((t) => t.msg).join(' | ');
    expect(msg).toMatch(/stock pass NOT ok \[STOCK_BASELINE_STRAY\]/);
    expect(msg).toMatch(/SP-1-L/);
  });

  it('says nothing about refusals when there were none', async () => {
    (pushApi.pushAllPending as any).mockResolvedValue(
      sweep({ pushed: 25, failed: 0, noop: 0 }, 25),
    );

    await pressProducts();

    await screen.findByText(/25 processed/);
    expect(screen.queryByText(/refused/i)).toBeNull();
    expect(screen.queryByText(/NOT made visible/i)).toBeNull();
    expect(screen.queryByText(/stock warning/i)).toBeNull();
    expect(screen.queryByTestId('sweep-stock-line')).toBeNull();
    expect(toastCalls.some((t) => t.kind === 'success')).toBe(true);
  });
});

describe('the third door is visible before the press', () => {
  it('warns when no Online Store channel is resolved', async () => {
    (pushApi.getStatus as any).mockResolvedValue(
      status({ online_store_publication_id: null, online_store_publication_source: 'unresolved' }),
    );

    render(<OnlineShopifySyncPage />);

    expect(
      await screen.findByText(/NOT resolved — presses will publish nothing/i),
    ).toBeTruthy();
  });

  it('says nothing when the channel IS resolved', async () => {
    render(<OnlineShopifySyncPage />);
    await waitFor(() => expect(pushApi.getStatus).toHaveBeenCalled());
    expect(screen.queryByText(/presses will publish nothing/i)).toBeNull();
  });
});


describe('the safety-cap number belongs to products only', () => {
  it('names the product cap when the products sweep stops early', async () => {
    (pushApi.pushAllPending as any).mockResolvedValue({
      ...sweep({ pushed: 25, failed: 0, noop: 0 }, 25),
      limit_reached: true,
    });

    await pressEntity(0); // Products

    const info = toastCalls.filter((t) => t.kind === 'info').map((t) => t.msg).join(' | ');
    expect(info).toMatch(/safety cap of 25 products/i);
  });

  it('does NOT quote the 25-product cap for collections (they stop at 100)', async () => {
    (pushApi.pushAllPending as any).mockResolvedValue({
      ...sweep({ pushed: 100, failed: 0, noop: 0 }, 100),
      limit_reached: true,
    });

    await pressEntity(1); // Collections

    const info = toastCalls.filter((t) => t.kind === 'info').map((t) => t.msg).join(' | ');
    expect(info).not.toMatch(/25/);
    expect(info).toMatch(/run again to continue/i);
  });
});

// ---------------------------------------------------------------------------
// ROUND 3. The two fixes this page made in the last round had no test of their
// own, and the cap notice promised progress a repeat press cannot make.
// ---------------------------------------------------------------------------

describe('the channel tile states what it found, either way', () => {
  it('names the resolved publication instead of just staying quiet', async () => {
    render(<OnlineShopifySyncPage />);
    await waitFor(() => expect(pushApi.getStatus).toHaveBeenCalled());

    // Delete the tile and the "says nothing when resolved" test still passes --
    // so the tile has to be asserted PRESENT, with what it resolved.
    expect(await screen.findByText(/Online Store channel/i)).toBeTruthy();
    expect(screen.getByText(/publication pinned/i)).toBeTruthy();
  });

  it('reports a looked-up publication as resolved too (a fresh worker)', async () => {
    (pushApi.getStatus as any).mockResolvedValue(
      status({
        online_store_publication_id: 'gid://shopify/Publication/77',
        online_store_publication_source: 'looked_up',
      }),
    );

    render(<OnlineShopifySyncPage />);

    expect(await screen.findByText(/publication looked_up/i)).toBeTruthy();
    expect(screen.queryByText(/presses will publish nothing/i)).toBeNull();
  });
});

describe('the sweep names the products it deliberately left alone', () => {
  it('shows the rows a hand take-down held back', async () => {
    (pushApi.pushAllPending as any).mockResolvedValue(
      sweep({ pushed: 2, failed: 0, noop: 0, taken_down_skipped: 3 }, 2),
    );

    await pressProducts();

    expect(await screen.findByText(/3 skipped \(taken down\)/i)).toBeTruthy();
    expect(toastCalls.map((t) => t.msg).join(' | ')).toMatch(/3 skipped \(taken down\)/i);
  });

  it('shows an archived row as not listed rather than as processed', async () => {
    (pushApi.pushAllPending as any).mockResolvedValue(
      sweep({ pushed: 0, failed: 0, noop: 0, archived_not_listed: 1 }, 0),
    );

    await pressProducts();

    expect(await screen.findByText(/1 archived \(not listed\)/i)).toBeTruthy();
    expect(screen.queryByText(/1 processed/)).toBeNull();
  });

  it('says nothing about take-downs or archives on a clean sweep', async () => {
    (pushApi.pushAllPending as any).mockResolvedValue(
      sweep({ pushed: 25, failed: 0, noop: 0 }, 25),
    );

    await pressProducts();

    await screen.findByText(/25 processed/);
    expect(screen.queryByText(/taken down/i)).toBeNull();
    expect(screen.queryByText(/archived/i)).toBeNull();
  });
});

describe('the cap notice must not promise progress a repeat press cannot make', () => {
  it('neither promises progress nor forbids it when the press published nothing', async () => {
    // The cap was spent entirely on withheld rows. TWO sentences are wrong
    // here, and the screen has told both lies in turn:
    //   "run again to continue"      -- promises progress this press cannot make
    //   "pressing again will not help" -- forbids a press that DOES work, because
    //                                   the next 25 rows may be perfectly fine
    // The honest line states what happened and leaves the decision alone.
    (pushApi.pushAllPending as any).mockResolvedValue({
      ...sweep({ pushed: 0, failed: 0, noop: 0, publish_withheld: 25 }, 0),
      limit_reached: true,
    });

    await pressEntity(0); // Products

    const info = toastCalls.filter((t) => t.kind === 'info').map((t) => t.msg).join(' | ');
    expect(info).not.toMatch(/run again to continue/i);
    expect(info).not.toMatch(/will not help/i);
    expect(info).toMatch(/NOTHING went live/i);
    expect(await screen.findByText(/NOTHING went live this press/i)).toBeTruthy();
  });

  it('still says "run again to continue" when the press DID publish', async () => {
    (pushApi.pushAllPending as any).mockResolvedValue({
      ...sweep({ pushed: 25, failed: 0, noop: 0 }, 25),
      limit_reached: true,
    });

    await pressEntity(0);

    const info = toastCalls.filter((t) => t.kind === 'info').map((t) => t.msg).join(' | ');
    expect(info).toMatch(/run again to continue/i);
    expect(screen.queryByText(/pressing again will not help/i)).toBeNull();
  });
});

// Recheck round 3: ONE endpoint, TWO toasts. "Push all pending to live
// storefront" -- the page's largest green button on deploy day -- calls the same
// POST /push/all-pending as the per-entity Push button and answered with an
// unconditional green "N objects processed": it read none of the buckets nor
// the sweep's stock pass, and never showed the sweep, so its own "the lines
// below say why" pointed at nothing. Both buttons now speak through ONE builder
// (sweepToast). Put the unconditional toast.success back and the first two
// tests fail; the third keeps the builder from turning permanently amber.
describe('the cutover press speaks through the same builder as the per-entity press', () => {
  async function pressCutover() {
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    render(<OnlineShopifySyncPage />);
    await waitFor(() => expect(pushApi.getStatus).toHaveBeenCalled());
    const button = await screen.findByRole('button', { name: /push all pending to live storefront/i });
    await waitFor(() => expect(button).not.toBeDisabled());
    await userEvent.click(button);
    await waitFor(() => expect(pushApi.pushAllPending).toHaveBeenCalledWith(undefined, 500));
  }

  it('is a WARNING over the day-1 configuration, with the buckets and the stock pass on the line', async () => {
    (pushApi.pushAllPending as any).mockResolvedValue({
      ...sweep({}, 28),
      summary: {
        products: { pushed: 25, failed: 0, noop: 0, stock_warning: 25 },
        collections: { pushed: 3, failed: 0, noop: 0 },
      },
      stock: {
        ok: false,
        code: 'SHOPIFY_LOCATION_NOT_SELLING',
        error: 'mapped shop(s) whose Shopify location cannot sell online: BV-A -- listings read SOLD OUT',
        payload: { changed: 25, synced: 25, failed: 0 },
      },
    });

    await pressCutover();

    await waitFor(() => expect(toastCalls.some((t) => t.kind === 'warning')).toBe(true));
    const warn = toastCalls.find((t) => t.kind === 'warning')!;
    expect(warn.msg).toContain('Cutover push');
    expect(warn.msg).toContain('28 processed');
    expect(warn.msg).toContain('25 live with a stock warning');
    expect(warn.msg).toContain('SHOPIFY_LOCATION_NOT_SELLING');
    expect(warn.msg).toContain('SOLD OUT');
    expect(toastCalls.filter((t) => t.kind === 'success')).toEqual([]);
    // ...and the press is SHOWN: the Products card carries its stock pass.
    expect(await screen.findByTestId('sweep-stock-line')).toHaveTextContent('SHOPIFY_LOCATION_NOT_SELLING');
  });

  it('is a WARNING over a withheld publish', async () => {
    (pushApi.pushAllPending as any).mockResolvedValue(
      sweep({ pushed: 0, failed: 0, noop: 0, publish_withheld: 2 }, 0),
    );
    await pressCutover();
    await waitFor(() => expect(toastCalls.some((t) => t.kind === 'warning')).toBe(true));
    expect(toastCalls.find((t) => t.kind === 'warning')!.msg).toContain('2 NOT made visible');
    expect(toastCalls.filter((t) => t.kind === 'success')).toEqual([]);
  });

  it('is green over a clean cutover', async () => {
    (pushApi.pushAllPending as any).mockResolvedValue(sweep({ pushed: 25, failed: 0, noop: 0 }, 25));
    await pressCutover();
    await waitFor(() => expect(toastCalls.some((t) => t.kind === 'success')).toBe(true));
    expect(toastCalls.filter((t) => t.kind === 'warning')).toEqual([]);
    expect(toastCalls.find((t) => t.kind === 'success')!.msg).toContain('25 processed');
  });
});

describe('products pending while Brand Master cannot be read (D102)', () => {
  it('says "not available right now" with Retry, never a low number', async () => {
    const s = status();
    s.counts.products = { staged: 40, pushed: 0, pending: null } as any;
    (pushApi.getStatus as any).mockResolvedValue(s);
    render(<OnlineShopifySyncPage />);
    const cell = await screen.findByTestId('products-pending-unavailable');
    expect(cell.textContent).toMatch(/pending: not available right now/);
    expect(screen.queryByTestId('publish-counter')).toBeNull();
    const calls = (pushApi.getStatus as any).mock.calls.length;
    await userEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect((pushApi.getStatus as any).mock.calls.length).toBeGreaterThan(calls));
  });
});

describe('a push count block whose collection cannot be read', () => {
  it('says "Counts not available right now" with Retry, never 0 staged / 0 pushed / 0 pending', async () => {
    const s = status();
    s.counts.products = { staged: null, pushed: null, pending: null } as any;
    (pushApi.getStatus as any).mockResolvedValue(s);
    render(<OnlineShopifySyncPage />);
    const cell = await screen.findByTestId('products-counts-unavailable');
    expect(cell.textContent).toMatch(/Counts not available right now/);
    expect(screen.queryByText('staged')).toBeNull();
    expect(screen.queryByTestId('publish-counter')).toBeNull();
    const calls = (pushApi.getStatus as any).mock.calls.length;
    await userEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect((pushApi.getStatus as any).mock.calls.length).toBeGreaterThan(calls));
  });
});
