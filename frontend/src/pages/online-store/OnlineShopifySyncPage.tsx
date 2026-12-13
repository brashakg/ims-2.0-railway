// ============================================================================
// IMS 2.0 - Online Store : Shopify sync CONTROL PANEL  (BVI Phase 6)
// ============================================================================
// The frontend control surface for the (already-built, dark) IMS -> Shopify push
// engine. It is a STATUS + DRY-RUN cockpit — it never arms or bypasses the live
// gates. The live push stays owner-armed behind the backend triple-gate
// (IMS_SHOPIFY_WRITES=1 + DISPATCH_MODE=live + Shopify creds); this page only:
//
//   1. DISPLAYS the three gates + the effective mode (unmistakably "DRY-RUN" vs
//      "LIVE"), reading GET /online-store/push/status (pushApi.getStatus).
//   2. Shows per-entity pending counts from the same status payload.
//   3. Offers per-entity DRY-RUN buttons that call the SAME push engine
//      (pushApi.pushAllPending, filtered) — SIMULATED when the gates are off, so
//      they are always safe, and shows the returned plan.
//   4. Surfaces the admin sync-health / parity / drift diagnostics as read-only
//      tiles (syncHealthApi — SUPERADMIN-gated; fail-soft to "unavailable").
//   5. A "Go live" affordance that is DISABLED unless the BACKEND status reports
//      the triple-gate armed AND the viewer is ADMIN/SUPERADMIN. Even when
//      enabled it calls the SAME existing endpoint (the backend gate is the real
//      control) behind a confirm. There is NO client-side way to arm the gates.
//
// Light theme only. Matches the existing Online Store page style.

import { useCallback, useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import {
  RefreshCw,
  ShieldCheck,
  ShieldAlert,
  Zap,
  Loader2,
  Package,
  Layers,
  Menu as MenuIcon,
  Tag,
  Play,
  Rocket,
  Activity,
  ArrowLeft,
  AlertTriangle,
  CheckCircle2,
  XCircle,
  History as HistoryIcon,
  MinusCircle,
} from 'lucide-react';
import {
  pushApi,
  syncHealthApi,
  type PushStatus,
  type GeneratedMenuStatus,
  type PushResult,
  type PushSweepResult,
  type PushHistoryResult,
  type SyncHealth,
  type SyncParity,
  type SyncDrift,
} from '../../services/api/onlineStore';
import OnlineStoreSyncBanner, {
  formatPushResult,
  pushToastLevel,
  type OnlineStoreSyncBannerHandle,
} from '../../components/online-store/OnlineStoreSyncBanner';
import { useAuth } from '../../context/AuthContext';
import { useToast } from '../../context/ToastContext';
import { getErrorMessage } from '../../utils/errorHandler';

// ----------------------------------------------------------------------------
// Per-entity descriptor: which status-count block + all-pending filter it uses.
// ----------------------------------------------------------------------------
type EntityKey = 'products' | 'collections' | 'menus' | 'variant-prices';

interface EntityDef {
  key: EntityKey;
  /** all-pending `entities` CSV token. */
  token: string;
  label: string;
  icon: typeof Package;
  /** Label for the "already on Shopify" count. */
  pushedLabel: string;
  /** Label for the "not yet pushed / dirty" count. */
  pendingLabel: string;
  /** Opt-in resync action with NO status-count block (e.g. variant-prices):
   *  the card shows `note` instead of the staged/pushed/pending triplet. */
  optIn?: boolean;
  /** Explanatory copy for opt-in cards, shown in place of the count triplet. */
  note?: string;
}

const ENTITIES: EntityDef[] = [
  { key: 'products', token: 'products', label: 'Products', icon: Package, pushedLabel: 'pushed', pendingLabel: 'pending' },
  { key: 'collections', token: 'collections', label: 'Collections', icon: Layers, pushedLabel: 'pushed', pendingLabel: 'pending' },
  { key: 'menus', token: 'menus', label: 'Menus', icon: MenuIcon, pushedLabel: 'pushed', pendingLabel: 'pending' },
  {
    // Opt-in bulk price/compare-at/barcode resync over every product already on
    // Shopify (the "MRP revision" resync). NOT in the default sweep -- a normal
    // product push already carries prices -- so it is its own explicit card.
    key: 'variant-prices',
    token: 'variant-prices',
    label: 'Variant prices',
    icon: Tag,
    pushedLabel: 'resynced',
    pendingLabel: '',
    optIn: true,
    note:
      'Re-push price / compare-at / barcode for EVERY product already on Shopify — the bulk MRP / ' +
      'discount-rule price resync. Pages through the whole mapped set in batches; a product whose ' +
      'variants have no Shopify mapping yet is reported as "no-op", never counted as pushed.',
  },
];

/** An aware ISO instant rendered on the IST clock (the business calendar),
 *  never the viewer's browser zone. */
function fmtIST(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString('en-IN', { timeZone: 'Asia/Kolkata', dateStyle: 'medium', timeStyle: 'short' }) + ' IST';
}

function fmt(n: number | null | undefined): string {
  if (n === null || n === undefined) return '—';
  try {
    return n.toLocaleString('en-IN');
  } catch {
    return String(n);
  }
}

/** Read a per-entity count block from the status payload (shapes differ slightly
 *  per entity — products use staged, all carry pushed/pending). */
function countsFor(
  status: PushStatus | null,
  key: EntityKey,
): { pushed: number; pending: number; pendingUnknown: boolean; unavailable: boolean; totalLabel: string; total: number } {
  const c = (status?.counts ?? {}) as Record<string, any>;
  const block = (c[key] ?? {}) as Record<string, number | null | undefined>;
  const pushed = Number(block.pushed ?? 0);
  const pending = Number(block.pending ?? 0);
  // D102: the server sends pending null when the push gate (Brand Master)
  // could not be read -- unknown, never shown as a low number.
  const pendingUnknown = block.pending === null;
  // The server sends EVERY figure null when the collection itself could not
  // be read -- no counts at all, never "0 staged / 0 pushed / 0 pending".
  const unavailable = block.pushed === null;
  // Products -> staged; collections/menus -> total.
  const total = Number(block.staged ?? block.total ?? 0);
  const totalLabel = key === 'products' ? 'staged' : 'total';
  return { pushed, pending, pendingUnknown, unavailable, total, totalLabel };
}

// ----------------------------------------------------------------------------
// The self-maintaining website menu (owner 2026-10-29): one line on the Menus
// card -- it rebuilds itself from the collections with products after every
// sync and is pushed only when it changed.
// ----------------------------------------------------------------------------
export function GeneratedMenuLine({ menus }: { menus: GeneratedMenuStatus[] | null }) {
  if (menus === null) return null;
  if (menus.length === 0) {
    return (
      <p className="mt-1.5 text-[11px] text-amber-800" data-testid="generated-menu-line">
        No self-maintaining menu set up yet - the website menu is still the hand-made one.
      </p>
    );
  }
  return (
    <div className="mt-1.5 space-y-0.5" data-testid="generated-menu-line">
      <p className="text-[11px] text-gray-600">
        {menus.length} generated menu{menus.length === 1 ? '' : 's'} - rebuilt from the collections with products
        after every sync, pushed only when it changed.
      </p>
      {menus.map((m) => {
        const lp = m.last_push;
        const failed = lp && lp.ok === false && !lp.waiting;
        return (
          <p key={m.menu_id} className={'text-[11px] ' + (failed ? 'text-red-700' : 'text-gray-600')}>
            <span className="font-mono">{m.handle}</span>: {m.item_count ?? 0} top-level items
            {m.hidden_count ? `, ${m.hidden_count} hidden (empty)` : ''} - last pushed{' '}
            {m.last_pushed_at ? fmtIST(m.last_pushed_at) : 'never'}
            {lp?.waiting
              ? ` - not sent: ${lp.reason || 'waiting'}`
              : lp
                ? ` - last attempt ${lp.mode === 'LIVE' ? 'LIVE' : 'dry-run'} ${lp.ok ? 'ok' : 'FAILED'}`
                : ''}
            {failed && (lp?.error || lp?.reason) ? `: ${lp?.error || lp?.reason}` : ''}
          </p>
        );
      })}
    </div>
  );
}

// ----------------------------------------------------------------------------
// Gate chip — one for each of the three gates, colour-keyed to armed/blocked.
// ----------------------------------------------------------------------------
function GateChip({
  label,
  on,
  detail,
}: {
  label: string;
  /** null = unknown (backend didn't say), false = blocking, true = armed. */
  on: boolean | null | undefined;
  detail?: string;
}) {
  const armed = on === true;
  const unknown = on === null || on === undefined;
  const cls = armed
    ? 'bg-green-100 text-green-800 border-green-200'
    : unknown
      ? 'bg-gray-100 text-gray-600 border-gray-200'
      : 'bg-amber-100 text-amber-900 border-amber-300';
  return (
    <div className={'rounded-lg border px-3 py-2 ' + cls}>
      <div className="flex items-center gap-1.5 text-xs font-semibold">
        {armed ? <CheckCircle2 className="w-3.5 h-3.5" /> : <XCircle className="w-3.5 h-3.5" />}
        {label}
      </div>
      <div className="mt-0.5 text-[11px] opacity-90">{detail ?? (armed ? 'armed' : unknown ? 'unknown' : 'blocking')}</div>
    </div>
  );
}

// ONE message + ONE level for POST /push/all-pending, whichever button pressed
// it. The per-entity Push button and the cutover button ("Push all pending to
// live storefront") call the SAME endpoint; only the first read the buckets, so
// on deploy day the page's largest green button answered "25 objects processed"
// in GREEN over 25 listings live with a stock warning and a stock pass that was
// not ok. `token` undefined = the cutover press over EVERY entity: the buckets
// are summed across them.
function sweepToast(
  label: string,
  res: PushSweepResult,
  token?: string,
): { level: 'success' | 'warning'; msg: string } {
  const where = res.mode?.mode === 'LIVE' ? 'LIVE push' : 'dry-run (SIMULATED)';
  const buckets = token ? [res.summary?.[token] ?? {}] : Object.values(res.summary ?? {});
  const n = (k: string) =>
    buckets.reduce((t, b) => t + Number((b as Record<string, unknown>)?.[k] ?? 0), 0);
  // WHAT DID NOT GO. A refusal (no photograph) and a withheld publish (the
  // product reached Shopify but no customer can see it) are neither
  // successes nor Shopify breakages — and a press that reports only its
  // successes is the "pending: 0 over an empty queue" lie one screen over.
  const failed = n('failed');
  const noop = n('noop');
  const refused = n('refused_no_photo');
  const withheld = n('publish_withheld');
  const heldDown = n('taken_down_skipped');
  const archived = n('archived_not_listed');
  // Archived and never published: out of the queue on purpose, not a refusal.
  const archivedLeft = n('archived_skipped');
  const oldPrice = n('price_not_synced');
  const variantsHeld = n('variants_held');
  // LIVE, BUT A COLOUR/SIZE HELD FOR A CATALOGUE REASON (no price, looks the
  // same as another): its own line, never "NO stock written" (review of #1276).
  const catalogueHeld = n('catalogue_held');
  // LIVE, BUT ITS PHOTOS ARE NOT IMS's (a photo step failed): still queued,
  // and the website's photo 1 may not be the main photo IMS shows.
  const oldPhotos = n('photos_not_synced');
  // LIVE, BUT ITS PHOTOS FAILED (a refusal, or still incomplete on a later
  // run): live, so not in `failed` -- its own red count.
  const photosFailed = n('photos_failed');
  // LIVE, BUT SOLD OUT. The listing published and its quantities reached
  // no location at all (no shop mapped, two SKUs on one inventory
  // item...). It has its own count for the same reason the OLD price
  // does -- and without it this press read GREEN over 121 listings whose
  // stock was written nowhere.
  const noStock = n('stock_not_written');
  // LIVE, WRITTEN, WITH A WARNING. The mapped shops' numbers DID go out
  // (Pune stray, one shop unknown, a stray baseline SKU). The backend
  // splits this from the line above on what Shopify accepted; folded
  // together, day 1 read "121 live with NO stock written (sold out)"
  // beside a line quoting the opposite.
  const stockWarn = n('stock_warning');
  // LIVE AND SOLD OUT, CLEANLY. Every number the writer sent was 0 -- the
  // backend's own stamp (`stock.sold_out`), the same word the drawer toast
  // prints, never re-derived from the quantities here. Correct (IMS is
  // master) but said, because on the rebuilt catalogue with one stock unit
  // it is nearly every press and the line used to say nothing.
  const soldOut = n('sold_out');
  // THE SWEEP'S OWN STOCK PASS. A products press ends with a whole-
  // catalogue stock pass whose verdict is over EVERY listing -- an
  // unchanged listing's stray SKU or unknown shop lives here and in no
  // product row. It was returned and read nowhere; the toast said
  // "25 processed" over it.
  const stockPass = res.stock ?? null;
  const stockPassBad = !!stockPass && stockPass.ok === false;
  const stockPassLine = stockPassBad
    ? ` · stock pass NOT ok${stockPass?.code ? ` [${stockPass.code}]` : ''}${stockPass?.error ? ` — ${stockPass.error}` : ''}`
    : '';
  // WHY. Counts alone ("6 NOT made visible") send the owner hunting; the
  // first failed row's server message rides on the toast itself. A row
  // that is ok but carries a code (live at the OLD price) counts too.
  const firstFail = (res.results ?? []).find((r) => (!r.ok || r.code) && (r.error || r.reason));
  const why = firstFail
    ? ` — ${firstFail.error || firstFail.reason}${firstFail.code ? ` [${firstFail.code}]` : ''}`
    : '';
  const msg =
    `${label}: ${where} — ${res.pushed_count ?? 0} processed` +
    (failed ? ` · ${failed} failed` : '') +
    (noop ? ` · ${noop} no-op` : '') +
    (refused ? ` · ${refused} refused (no photograph)` : '') +
    (withheld ? ` · ${withheld} NOT made visible` : '') +
    (heldDown ? ` · ${heldDown} skipped (taken down)` : '') +
    (archived ? ` · ${archived} archived (not listed)` : '') +
    (archivedLeft ? ` · ${archivedLeft} archived (left the queue)` : '') +
    (variantsHeld ? ` · ${variantsHeld} colours/sizes left off (incomplete options)` : '') +
    (catalogueHeld ? ` · ${catalogueHeld} live with a colour/size held back (fix it in the catalogue)` : '') +
    (oldPrice ? ` · ${oldPrice} at the OLD price (price not synced)` : '') +
    (oldPhotos ? ` · ${oldPhotos} photos still attaching — will finish on the next sync` : '') +
    (photosFailed ? ` · ${photosFailed} live with photos FAILED (check the photographs)` : '') +
    (noStock ? ` · ${noStock} live with NO stock written (sold out)` : '') +
    (stockWarn ? ` · ${stockWarn} live with a stock warning (see the stock line)` : '') +
    (soldOut ? ` · ${soldOut} live and SOLD OUT (0 at every shop)` : '') +
    why +
    stockPassLine;
  const bad =
    refused || withheld || variantsHeld || catalogueHeld || oldPhotos || photosFailed || noStock || stockWarn || stockPassBad || failed;
  return { level: bad ? 'warning' : 'success', msg };
}

export default function OnlineShopifySyncPage() {
  const toast = useToast();
  const { hasRole } = useAuth();
  // Go-live is integration-critical -> SUPERADMIN / ADMIN only (matches the
  // backend push router gate). This only controls whether the affordance is
  // clickable; the BACKEND triple-gate is the real control.
  const canGoLive = hasRole(['SUPERADMIN', 'ADMIN']);

  const bannerRef = useRef<OnlineStoreSyncBannerHandle>(null);

  const [status, setStatus] = useState<PushStatus | null>(null);
  const [loading, setLoading] = useState(true);
  const [health, setHealth] = useState<SyncHealth | null>(null);
  const [parity, setParity] = useState<SyncParity | null>(null);
  const [drift, setDrift] = useState<SyncDrift | null>(null);
  // One flag per tile: the slow Shopify drift read never holds up the others.
  const [diagLoading, setDiagLoading] = useState({ health: true, parity: true, drift: true });

  // Per-entity dry-run state: which entity is running + its last sweep result.
  const [running, setRunning] = useState<EntityKey | null>(null);
  const [sweeps, setSweeps] = useState<Partial<Record<EntityKey, PushSweepResult>>>({});
  const [goingLive, setGoingLive] = useState(false);
  const [syncingLive, setSyncingLive] = useState(false);
  // STOCK (owner ruling 2026-09-06, per-store locations): the one-button pass
  // that writes each shop's own quantity, per SKU, at that shop's Shopify
  // location for every listing whose numbers changed. "Preview first" runs
  // the same pass as a SIMULATED plan with zero network, even while LIVE.
  const [pushingStock, setPushingStock] = useState(false);
  const [stockResult, setStockResult] = useState<PushResult | null>(null);
  const [previewFirst, setPreviewFirst] = useState(true);
  // Shopify's own location list (empty when DARK) -- joined to the shops
  // below so the table can say whether a mapped location sells online.
  const [locations, setLocations] = useState<
    Awaited<ReturnType<typeof pushApi.getLocations>>['locations']
  >([]);
  // The WRITER's per-shop "cannot sell online" verdict (GET /push/locations
  // `dead`, from shopify_push.score_locations) plus whether Shopify answered
  // the list at all. The table's "Sells online" cell prints THIS, never a
  // TypeScript re-derivation from `locations`: Shopify's list omits
  // DEACTIVATED locations, so the `isActive` half of the verdict is answered
  // by ABSENCE and a re-derivation read "yes" for a deactivated location and
  // "read needs LIVE" for a deleted one -- on a live read, two lines under a
  // stock line coding SHOPIFY_LOCATION_NOT_SELLING for the same shop.
  const [locationVerdict, setLocationVerdict] = useState<{
    read: boolean;
    dead: NonNullable<Awaited<ReturnType<typeof pushApi.getLocations>>['dead']>;
  }>({ read: false, dead: [] });
  // Variant-prices paged resync progress (OS-017): {done, total} while looping.
  const [resyncProgress, setResyncProgress] = useState<{ done: number; total: number | null } | null>(null);

  // Push history (OS-047): the read-only ONLINE_STORE_PUSH audit ledger.
  const [history, setHistory] = useState<PushHistoryResult | null>(null);
  const [historyLoading, setHistoryLoading] = useState(true);
  const [historyFilter, setHistoryFilter] = useState<'all' | 'live' | 'failed'>('all');

  const loadStatus = useCallback(async () => {
    setLoading(true);
    try {
      const s = await pushApi.getStatus();
      setStatus(s);
      // Never throws: [] when DARK or unreadable.
      const read = await pushApi.getLocations();
      setLocations(read.locations);
      setLocationVerdict({ read: read.read === true, dead: read.dead ?? [] });
    } finally {
      setLoading(false);
    }
  }, []);

  const loadHistory = useCallback(async (filter?: 'all' | 'live' | 'failed') => {
    const f = filter ?? historyFilter;
    setHistoryLoading(true);
    try {
      const opts: { limit: number; mode?: 'LIVE'; ok?: boolean } = { limit: 50 };
      if (f === 'live') opts.mode = 'LIVE';
      if (f === 'failed') opts.ok = false;
      setHistory(await pushApi.getHistory(opts));
    } finally {
      setHistoryLoading(false);
    }
    // historyFilter is passed explicitly on filter clicks; the deps stay stable.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [historyFilter]);

  const loadDiagnostics = useCallback(() => {
    setDiagLoading({ health: true, parity: true, drift: true });
    const done = (tile: 'health' | 'parity' | 'drift') => () => setDiagLoading((s) => ({ ...s, [tile]: false }));
    // Each tile sets its own state as its read lands (the api calls are fail-soft).
    void syncHealthApi.getSyncHealth().then(setHealth).finally(done('health'));
    void syncHealthApi.getParity().then(setParity).finally(done('parity'));
    void syncHealthApi.getDrift().then(setDrift).finally(done('drift'));
  }, []);

  useEffect(() => {
    loadStatus();
    loadDiagnostics();
    loadHistory();
    // Load once on mount; loadHistory re-fires on filter clicks explicitly.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [loadStatus, loadDiagnostics]);

  // Every read Refresh starts, the slow Shopify drift read included: a press
  // while one still runs would start a second one (review of #1275).
  const refreshBusy = loading || diagLoading.health || diagLoading.parity || diagLoading.drift;

  const refreshAll = () => {
    loadStatus();
    loadDiagnostics();
    loadHistory();
    bannerRef.current?.refresh();
  };

  const isLive = !!status?.mode?.is_live;
  // HQ-UX-08: a refused/failed status read (status_reason set) is UNKNOWN, not
  // an authoritative OFF -- the shared banner explains it; no gate values here.
  const postureKnown = !!status && !status.status_reason;
  const rawCounts = Object.entries(parity?.parity?.entities ?? {}).filter(([name]) => name !== 'catalog_products');

  // Run a DRY-RUN (or, if the gates are armed, the real) push for one entity via
  // the shared engine. It is SIMULATED whenever the backend reports DARK, so this
  // is safe to run at any time. The returned mode tells the truth either way.
  //
  // OS-017: the variant-prices resync PAGES through the WHOLE mapped set. Its
  // eligible set (products already on Shopify) never shrinks after a resync, so
  // a single capped call would rescan the same first ~100 products forever —
  // instead we loop with the backend's next_offset until it comes back null,
  // and report updated / no-op / failed separately (a no-op is NOT a success).
  const runEntity = async (ent: EntityDef) => {
    setRunning(ent.key);
    try {
      if (ent.key === 'variant-prices') {
        let offset = 0;
        let total: number | null = null;
        let updated = 0;
        let noop = 0;
        let failed = 0;
        let processed = 0;
        let last: PushSweepResult | null = null;
        setResyncProgress({ done: 0, total: null });
        // Hard page cap: 80 pages x 100 = 8,000 products (catalog is ~4.4k).
        for (let page = 0; page < 80; page++) {
          const res = await pushApi.pushAllPending(ent.token, 100, offset);
          last = res;
          const s = res.summary?.[ent.token] ?? {};
          updated += Number(s?.pushed ?? 0);
          noop += Number(s?.noop ?? 0);
          failed += Number(s?.failed ?? 0);
          processed += Number(res.pushed_count ?? 0);
          total = res.eligible_total ?? total;
          setResyncProgress({ done: processed, total });
          if (res.next_offset === null || res.next_offset === undefined) break;
          offset = res.next_offset;
        }
        // #950: the loop caps at 80 pages. If it exited with next_offset still
        // non-null, the cap (not an exhausted set) ended it — NOT everything was
        // resynced. Surface it like the OS-046 safety-cap case (limit_reached +
        // the run-again toast) instead of silently reporting a finished sweep.
        const capHit =
          last != null && last.next_offset !== null && last.next_offset !== undefined;
        if (last) {
          // Store the AGGREGATED tallies (the last page's rows for the detail
          // list, the whole run's counts for the honest headline).
          setSweeps((prev) => ({
            ...prev,
            [ent.key]: {
              ...last!,
              pushed_count: processed,
              limit_reached: capHit,
              summary: { [ent.token]: { pushed: updated, failed, noop } },
            },
          }));
        }
        const where = last?.mode?.mode === 'LIVE' ? 'LIVE push' : 'dry-run (SIMULATED)';
        const msg =
          `${ent.label}: ${where} — ${updated} updated, ${noop} no-op (variants not mapped), ` +
          `${failed} failed of ${total ?? processed} mapped products`;
        if (failed > 0) toast.warning(msg);
        else toast.success(msg);
        // OS-046: a capped run must never read as complete — same run-again cue.
        if (capHit) {
          toast.info(
            `${ent.label}: stopped at the page safety cap — not everything was resynced; ` +
              'run again to continue.',
          );
        }
      } else {
        const res = await pushApi.pushAllPending(ent.token, 100);
        setSweeps((prev) => ({ ...prev, [ent.key]: res }));
        const said = sweepToast(ent.label, res, ent.token);
        toast[said.level](said.msg);
        // OS-046: never let a capped sweep read as complete. The batch cap is a
        // PRODUCTS number; collections/menus/images stop at the request limit.
        if (res.limit_reached) {
          const capText =
            ent.token === 'products' ? `the safety cap of ${res.batch_cap ?? 25} products` : 'the page safety cap';
          // "Run again to continue" promises progress a repeat press can only
          // make if THIS press made some. When nothing went live, say so
          // instead — the reasons above are what has to change, not the count
          // of presses.
          toast.info(
            Number(res.pushed_count ?? 0) > 0
              ? `${ent.label}: stopped at ${capText} — run again to continue (the pending count ` +
                  'below shows the remainder).'
              : `${ent.label}: stopped at ${capText}, but NOTHING went live this press — ` +
                  'the lines above say why. Press again to try the products behind these.',
          );
        }
      }
      // A push may have written back Shopify ids (LIVE) or cleared nothing
      // (dry-run) — refresh counts + banner + history either way.
      loadStatus();
      loadHistory();
      bannerRef.current?.refresh();
    } catch (e: any) {
      toast.error(`${ent.label}: push failed — ${getErrorMessage(e, 'error')}`);
    } finally {
      setRunning(null);
      setResyncProgress(null);
    }
  };

  // The "Go live" cutover push. Enabled ONLY when the backend reports the triple
  // gate armed AND the viewer is ADMIN/SUPERADMIN. Even then it just calls the
  // SAME all-pending endpoint — the backend gate is the real control. We never
  // arm anything client-side.
  const goLive = async () => {
    if (!isLive || !canGoLive) return;
    const ok = window.confirm(
      'LIVE Shopify push — this writes products (with their photos), collections and menus to the ' +
        'live storefront (bettervision.in) now. Continue?',
    );
    if (!ok) return;
    setGoingLive(true);
    try {
      const res = await pushApi.pushAllPending(undefined, 500);
      // The SAME builder as the per-entity button -- one endpoint, one toast.
      // The Products card gets the press's product rows, buckets and stock
      // pass, so "the lines below say why" points at something.
      setSweeps((prev) => ({
        ...prev,
        products: {
          ...res,
          pushed_count: Number(res.summary?.products?.pushed ?? 0),
          results: (res.results ?? []).filter((r) => r.entity === 'product'),
        },
      }));
      const said = sweepToast('Cutover push', res);
      toast[said.level](said.msg);
      // OS-046: a capped run must never read as "cutover done". Products stop at
      // the backend's hard batch cap (one press = a bounded number of listings in
      // front of customers); everything else at the 500-object valve.
      if (res.limit_reached) {
        toast.info(
          `Stopped at a safety cap (${res.batch_cap ?? 25} PRODUCTS per press; other objects ` +
            'stop at 500) — NOT everything was pushed. ' +
            (Number(res.pushed_count ?? 0) > 0
              ? 'Click again to continue; the pending counts below show the remainder.'
              : 'NOTHING went live this press — the lines below say why. Click again to try ' +
                'the objects behind these.'),
        );
      }
      loadStatus();
      loadDiagnostics();
      loadHistory();
      bannerRef.current?.refresh();
    } catch (e: any) {
      toast.error(`Cutover push failed — ${getErrorMessage(e, 'error')}`);
    } finally {
      setGoingLive(false);
    }
  };

  // "Sync live products now" (owner ruling 2026-09-06): the SAME function the
  // 01:00 / 09:00 IST schedule runs. Re-pushes products ALREADY on Shopify
  // that were edited in IMS and first-publishes queued new ones (owner ruling
  // 2026-10-20; capped per run, shopify_live_sync). SIMULATED when
  // the gates are off, so it is always safe; a LIVE press confirms first.
  const syncLiveNow = async () => {
    if (!canGoLive || syncingLive) return;
    if (isLive) {
      const ok = window.confirm(
        'LIVE sync — every product already on bettervision.in that was edited in IMS will be ' +
          'updated on Shopify now, and queued new products that pass the website checks are ' +
          'published for the first time (up to 25 in this press; the rest go in the next run). Continue?',
      );
      if (!ok) return;
    }
    setSyncingLive(true);
    try {
      const { run } = await pushApi.syncLiveNow();
      const where = run?.mode === 'LIVE' ? 'LIVE' : 'dry-run (SIMULATED)';
      // The backend keeps publish_withheld OUT of `failed` on purpose, and the
      // run's stock verdict was on no toast: a withheld first publish under a
      // throttled tracking call read "0 updated, 0 failed" in GREEN, and under
      // the day-1 locations run.stock.ok is false on EVERY run.
      const withheld = Number(run?.publish_withheld ?? 0);
      const stockBad = run?.stock?.ok === false;
      // Live, so neither is in `failed` -- but neither is a clean success.
      const photosPending = Number(run?.photos_not_synced ?? 0);
      const photosFailed = Number(run?.photos_failed ?? 0);
      const line =
        `Live sync (${where}): ${run?.pushed_ok ?? 0} updated, ${run?.first_published ?? 0} ` +
        `${run?.mode === 'LIVE' ? 'first published' : 'would be first published'}, ${run?.failed ?? 0} failed, ` +
        `${run?.awaiting_first_publish ?? 0} awaiting first publish` +
        (run?.first_publish_not_checked ? ` (${run.first_publish_not_checked} not yet checked this run)` : '') +
        (withheld ? `, ${withheld} NOT made visible` : '') +
        (photosPending ? `, ${photosPending} photos still attaching` : '') +
        (photosFailed ? `, ${photosFailed} with photos FAILED` : '') +
        (stockBad
          ? ` · stock pass NOT ok${run?.stock?.code ? ` [${run.stock.code}]` : ''}${run?.stock?.error ? ` — ${run.stock.error}` : ''}`
          : '');
      if (run?.failed || withheld || stockBad || photosPending || photosFailed) toast.warning(line);
      else toast.success(line);
      if (run?.limit_reached) {
        toast.info(`Stopped at the per-run cap (${run.limit ?? '?'} products) — run again to continue.`);
      }
      loadStatus();
      loadHistory();
      bannerRef.current?.refresh();
    } catch (e: any) {
      toast.error(`Live sync failed — ${getErrorMessage(e, 'error')}`);
    } finally {
      setSyncingLive(false);
    }
  };

  const pushStock = async () => {
    setPushingStock(true);
    try {
      const res = await pushApi.pushStock(previewFirst);
      setStockResult(res);
      const p = (res.payload ?? {}) as Record<string, any>;
      const where = res.mode === 'LIVE' ? 'LIVE' : 'preview';
      const line =
        `Stock (${where}): ${fmt(p.changed)} of ${fmt(p.candidates)} listings changed` +
        (res.mode === 'LIVE' ? `, ${fmt(p.synced)} written` : ' — nothing sent');
      if (res.ok) {
        toast.success(line);
      } else {
        // ONE rule: the count line ALWAYS comes first, then the reason. A
        // not-ok pass still writes every mapped row it can (STORE_UNMAPPED,
        // SHOPIFY_LOCATION_UNMAPPED, SHOPIFY_LOCATION_NOT_SELLING,
        // STOCK_ONHAND_UNKNOWN, STOCK_TARGET_MISSING/DUPLICATE,
        // STOCK_STORE_ORPHAN, STORE_LOCATION_DUPLICATE), so the old
        // "Stock not written" arm told the owner nothing had gone to Shopify
        // over a press that had just written three shops' numbers.
        // The reason is the BACKEND's line, whole: a TypeScript re-spelling of
        // the STORE_UNMAPPED rung dropped "nothing was written anywhere" and
        // every " -- ALSO:" rung riding under it (SOLD OUT, a stray SKU...).
        toast.warning(`${line}. ${res.error || res.code || 'see result'}`);
      }
      refreshAll();
    } catch (e: any) {
      toast.error(`Stock push failed — ${getErrorMessage(e, 'error')}`);
    } finally {
      setPushingStock(false);
    }
  };

  const mode = status?.mode;
  const liveSync = status?.live_sync ?? null;
  // An old run ledger's first-pass photo rows are split into photo_warnings
  // by the backend (live_sync.last_run) -- the one reader of that rule.
  const lastRun = liveSync?.last_run ?? null;
  const stockPayload = (stockResult?.payload ?? null) as Record<string, any> | null;
  // The plan's inner keys are store_ids (Pune's is a UUID); the owner reads
  // shop codes. mode.stores is the same store list the writer maps from.
  const shopLabel = (sid: string) =>
    (mode?.stores ?? []).find((s) => s.store_id === sid)?.store_code || sid;
  // A Shopify location that fulfils online orders but maps to NO shop keeps
  // selling whatever number it holds -- IMS never writes it (the phantom
  // location the migration runbook warns about; IMS writes per shop, never a
  // pooled total). The rule is the BACKEND's (shopify_push.is_stray_fulfilling,
  // the same predicate behind the SHOPIFY_LOCATION_UNMAPPED verdict and the
  // deduped task), stamped on every row of the locations read; this page only
  // renders it. It used to be spelled a second time here in TypeScript, and the
  // two spellings already differed: `isActive !== false` reported a location
  // with no isActive field that the backend called fine. Empty when DARK (the
  // locations read is [] then).
  const unmappedFulfilling = locations.filter((l) => l.unmapped_online_fulfilling);
  // ...and the SHOP axis of the same question, likewise the backend's answer
  // (mode.unmapped_stores, built through the writer's inventory._mapped), so the
  // gate chip and the per-shop table below it cannot disagree.
  const unmappedStoreIds = new Set((mode?.unmapped_stores ?? []).map((s) => s.store_id ?? ''));

  return (
    <div className="p-6 max-w-6xl mx-auto">
      {/* Header */}
      <div className="mb-1">
        <Link
          to="/online-store"
          className="inline-flex items-center gap-1 text-xs text-gray-500 hover:text-gray-700 mb-2"
        >
          <ArrowLeft className="w-3.5 h-3.5" /> Online Store
        </Link>
      </div>
      <div className="flex flex-wrap items-start justify-between gap-3 mb-1">
        <h1 className="text-xl font-semibold text-gray-900 flex items-center gap-2">
          <RefreshCw className="w-5 h-5" /> Shopify sync
        </h1>
        <button
          type="button"
          onClick={refreshAll}
          disabled={refreshBusy}
          className="inline-flex items-center gap-1.5 text-sm text-gray-600 hover:bg-gray-100 rounded-lg px-3 py-1.5 disabled:opacity-60"
        >
          <RefreshCw className={'w-4 h-4 ' + (refreshBusy ? 'animate-spin' : '')} /> Refresh
        </button>
      </div>
      <p className="text-sm text-gray-500 mb-4 max-w-3xl">
        IMS is the only writer of products (with their photos), collections and menus to the website
        (bettervision.in). An automatic sync runs on a schedule (unless switched off in IMS settings); the buttons
        here send now. If website writes are switched off on the server, every action is a preview and nothing
        is sent — the banner below says which.
      </p>

      {/* Prominent DARK / LIVE banner (shared component). */}
      <OnlineStoreSyncBanner ref={bannerRef} className="mb-4" />

      {/* ---- Gate posture panel — the three gates + effective mode ---------- */}
      {(loading || postureKnown) && (
      <section className="mb-6 rounded-xl border border-gray-200 bg-white p-4">
        <div className="flex items-center justify-between gap-2 mb-3">
          <h2 className="text-sm font-semibold text-gray-900 flex items-center gap-2">
            <ShieldCheck className="w-4 h-4" /> Push gates
          </h2>
          {loading ? (
            <span className="inline-flex items-center gap-1 text-xs text-gray-400">
              <Loader2 className="w-3.5 h-3.5 animate-spin" /> loading
            </span>
          ) : (
            <span
              className={
                'inline-flex items-center gap-1.5 rounded-full px-3 py-1 text-xs font-bold border ' +
                (isLive
                  ? 'bg-green-100 text-green-800 border-green-300'
                  : 'bg-amber-100 text-amber-900 border-amber-300')
              }
            >
              {isLive ? <Zap className="w-3.5 h-3.5" /> : <ShieldAlert className="w-3.5 h-3.5" />}
              {isLive ? 'LIVE — writes reach the storefront' : 'DRY-RUN — preview only'}
            </span>
          )}
        </div>
        <div className="grid gap-2 sm:grid-cols-3">
          <GateChip
            label="IMS_SHOPIFY_WRITES"
            on={mode?.writes_enabled}
            detail={mode?.writes_enabled ? 'writes enabled' : 'writes off (single-writer kill-switch)'}
          />
          <GateChip
            label="DISPATCH_MODE"
            on={mode?.dispatch_mode ? mode.dispatch_mode === 'live' : null}
            detail={mode?.dispatch_mode ? `mode = "${mode.dispatch_mode}"` : 'unknown'}
          />
          <GateChip
            label="Shopify credentials"
            on={mode?.creds_present}
            detail={mode?.creds_present ? 'shop_url + token set' : 'not configured'}
          />
          {/* THE THIRD DOOR, shown BEFORE the press. The three gates above say
              nothing about it: with no resolvable Online Store publication every
              press honestly withholds and NOTHING goes live, however green the
              other three are. */}
          <GateChip
            label="Online Store channel"
            on={!!mode?.online_store_publication_id}
            detail={
              mode?.online_store_publication_id
                ? `publication ${mode.online_store_publication_source ?? 'resolved'}`
                : 'NOT resolved — presses will publish nothing'
            }
          />
          {/* THE FOURTH DOOR (owner ruling 2026-09-06): every physical shop is
              its own Shopify location. A shop holding listed stock without one
              is named by the stock pass (STORE_UNMAPPED) and its stock stays
              invisible online; the mapped shops are still written. */}
          <GateChip
            label="Stock locations"
            on={
              mode?.stores_total == null
                ? null
                : (mode.stores_mapped ?? 0) === mode.stores_total
            }
            detail={
              mode?.stores_total == null
                ? 'shop list not readable'
                : `${mode.stores_mapped ?? 0} of ${mode.stores_total} shops mapped` +
                  ((mode.unmapped_stores ?? []).length
                    ? ` — not mapped: ${(mode.unmapped_stores ?? [])
                        .map((s) => s.store_code || s.store_name || s.store_id)
                        .join(', ')}`
                    : '')
            }
          />
        </div>
        {(mode?.stores ?? []).length > 0 && (
          <div className="mt-3 overflow-x-auto">
            <table className="min-w-[28rem] text-[11px]">
              <thead>
                <tr className="text-left text-gray-500">
                  <th className="pr-4 py-1 font-medium">Shop</th>
                  <th className="pr-4 py-1 font-medium">Shopify location</th>
                  <th className="pr-4 py-1 font-medium">Sells online</th>
                </tr>
              </thead>
              <tbody>
                {(mode?.stores ?? []).map((s) => {
                  const loc = locations.find((l) => l.id === s.shopify_location_id);
                  // ONE answer to "is this shop mapped?", the WRITER's -- read
                  // off the backend's own unmapped list (_shared builds it
                  // through inventory._mapped) instead of re-deriving it from
                  // the raw gid two lines under the chip that uses it. A
                  // location two shops claim is written for NEITHER of them, so
                  // the raw-gid reading printed those two rows as mapped while
                  // the chip above called them unmapped: two contradictory
                  // answers in one card.
                  const mapped = !unmappedStoreIds.has(s.store_id ?? '');
                  const locLabel = s.shopify_location_name || loc?.name || s.shopify_location_id;
                  const deadReason = locationVerdict.dead.find((d) => d.store_id === s.store_id)?.reason;
                  return (
                    <tr key={s.store_id ?? s.store_code ?? ''} className="border-t border-gray-100">
                      <td className="pr-4 py-1 text-gray-800">{s.store_code || s.store_name || s.store_id}</td>
                      <td className={'pr-4 py-1 ' + (mapped ? 'text-gray-700' : 'text-amber-800')}>
                        {mapped
                          ? locLabel
                          : s.shopify_location_id
                            ? `${locLabel} — claimed by another shop too, so neither is written`
                            : 'not mapped — set it on the Organization page'}
                      </td>
                      <td className="pr-4 py-1 text-gray-700" data-testid={`sells-online-${s.store_id ?? ''}`}>
                        {!mapped
                          ? '—'
                          : !locationVerdict.read
                            ? '— (Shopify location list not read)'
                            : deadReason
                              ? `no (${deadReason} — Shopify admin > Locations)`
                              : 'yes'}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
        {unmappedFulfilling.length > 0 && (
          <p
            className="mt-2 inline-flex items-start gap-1 text-[11px] text-amber-800"
            data-testid="unmapped-fulfilling-locations"
          >
            <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
            <span>
              Fulfils online orders but maps to no shop:{' '}
              {unmappedFulfilling.map((l) => l.name || l.id).join(', ')} — Shopify keeps selling
              from it with whatever number it holds; IMS never writes it. Map it to its shop on
              the Organization page, or untick &quot;Fulfill online orders&quot; on it in Shopify
              admin &gt; Locations.
            </span>
          </p>
        )}
        <div className="mt-3 flex flex-wrap items-center gap-3">
          <label className="inline-flex items-center gap-1.5 text-xs text-gray-700">
            <input
              type="checkbox"
              className="h-3.5 w-3.5"
              checked={previewFirst}
              onChange={(e) => setPreviewFirst(e.target.checked)}
              disabled={pushingStock}
            />
            Preview first
          </label>
          <button
            type="button"
            onClick={pushStock}
            disabled={pushingStock || loading || !canGoLive}
            className={
              'inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium border disabled:opacity-60 ' +
              (isLive && !previewFirst
                ? 'bg-green-600 text-white border-green-600 hover:bg-green-700'
                : 'bg-gray-900 text-white border-gray-900 hover:bg-gray-800')
            }
            title={
              isLive && !previewFirst
                ? "Write each shop's own quantity at its Shopify location (LIVE)"
                : 'Preview the per-shop stock plan (SIMULATED — no Shopify call)'
            }
          >
            {pushingStock ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Package className="w-3.5 h-3.5" />}
            {isLive && !previewFirst ? 'Push stock' : 'Preview stock'}
          </button>
          <span className="text-[11px] text-gray-500">
            Each shop&apos;s own on-hand, per SKU, written at that shop&apos;s Shopify location; 0 is
            written for a shop that has none. A product push, the all-pending press and the
            scheduled sync run this too.
          </span>
        </div>
        {stockResult && (
          <div
            className={'mt-2 text-[11px] ' + (stockResult.ok ? 'text-gray-600' : 'text-amber-800')}
            data-testid="stock-pass-result"
          >
            <p>
              Last stock pass ({stockResult.mode === 'LIVE' ? 'LIVE' : 'preview'}):{' '}
              {fmt(stockPayload?.changed)} of {fmt(stockPayload?.candidates)} listings changed
              {stockResult.mode === 'LIVE'
                ? `, ${fmt(stockPayload?.synced)} written, ${fmt(stockPayload?.failed)} failed`
                : ' (nothing sent)'}
              {stockPayload?.stores_total != null
                ? ` — ${stockPayload.stores_mapped ?? 0} of ${stockPayload.stores_total} shops mapped`
                : ''}
              {stockResult.error ? ` — ${stockResult.error}` : ''}
            </p>
            {Array.isArray(stockPayload?.unmapped_stores) && stockPayload.unmapped_stores.length > 0 && (
              <p className="mt-1 inline-flex items-start gap-1">
                <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
                <span>
                  Not mapped, stock invisible online until mapped:{' '}
                  {/* units === null means the shelf could not be read this pass
                      (round-4 P2/P3) -- say so; "0 unit(s)" is the silent
                      phantom-stock line the backend refuses to print. */}
                  {(stockPayload.unmapped_stores as Array<Record<string, any>>)
                    .map(
                      (s) =>
                        `${s.store_code || s.store_name || s.store_id} (` +
                        (s.units == null ? 'an unknown number of units' : `${s.units} unit(s)`) +
                        ')',
                    )
                    .join(', ')}
                </span>
              </p>
            )}
            {Array.isArray(stockPayload?.unknown_stores) && stockPayload.unknown_stores.length > 0 && (
              <p className="mt-1">
                On-hand unknown this pass (written nowhere, never as 0):{' '}
                {(stockPayload.unknown_stores as string[]).map(shopLabel).join(', ')}
              </p>
            )}
            {Array.isArray(stockPayload?.plan) && stockPayload.plan.length > 0 && (
              <p className="mt-1 text-gray-600">
                {/* LIVE: what Shopify ACCEPTED (the backend replaces the plan with
                    the accepted rows after the write, so a refused location never
                    prints as written). Preview: what a press WOULD send. */}
                {stockResult?.mode === 'LIVE' ? 'Per shop, written to Shopify:' : 'Per shop, planned:'}{' '}
                {Object.entries(
                  (stockPayload.plan as Array<{ quantities?: Record<string, Record<string, number>> }>).reduce<
                    Record<string, number>
                  >((acc, row) => {
                    Object.values(row.quantities ?? {}).forEach((perStore) => {
                      Object.entries(perStore ?? {}).forEach(([store, qty]) => {
                        acc[store] = (acc[store] ?? 0) + (Number(qty) || 0);
                      });
                    });
                    return acc;
                  }, {}),
                )
                  .map(([store, units]) => `${shopLabel(store)}: ${units}`)
                  .join(' · ') || 'no rows'}
                {stockPayload.plan.length >= 50 ? ' (first 50 listings)' : ''}
              </p>
            )}
          </div>
        )}
        {mode?.is_live && !mode?.online_store_publication_id && (
          <p className="mt-3 inline-flex items-start gap-1 text-[11px] text-amber-800">
            <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
            <span>
              No Online Store sales channel is resolved, so a press can create the product but
              cannot make it visible on bettervision.in. Set
              SHOPIFY_ONLINE_STORE_PUBLICATION_ID (or grant the app the read_publications and
              write_publications scopes) before pressing.
            </span>
          </p>
        )}
        {mode?.single_writer_note && (
          <p className="mt-3 text-[11px] text-gray-500">{mode.single_writer_note}</p>
        )}
        {mode?.api_version && (
          <p className="mt-1 text-[11px] text-gray-400">Shopify Admin API {mode.api_version}</p>
        )}
        {status && status.db_connected === false && (
          <p className="mt-2 inline-flex items-center gap-1 text-[11px] text-amber-700">
            <AlertTriangle className="w-3.5 h-3.5" /> Push store unavailable (no DB) — counts show zero.
          </p>
        )}
      </section>
      )}

      {/* ---- Live sync: the scheduled re-push of already-live products ------ */}
      <section className="mb-6 rounded-xl border border-gray-200 bg-white p-4" data-testid="live-sync-card">
        <div className="flex flex-wrap items-start justify-between gap-3 mb-2">
          <div>
            <h2 className="text-sm font-semibold text-gray-900 flex items-center gap-2">
              <RefreshCw className="w-4 h-4" /> Live sync
              <span className="text-[11px] font-normal text-gray-400">
                (edited products already on Shopify — never a first publish)
              </span>
            </h2>
            {liveSync ? (
              <p className="mt-1 text-xs text-gray-600">
                {liveSync.enabled ? (
                  <>
                    Schedule ON — daily at {liveSync.slots.join(', ')} IST. Next run:{' '}
                    <strong>{liveSync.next_slot?.label ?? '—'}</strong>.
                  </>
                ) : (
                  <>Schedule OFF — only the button below syncs.</>
                )}{' '}
                Up to {liveSync.max_products_per_run} products per run.
              </p>
            ) : (
              <p className="mt-1 text-xs text-gray-400">Schedule status unavailable.</p>
            )}
          </div>
          <button
            type="button"
            onClick={syncLiveNow}
            disabled={!canGoLive || syncingLive || loading}
            title={
              !canGoLive
                ? 'Only an Admin or Superadmin can run the sync'
                : isLive
                  ? 'Re-push every edited product already on the live storefront'
                  : 'Website writes are switched off on the server — runs as a preview, nothing is sent'
            }
            className="btn-primary text-sm"
          >
            {syncingLive ? <Loader2 className="w-4 h-4 mr-2 animate-spin" /> : <RefreshCw className="w-4 h-4 mr-2" />}
            {syncingLive ? 'Syncing…' : 'Sync live products now'}
          </button>
        </div>

        {lastRun ? (
          <div className="mt-2 rounded-lg bg-gray-50 p-3 text-xs text-gray-700">
            <p>
              <span className="font-medium">Last run:</span>{' '}
              {lastRun.started_at ? fmtIST(lastRun.started_at) : '—'} · {lastRun.trigger === 'scheduled' ? 'scheduled' : 'manual'}
              {lastRun.actor && lastRun.trigger !== 'scheduled' ? ` by ${lastRun.actor}` : ''} ·{' '}
              {lastRun.mode === 'LIVE' ? 'LIVE' : 'dry-run'}
            </p>
            <p className="mt-1">
              <span className="font-medium">{fmt(lastRun.pushed_ok)}</span> updated ·{' '}
              {(lastRun.first_published ?? 0) > 0 && (
                <>
                  {fmt(lastRun.first_published)} {lastRun.mode === 'LIVE' ? 'first published' : 'would be first published'} ·{' '}
                </>
              )}
              <span className={(lastRun.failed ?? 0) > 0 ? 'font-medium text-red-700' : 'font-medium'}>
                {fmt(lastRun.failed)}
              </span>{' '}
              failed · <span className="font-medium">{fmt(lastRun.awaiting_first_publish)}</span> awaiting first publish
              {(lastRun.first_publish_not_checked ?? 0) > 0 && <> ({fmt(lastRun.first_publish_not_checked)} not yet checked this run)</>}
              {(lastRun.refused_no_photo ?? 0) > 0 && <> · {fmt(lastRun.refused_no_photo)} refused (no photo)</>}
              {(lastRun.publish_withheld ?? 0) > 0 && <> · {fmt(lastRun.publish_withheld)} withheld</>}
              {(lastRun.price_not_synced ?? 0) > 0 && <> · {fmt(lastRun.price_not_synced)} at the OLD price</>}
              {(lastRun.photos_not_synced ?? 0) > 0 && (
                <> · <span className="text-amber-700">{fmt(lastRun.photos_not_synced)} photos still attaching</span></>
              )}
              {(lastRun.photos_failed ?? 0) > 0 && <span className="text-red-700"> · {fmt(lastRun.photos_failed)} with photos FAILED</span>}
              {lastRun.limit_reached && <> · stopped at the {lastRun.limit ?? '?'}-product cap</>}
            </p>
            {(lastRun.photo_warnings?.length ?? 0) > 0 && (
              <ul className="mt-2 space-y-1 text-amber-700" aria-label="Live sync photo warnings">
                {lastRun.photo_warnings!.map((warning, i) => (
                  <li key={warning.product_id ?? i}>
                    <span className="font-medium">{warning.sku || warning.product_id || '?'}</span>
                    {' · PHOTOS_NOT_SYNCED · '}
                    {warning.error || 'photos still attaching — will finish on the next sync'}
                  </li>
                ))}
              </ul>
            )}
            {lastRun.stock && <StockPassLine stock={lastRun.stock} testId="live-sync-stock-line" />}
            {(lastRun.variant_warnings?.length ?? 0) > 0 && (
              <ul className="mt-2 space-y-1 text-amber-700" aria-label="Live sync variant warnings">
                {lastRun.variant_warnings!.map((warning, i) => (
                  <li key={`${warning.sku}-${i}`}>
                    {warning.error || `${warning.sku || '?'} left off website page: ${warning.reason || 'incomplete options'}`}
                    {lastRun.mode === 'LIVE'
                      ? ' — complete variants were sent; filling it in queues the page again.'
                      : ' — dry run: complete variants would be sent.'}
                  </li>
                ))}
              </ul>
            )}
            {(lastRun.failures?.length ?? 0) > 0 && (() => {
              // Hundreds of identical "no photo" refusals collapse into ONE
              // count line with the SKUs behind a native expander.
              const noPhoto = lastRun.failures!.filter(f => f.reason === 'no_photo');
              const rest = lastRun.failures!.filter(f => f.reason !== 'no_photo');
              return (
                <ul className="mt-2 space-y-1" aria-label="Live sync failures">
                  {noPhoto.length > 0 && (
                    <li className="text-red-700" data-testid="live-sync-no-photo">
                      <details>
                        <summary className="cursor-pointer">
                          <span className="font-medium">{fmt(noPhoto.length)}</span> refused: no photograph (add a photo; they stay queued)
                        </summary>
                        <p className="mt-1 ml-4 text-gray-600 break-words">
                          {noPhoto.map(f => f.sku || f.product_id || '?').join(', ')}
                        </p>
                      </details>
                    </li>
                  )}
                  {rest.map((f, i) => (
                    <li key={f.product_id ?? i} className="flex flex-wrap items-baseline gap-x-2 text-red-700">
                      <XCircle className="w-3.5 h-3.5 shrink-0 self-center" />
                      <span className="font-medium">{f.sku || f.product_id || '?'}</span>
                      {f.name && <span className="text-gray-600">{f.name}</span>}
                      {f.code && <code className="rounded bg-red-50 px-1 text-[11px]">{f.code}</code>}
                      <span>{f.error || f.reason || 'failed'}</span>
                    </li>
                  ))}
                </ul>
              );
            })()}
          </div>
        ) : (
          <p className="mt-2 text-xs text-gray-400">No live sync has run yet.</p>
        )}
        <p className="mt-2 text-[11px] text-gray-400">
          Configured in{' '}
          {hasRole(['SUPERADMIN']) ? (
            <Link to="/settings/shopify-live-sync" className="text-blue-700 hover:underline">
              Settings &gt; Shopify live sync
            </Link>
          ) : (
            <>Settings &gt; Shopify live sync (Superadmin)</>
          )}
          .
        </p>
      </section>

      {/* ---- Per-entity counts + DRY-RUN buttons --------------------------- */}
      <section className="mb-6">
        <h2 className="text-sm font-semibold text-gray-900 mb-3 flex items-center gap-2">
          <Play className="w-4 h-4" /> Send each part
          <span className="text-[11px] font-normal text-gray-400">
            {isLive ? '(sends to bettervision.in now)' : postureKnown ? '(preview only — website writes are switched off on the server)' : ''}
          </span>
        </h2>
        <div className="grid gap-4 sm:grid-cols-2">
          {ENTITIES.map((ent) => {
            const EntIcon = ent.icon;
            const { pushed, pending, pendingUnknown, unavailable, total, totalLabel } = countsFor(status, ent.key);
            const sweep = sweeps[ent.key];
            const busy = running === ent.key;
            return (
              <div key={ent.key} className="rounded-xl border border-gray-200 bg-white p-4 flex flex-col">
                <div className="flex items-start justify-between gap-2 mb-2">
                  <div className="flex items-center gap-2">
                    <span className="inline-flex items-center justify-center w-8 h-8 rounded-lg bg-bv-red-50 text-bv-red-600">
                      <EntIcon className="w-4 h-4" />
                    </span>
                    <h3 className="text-sm font-semibold text-gray-900">{ent.label}</h3>
                  </div>
                  <button
                    type="button"
                    onClick={() => runEntity(ent)}
                    disabled={busy || loading}
                    className={
                      'inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium border disabled:opacity-60 ' +
                      (isLive
                        ? 'bg-green-600 text-white border-green-600 hover:bg-green-700'
                        : 'bg-gray-900 text-white border-gray-900 hover:bg-gray-800')
                    }
                    title={isLive ? 'Push pending (LIVE — writes to Shopify)' : 'Dry-run pending (SIMULATED — no Shopify call)'}
                  >
                    {busy ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Play className="w-3.5 h-3.5" />}
                    {isLive ? 'Push' : 'Dry-run'}
                  </button>
                </div>
                {ent.optIn ? (
                  <>
                    <p className="text-[11px] leading-relaxed text-gray-500">{ent.note}</p>
                    {busy && resyncProgress && (
                      <p className="mt-1.5 inline-flex items-center gap-1.5 text-[11px] font-medium text-gray-700">
                        <Loader2 className="w-3 h-3 animate-spin" />
                        Resyncing… {fmt(resyncProgress.done)}
                        {resyncProgress.total !== null ? ` of ${fmt(resyncProgress.total)}` : ''} mapped products
                      </p>
                    )}
                  </>
                ) : unavailable ? (
                  <p className="text-xs text-gray-600" role="status" data-testid={`${ent.key}-counts-unavailable`}>
                    Counts not available right now.{' '}
                    <button type="button" onClick={() => loadStatus()} className="font-medium underline">
                      Retry
                    </button>
                  </p>
                ) : (
                  <div className="flex items-center gap-4 text-xs text-gray-600">
                    <span>
                      <span className="text-sm font-semibold text-gray-900">{fmt(total)}</span> {totalLabel}
                    </span>
                    <span>
                      <span className="text-sm font-semibold text-green-700">{fmt(pushed)}</span> {ent.pushedLabel}
                    </span>
                    {pendingUnknown ? (
                      <span data-testid={`${ent.key}-pending-unavailable`}>
                        {ent.pendingLabel}: not available right now.{' '}
                        <button type="button" onClick={() => loadStatus()} className="font-medium underline">
                          Retry
                        </button>
                      </span>
                    ) : (
                      <span>
                        <span className="text-sm font-semibold text-amber-700">{fmt(pending)}</span> {ent.pendingLabel}
                      </span>
                    )}
                  </div>
                )}
                {ent.key === 'menus' && <GeneratedMenuLine menus={status?.generated_menus ?? null} />}
                {/* Publish counter (owner 2026-10-23): text only -- the caps
                    are the backend's (FIRST_PUBLISH_CAP_PER_SYNC 100,
                    PRODUCT_BATCH_CAP 25), unchanged. */}
                {ent.key === 'products' && pending > 0 && (
                  <p className="mt-1.5 text-[11px] text-gray-600" data-testid="publish-counter">
                    {fmt(pending)} waiting - the next scheduled sync (01:00/09:00 IST) publishes up to 100;
                    each press of Push all publishes up to 25.
                  </p>
                )}

                {/* Last sweep result (the returned plan / outcome). */}
                {sweep && (
                  <div className="mt-3 rounded-lg border border-gray-100 bg-gray-50 p-2.5">
                    <div className="flex flex-wrap items-center gap-1.5 text-[11px] font-semibold text-gray-700">
                      {sweep.mode?.mode === 'LIVE' ? (
                        <span className="inline-flex items-center gap-1 text-green-700">
                          <Zap className="w-3 h-3" /> LIVE result
                        </span>
                      ) : (
                        <span className="inline-flex items-center gap-1 text-gray-600">
                          <ShieldAlert className="w-3 h-3" /> dry-run plan (SIMULATED)
                        </span>
                      )}
                      <span className="text-gray-400">· {sweep.pushed_count ?? 0} processed</span>
                      {/* Honest breakdown: no-ops are NOT successes (OS-017). */}
                      {(() => {
                        const noop = Number((sweep.summary?.[ent.token]?.noop ?? 0) as number);
                        return noop > 0 ? (
                          <span
                            className="inline-flex items-center gap-1 text-gray-500"
                            title="Nothing was sent for these — their variants have no Shopify mapping (gid) yet, or no usable price"
                          >
                            <MinusCircle className="w-3 h-3" /> {fmt(noop)} no-op (not pushed)
                          </span>
                        ) : null;
                      })()}
                      {/* THE REFUSALS AND THE WITHHOLDINGS. The backend counts
                          them honestly; a screen that renders only the successes
                          turns that honesty back into "35 processed" over 25 that
                          went and 10 that never did. */}
                      {(() => {
                        const refused = Number(
                          (sweep.summary?.[ent.token]?.refused_no_photo ?? 0) as number,
                        );
                        return refused > 0 ? (
                          <span
                            className="inline-flex items-center gap-1 text-amber-700"
                            title="Refused: these products have no photograph. A listing with an empty grey box is never published — add a photo and press again."
                          >
                            · {fmt(refused)} refused (no photograph)
                          </span>
                        ) : null;
                      })()}
                      {(() => {
                        const withheld = Number(
                          (sweep.summary?.[ent.token]?.publish_withheld ?? 0) as number,
                        );
                        return withheld > 0 ? (
                          <span
                            className="inline-flex items-center gap-1 text-red-700"
                            title="These reached Shopify but were NOT made visible (no Online Store channel, the photograph did not attach, or the price could not be proved). They are still queued — fix the cause and press again."
                          >
                            <AlertTriangle className="w-3 h-3" /> {fmt(withheld)} NOT made visible
                          </span>
                        ) : null;
                      })()}
                      {(() => {
                        const variantsHeld = Number(sweep.summary?.[ent.token]?.variants_held ?? 0);
                        return variantsHeld > 0 ? (
                          <span className="inline-flex items-center gap-1 text-amber-700">
                            <AlertTriangle className="w-3 h-3" /> {fmt(variantsHeld)} colours/sizes left
                            off (incomplete options)
                          </span>
                        ) : null;
                      })()}
                      {(() => {
                        const catalogueHeld = Number(sweep.summary?.[ent.token]?.catalogue_held ?? 0);
                        return catalogueHeld > 0 ? (
                          <span
                            className="inline-flex items-center gap-1 text-amber-700"
                            title="Live on the website, but a colour or size was held back for a catalogue reason (no price, looks the same as another). The product line names it; fix it in the catalogue and press again."
                          >
                            <AlertTriangle className="w-3 h-3" /> {fmt(catalogueHeld)} with a colour/size held
                            back
                          </span>
                        ) : null;
                      })()}
                      {(() => {
                        const oldPrice = Number(
                          (sweep.summary?.[ent.token]?.price_not_synced ?? 0) as number,
                        );
                        return oldPrice > 0 ? (
                          <span
                            className="inline-flex items-center gap-1 text-red-700"
                            title="Live on the website at the OLD price: the price change did not reach Shopify. They are still queued - press again, or the next scheduled sync retries them."
                          >
                            <AlertTriangle className="w-3 h-3" /> {fmt(oldPrice)} at the OLD price
                          </span>
                        ) : null;
                      })()}
                      {(() => {
                        const oldPhotos = Number(
                          (sweep.summary?.[ent.token]?.photos_not_synced ?? 0) as number,
                        );
                        return oldPhotos > 0 ? (
                          <span
                            className="inline-flex items-center gap-1 text-amber-700"
                            title="Photos still attaching — will finish on the next sync."
                          >
                            <AlertTriangle className="w-3 h-3" /> {fmt(oldPhotos)} photos still attaching
                          </span>
                        ) : null;
                      })()}
                      {(() => {
                        const photosFailed = Number(
                          (sweep.summary?.[ent.token]?.photos_failed ?? 0) as number,
                        );
                        return photosFailed > 0 ? (
                          <span
                            className="inline-flex items-center gap-1 text-red-700"
                            title="Live on the website, but Shopify refused the photos or they did not finish over several runs. Check the photographs; the product line says why."
                          >
                            <AlertTriangle className="w-3 h-3" /> {fmt(photosFailed)} with photos FAILED
                          </span>
                        ) : null;
                      })()}
                      {(() => {
                        const noStock = Number(
                          (sweep.summary?.[ent.token]?.stock_not_written ?? 0) as number,
                        );
                        return noStock > 0 ? (
                          <span
                            className="inline-flex items-center gap-1 text-red-700"
                            title="Live on the website with NO quantity written: the stock pass reached no location (no shop mapped, or two SKUs on one inventory item). The listing shows SOLD OUT until it is fixed and pressed again - the lines on the stock card say which."
                          >
                            <AlertTriangle className="w-3 h-3" /> {fmt(noStock)} live with NO stock
                            written
                          </span>
                        ) : null;
                      })()}
                      {(() => {
                        const stockWarn = Number(
                          (sweep.summary?.[ent.token]?.stock_warning ?? 0) as number,
                        );
                        return stockWarn > 0 ? (
                          <span
                            className="inline-flex items-center gap-1 text-amber-700"
                            title="Live, and the mapped shops' quantities WERE written - beside a warning the stock pass raised (a Shopify location that maps to no shop, one shop whose stock could not be read, a size the website still shows a number for). The stock line below says which."
                          >
                            <AlertTriangle className="w-3 h-3" /> {fmt(stockWarn)} live with a stock
                            warning
                          </span>
                        ) : null;
                      })()}
                      {(() => {
                        const held = Number(
                          (sweep.summary?.[ent.token]?.taken_down_skipped ?? 0) as number,
                        );
                        return held > 0 ? (
                          <span
                            className="inline-flex items-center gap-1 text-gray-500"
                            title="Taken off the website by hand. A bulk sweep never puts one back — open the product and press Send to website when it is ready."
                          >
                            · {fmt(held)} skipped (taken down)
                          </span>
                        ) : null;
                      })()}
                      {(() => {
                        const archived = Number(
                          (sweep.summary?.[ent.token]?.archived_not_listed ?? 0) as number,
                        );
                        return archived > 0 ? (
                          <span
                            className="inline-flex items-center gap-1 text-gray-500"
                            title="Retired products: the update reached Shopify, but an archived product is not on the storefront — nobody can find it."
                          >
                            · {fmt(archived)} archived (not listed)
                          </span>
                        ) : null;
                      })()}
                      {(() => {
                        const left = Number(
                          (sweep.summary?.[ent.token]?.archived_skipped ?? 0) as number,
                        );
                        return left > 0 ? (
                          <span
                            className="inline-flex items-center gap-1 text-gray-500"
                            title="Archived and never on the website: a sweep leaves them out. Restore one and edit it (or press Send to website) to list it."
                          >
                            · {fmt(left)} archived (left the queue)
                          </span>
                        ) : null;
                      })()}
                      {/* Products the sweep excluded (from summary.products): push-locked,
                          or a brand Brand Master keeps off the website. */}
                      {(() => {
                        const blocked = Number(
                          (sweep.summary?.[ent.token]?.blocked_skipped ?? 0) as number,
                        );
                        return blocked > 0 ? (
                          <span
                            className="inline-flex items-center gap-1 text-amber-700"
                            title="Skipped by this sweep: push-locked, or the brand is not for the website (Settings > Brand Master). They go out once the brand is ticked."
                          >
                            · {fmt(blocked)} blocked (skipped)
                          </span>
                        ) : null;
                      })()}
                    </div>
                    {/* THE SWEEP'S OWN STOCK PASS (products only): its verdict is
                        over EVERY listing, so a stray SKU or an unknown shop on an
                        UNCHANGED listing shows up here and in no product row. */}
                    {sweep.stock && (
                      <StockPassLine
                        stock={{
                          ok: sweep.stock.ok,
                          code: sweep.stock.code,
                          error: sweep.stock.error,
                          changed: sweep.stock.payload?.changed,
                          synced: sweep.stock.payload?.synced,
                          failed: sweep.stock.payload?.failed,
                        }}
                        testId="sweep-stock-line"
                      />
                    )}
                    {/* OS-046: a capped sweep must not read as complete. */}
                    {sweep.limit_reached && (
                      <p className="mt-1 inline-flex items-center gap-1 text-[11px] text-amber-700">
                        <AlertTriangle className="w-3 h-3" />{' '}
                        {Number(sweep.pushed_count ?? 0) > 0
                          ? 'Stopped at the safety cap — run again to continue.'
                          : 'Stopped at the safety cap, but NOTHING went live this press — the lines above say why. Press again to try the products behind these.'}
                      </p>
                    )}
                    {Array.isArray(sweep.results) && sweep.results.length > 0 ? (
                      <ul className="mt-1.5 space-y-1 max-h-40 overflow-auto">
                        {sweep.results.slice(0, 12).map((r, i) => (
                          <li
                            key={(r.target_id ?? '') + i}
                            className="text-[11px] text-gray-600 flex items-center gap-1"
                          >
                            {/* ONE rule for "did this press do all it was pressed
                                for?" -- pushToastLevel, the same one the drawer
                                press uses. `r.ok` alone painted a green tick
                                beside a listing that published with its stock
                                written nowhere. */}
                            {pushToastLevel(r) === 'success' ? (
                              <CheckCircle2 className="w-3 h-3 text-green-600 shrink-0" />
                            ) : (
                              <XCircle className={`w-3 h-3 shrink-0 ${pushToastLevel(r) === 'error' ? 'text-red-700' : 'text-amber-600'}`} />
                            )}
                            <span className="truncate">{formatPushResult(r.entity + ' ' + (r.target_id ?? ''), r)}</span>
                          </li>
                        ))}
                        {sweep.results.length > 12 && (
                          <li className="text-[11px] text-gray-400">
                            +{sweep.results.length - 12} more…
                          </li>
                        )}
                      </ul>
                    ) : (
                      <p className="mt-1 text-[11px] text-gray-500">
                        Nothing pending to push for {ent.label.toLowerCase()}.
                      </p>
                    )}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      </section>

      {/* ---- Read-only diagnostics tiles (SUPERADMIN; fail-soft) ----------- */}
      <section className="mb-6">
        <h2 className="text-sm font-semibold text-gray-900 mb-3 flex items-center gap-2">
          <Activity className="w-4 h-4" /> Sync diagnostics
          <span className="text-[11px] font-normal text-gray-400">(read-only)</span>
        </h2>
        <div className="grid gap-4 sm:grid-cols-3">
          {/* Sync health */}
          <DiagTile title="Sync health" loading={diagLoading.health} unavailable={health?.unavailable}>
            <DiagRow
              label="Last sync (orders/stock)"
              value={health?.last_successful_shopify_sync_at ? new Date(health.last_successful_shopify_sync_at).toLocaleString('en-IN') : '—'}
            />
            <DiagRow
              label="Last LIVE catalog push"
              value={
                health?.catalog_push?.last_pushed_at
                  ? new Date(health.catalog_push.last_pushed_at).toLocaleString('en-IN')
                  : '—'
              }
            />
            <DiagRow
              label="Catalog mapped to Shopify"
              value={health?.online_configured ? 'yes' : 'no'}
              warn={health ? !health.online_configured : false}
            />
            <DiagRow
              label="Oversell misses"
              value={health?.stock_miss?.checked ? fmt(health.stock_miss.unresolved) : '—'}
              warn={!!health?.stock_miss?.unresolved}
            />
            <DiagRow
              label="Failed webhooks"
              value={health?.webhooks?.checked ? fmt(health.webhooks.failed) : '—'}
              warn={!!health?.webhooks?.failed}
            />
          </DiagTile>

          {/* Parity */}
          <DiagTile title="Parity (IMS vs Shopify)" loading={diagLoading.parity} unavailable={parity?.unavailable}>
            {parity?.parity?.colours_sizes?.checked ? (
              <>
                <p className="text-sm font-semibold text-gray-900">
                  {fmt(parity.parity.colours_sizes.online)} of {fmt(parity.parity.colours_sizes.total)} colours/sizes online
                  {' '}({fmt(parity.parity.colours_sizes.website_pages)} website pages)
                </p>
                <p className="mt-1 text-[11px] text-gray-500">Matched by SKU to a Shopify variant. Stock and storefront visibility are checked separately.</p>
                {!!parity.parity.colours_sizes.missing && (
                  <details className="mt-2 text-[11px]">
                    <summary className="cursor-pointer text-amber-700">{fmt(parity.parity.colours_sizes.missing)} colours/sizes not online</summary>
                    <ul className="mt-1 max-h-60 overflow-y-auto space-y-1">
                      {parity.parity.colours_sizes.missing_items?.map((item, i) => (
                        <li key={`${item.sku || item.product_id}-${i}`} className="text-gray-700 break-words">
                          <span className="font-medium">{item.sku || item.product_id || 'Missing SKU'}</span>: {item.reason || 'Reason unavailable'}
                        </li>
                      ))}
                    </ul>
                  </details>
                )}
              </>
            ) : (
              <p className="text-[11px] text-gray-500">{parity?.parity?.colours_sizes?.reason || 'Colour/size parity unavailable.'}</p>
            )}
            {/* Variant rows, collections and images; product pages are the headline's "website pages". */}
            {rawCounts.length > 0 && (
              <details className="mt-2 text-[11px]">
                <summary className="cursor-pointer text-gray-500">Raw counts (pushed / total)</summary>
                {rawCounts.map(([name, c]) => (
                  <DiagRow key={name} label={name.replace(/_/g, ' ')} value={`${fmt(c?.pushed)} / ${fmt(c?.total)}`} />
                ))}
              </details>
            )}
            {parity?.uploads_audit?.checked && (
              <DiagRow
                label="Local /uploads/ images"
                value={fmt(parity.uploads_audit.local_url_count)}
                warn={!!parity.uploads_audit.local_url_count}
              />
            )}
          </DiagTile>

          {/* Drift */}
          <DiagTile title="Content drift" loading={diagLoading.drift} unavailable={drift?.unavailable}>
            {drift?.checked ? (
              <>
                <DiagRow
                  label="Compared (newest pushed)"
                  value={`${fmt(drift.counts?.scanned)} of ${fmt(drift.counts?.candidates ?? drift.counts?.scanned)} pages`}
                />
                <DiagRow label="Products with differences" value={fmt(drift.counts?.drifted)} warn={!!drift.counts?.drifted} />
                <p className="mt-1 text-[11px] text-gray-500">IMS-owned product fields only; collections are not compared. Pending IMS edits can also differ; timestamps alone do not trigger an alarm.</p>
                {!!drift.counts?.unknown && <DiagRow label="Could not compare" value={fmt(drift.counts.unknown)} warn />}
                {Array.isArray(drift.unknown) && drift.unknown.length > 0 && (
                  <details className="mt-1 text-[11px]">
                    <summary className="cursor-pointer text-amber-700">Why not compared</summary>
                    <ul className="mt-1 max-h-60 overflow-y-auto space-y-0.5">
                      {drift.unknown.map((u, i) => (
                        <li key={(u.gid ?? '') + i} className="text-gray-700 break-words">
                          <span className="font-medium">{u.sku || u.gid}</span>: {u.reason || 'Reason unavailable'}
                        </li>
                      ))}
                    </ul>
                  </details>
                )}
                {Array.isArray(drift.drifted) && drift.drifted.length > 0 && (
                  <ul className="mt-1 space-y-0.5">
                    {drift.drifted.map((d, i) => (
                      <li key={(d.gid ?? '') + i} className="text-[11px] text-amber-700 break-words">
                        {d.sku || d.gid}: {d.fields?.join(', ') || 'Fields unavailable'}
                      </li>
                    ))}
                  </ul>
                )}
              </>
            ) : (
              <p className="text-[11px] text-gray-500">
                {drift?.reason || 'Drift check skipped (needs Shopify credentials).'}
              </p>
            )}
          </DiagTile>
        </div>
      </section>

      {/* ---- Push history (read-only ONLINE_STORE_PUSH audit ledger) ------- */}
      <section className="mb-6 rounded-xl border border-gray-200 bg-white p-4">
        <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
          <h2 className="text-sm font-semibold text-gray-900 flex items-center gap-2">
            <HistoryIcon className="w-4 h-4" /> Push history
            <span className="text-[11px] font-normal text-gray-400">
              (read-only — every push attempt, LIVE or dry-run, from the audit ledger)
            </span>
          </h2>
          <div className="inline-flex rounded-lg border border-gray-200 overflow-hidden">
            {(
              [
                { key: 'all', label: 'All' },
                { key: 'live', label: 'LIVE only' },
                { key: 'failed', label: 'Failures' },
              ] as const
            ).map((f) => (
              <button
                key={f.key}
                type="button"
                onClick={() => {
                  setHistoryFilter(f.key);
                  void loadHistory(f.key);
                }}
                className={
                  'px-3 py-1 text-xs font-medium ' +
                  (historyFilter === f.key
                    ? 'bg-gray-900 text-white'
                    : 'bg-white text-gray-600 hover:bg-gray-50')
                }
              >
                {f.label}
              </button>
            ))}
          </div>
        </div>
        {historyLoading ? (
          <div className="flex items-center gap-1.5 text-[11px] text-gray-400">
            <Loader2 className="w-3.5 h-3.5 animate-spin" /> loading history…
          </div>
        ) : !history || !history.available ? (
          <p className="text-[11px] text-gray-400">
            {history?.failure === 'forbidden'
              ? 'Push history is visible to ADMIN and SUPERADMIN only.'
              : 'Push history unavailable (endpoint not served by this deploy, or the audit store is unreachable).'}
          </p>
        ) : history.entries.length === 0 ? (
          <p className="text-[11px] text-gray-500">
            {historyFilter === 'failed'
              ? 'No failed pushes recorded.'
              : historyFilter === 'live'
                ? 'No LIVE pushes recorded yet.'
                : 'No pushes recorded yet.'}
          </p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-[11px]">
              <thead>
                <tr className="text-left text-[10px] uppercase tracking-wide text-gray-400 border-b border-gray-100">
                  <th className="py-1.5 pr-3 font-medium">When</th>
                  <th className="py-1.5 pr-3 font-medium">Mode</th>
                  <th className="py-1.5 pr-3 font-medium">Entity</th>
                  <th className="py-1.5 pr-3 font-medium">Target</th>
                  <th className="py-1.5 pr-3 font-medium">Action</th>
                  <th className="py-1.5 pr-3 font-medium">By</th>
                  <th className="py-1.5 font-medium">Result</th>
                </tr>
              </thead>
              <tbody>
                {history.entries.map((h, i) => (
                  <tr key={(h.target_id ?? '') + i} className="border-b border-gray-50 last:border-0">
                    <td className="py-1.5 pr-3 whitespace-nowrap text-gray-600">
                      {h.timestamp ? new Date(h.timestamp).toLocaleString('en-IN') : '—'}
                    </td>
                    <td className="py-1.5 pr-3">
                      {h.mode === 'LIVE' ? (
                        <span className="inline-flex items-center gap-0.5 rounded-full bg-green-100 text-green-800 border border-green-200 px-1.5 py-0.5 font-semibold">
                          <Zap className="w-2.5 h-2.5" /> LIVE
                        </span>
                      ) : (
                        <span className="inline-flex items-center rounded-full bg-gray-100 text-gray-600 border border-gray-200 px-1.5 py-0.5 font-medium">
                          {h.mode || 'SIMULATED'}
                        </span>
                      )}
                    </td>
                    <td className="py-1.5 pr-3 text-gray-700">{h.entity || '—'}</td>
                    <td className="py-1.5 pr-3 max-w-[220px]">
                      <span className="block truncate text-gray-900" title={h.target_id ?? undefined}>
                        {h.name || h.sku || h.target_id || '—'}
                      </span>
                      {(h.name || h.sku) && h.sku && h.name && (
                        <span className="block truncate text-gray-400">{h.sku}</span>
                      )}
                    </td>
                    <td className="py-1.5 pr-3 text-gray-600">{h.push_action || '—'}</td>
                    <td className="py-1.5 pr-3 text-gray-600 whitespace-nowrap">
                      {h.user_name || h.user_id || '—'}
                    </td>
                    <td className="py-1.5">
                      {/* ok + a code (PRICE_NOT_SYNCED: live at the OLD price) is
                          not a clean ok -- it renders like a failure, with the
                          message and the code, never a green tick. */}
                      {h.ok && !h.code ? (
                        <span className="inline-flex items-center gap-1 text-green-700">
                          <CheckCircle2 className="w-3 h-3" /> ok
                        </span>
                      ) : (
                        <span
                          className="inline-flex items-center gap-1 text-amber-700 max-w-[260px]"
                          title={h.error || h.reason || undefined}
                        >
                          <XCircle className="w-3 h-3 shrink-0" />
                          <span className="truncate">
                            {h.error || h.reason || 'failed'}
                            {h.code ? ` [${h.code}]` : ''}
                          </span>
                        </span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* ---- Go live (owner-armed cutover) --------------------------------- */}
      <section className="rounded-xl border border-gray-200 bg-white p-4">
        <h2 className="text-sm font-semibold text-gray-900 mb-2 flex items-center gap-2">
          <Rocket className="w-4 h-4" /> Storefront cutover
        </h2>
        <div className="rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 mb-3">
          <p className="text-xs text-amber-900 font-medium flex items-center gap-1.5">
            <ShieldAlert className="w-3.5 h-3.5" />
            This sends everything waiting to the live website at once.
          </p>
          <p className="mt-1 text-[11px] text-amber-800">
            It works only while website writes are switched on on the server (IMS_SHOPIFY_WRITES=1,
            DISPATCH_MODE=live, Shopify credentials set); it never switches them on from here. While they are
            off this button is disabled.
          </p>
        </div>
        <button
          type="button"
          onClick={goLive}
          disabled={!isLive || !canGoLive || goingLive || loading}
          className={
            'inline-flex items-center gap-2 rounded-lg px-4 py-2 text-sm font-semibold border disabled:cursor-not-allowed ' +
            (isLive && canGoLive
              ? 'bg-green-600 text-white border-green-600 hover:bg-green-700'
              : 'bg-gray-100 text-gray-400 border-gray-200')
          }
          title={
            !canGoLive
              ? 'Requires ADMIN or SUPERADMIN'
              : !postureKnown
                ? 'Push status could not be read'
                : !isLive
                ? 'Disabled — website writes are switched off on the server'
                : 'Push all pending objects to the live storefront'
          }
        >
          {goingLive ? <Loader2 className="w-4 h-4 animate-spin" /> : <Rocket className="w-4 h-4" />}
          {isLive ? 'Push all pending to live storefront' : postureKnown ? 'Push all pending (website writes are off)' : 'Push all pending'}
        </button>
        {!canGoLive && (
          <p className="mt-2 text-[11px] text-gray-500">
            You need the ADMIN or SUPERADMIN role to run the cutover push.
          </p>
        )}
      </section>
    </div>
  );
}

// ----------------------------------------------------------------------------
// Small read-only diagnostic tile + row primitives.
// ----------------------------------------------------------------------------
function DiagTile({
  title,
  loading,
  unavailable,
  children,
}: {
  title: string;
  loading?: boolean;
  unavailable?: boolean;
  children: React.ReactNode;
}) {
  return (
    <div className="rounded-xl border border-gray-200 bg-white p-4">
      <h3 className="text-xs font-semibold text-gray-700 mb-2">{title}</h3>
      {loading ? (
        <div className="flex items-center gap-1.5 text-[11px] text-gray-400">
          <Loader2 className="w-3.5 h-3.5 animate-spin" /> loading…
        </div>
      ) : unavailable ? (
        <p className="text-[11px] text-gray-400">Unavailable (needs SUPERADMIN, or not deployed).</p>
      ) : (
        <div className="space-y-1">{children}</div>
      )}
    </div>
  );
}

/** ONE rendering of a stock pass verdict -- the scheduled run's and the
 *  products press's own (they used to be one and none). */
function StockPassLine({
  stock,
  testId,
}: {
  stock: {
    ok?: boolean | null;
    changed?: number | null;
    synced?: number | null;
    failed?: number | null;
    code?: string | null;
    error?: string | null;
  };
  testId: string;
}) {
  return (
    <p className={'mt-1 text-[11px] ' + (stock.ok === false ? 'text-amber-800' : 'text-gray-700')} data-testid={testId}>
      <span className="font-medium">Stock pass:</span> {stock.ok === false ? 'NOT ok' : 'ok'} ·{' '}
      {fmt(stock.changed)} changed · {fmt(stock.synced)} written · {fmt(stock.failed)} failed
      {stock.code && (
        <>
          {' '}
          · <code className="rounded bg-amber-50 px-1 text-[11px]">{stock.code}</code>
        </>
      )}
      {stock.error && <> · {stock.error}</>}
    </p>
  );
}

function DiagRow({ label, value, warn }: { label: string; value: string; warn?: boolean }) {
  return (
    <div className="flex items-center justify-between gap-2 text-[11px]">
      <span className="text-gray-500 capitalize">{label}</span>
      <span className={'font-medium ' + (warn ? 'text-amber-700' : 'text-gray-900')}>{value}</span>
    </div>
  );
}
