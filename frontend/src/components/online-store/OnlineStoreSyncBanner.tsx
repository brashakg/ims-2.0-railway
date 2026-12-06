// ============================================================================
// IMS 2.0 - Online Store - shared Shopify-sync (publish) banner  (BVI Phase 5)
// ============================================================================
// A prominent, unmistakable banner that states the CURRENT Shopify push posture
// so nobody ever thinks a dry-run went live. It reads GET /online-store/push/status
// (pushApi.getStatus, fail-soft) and renders one of FOUR states:
//
//   DARK (default / not live)  -> a neutral amber banner: "Shopify writes are OFF
//                                 — preview / dry-run only". Lists exactly WHY
//                                 (the three gate components) so the owner can see
//                                 what to flip at the Phase-6 cutover.
//   LIVE (all three gates on)  -> a connected green banner: pushes write to the
//                                 live storefront.
//   NO PERMISSION (403 read)   -> a neutral gray banner: the viewer's role can't
//                                 see the posture. NEVER rendered as "writes OFF"
//                                 — pushes may be LIVE under admin control (OS-018).
//   READ FAILED (500/network)  -> "Couldn't check" + Retry — never a fake DARK.
//
// Reused on every Online Store screen that exposes a Publish control (Collections,
// Mega-menu, Design queue) AND on the module shell. It re-fetches on mount and
// exposes an imperative `refresh()` via ref so a page can refresh the counts /
// posture right after a publish. Light theme only.

import {
  forwardRef,
  useCallback,
  useEffect,
  useImperativeHandle,
  useState,
} from 'react';
import { Loader2, ShieldAlert, Zap, RefreshCw, EyeOff, AlertTriangle } from 'lucide-react';
import { pushApi, type PushStatus, type PushResult } from '../../services/api/onlineStore';

export interface OnlineStoreSyncBannerHandle {
  /** Re-fetch the push posture (call after a publish to refresh the counts). */
  refresh: () => void;
}

interface Props {
  /** Tighten the vertical rhythm when embedded above a dense toolbar. */
  className?: string;
  /** Bumping this value triggers a re-fetch (handy alternative to the ref). */
  refreshKey?: number;
}

/** A short, human gate reason for the DARK state. */
function darkReasons(status: PushStatus | null): string[] {
  const m = status?.mode;
  if (!m) return [];
  const out: string[] = [];
  if (m.writes_enabled === false) out.push('IMS_SHOPIFY_WRITES is off');
  // No truthiness guard: dispatch_mode "" (env var set to nothing) is NOT
  // live, and dropping the blocker for it was a false all-clear.
  if (m.dispatch_mode !== 'live') {
    const shown =
      typeof m.dispatch_mode === 'string' && m.dispatch_mode !== ''
        ? `"${m.dispatch_mode}"`
        : 'not reported';
    out.push(`dispatch mode is ${shown} (needs "live")`);
  }
  if (m.creds_present === false) out.push('Shopify credentials are not set');
  return out;
}

const OnlineStoreSyncBanner = forwardRef<OnlineStoreSyncBannerHandle, Props>(
  function OnlineStoreSyncBanner({ className = '', refreshKey }, ref) {
    const [status, setStatus] = useState<PushStatus | null>(null);
    const [loading, setLoading] = useState(true);

    const load = useCallback(async () => {
      setLoading(true);
      try {
        const s = await pushApi.getStatus();
        setStatus(s);
      } finally {
        setLoading(false);
      }
    }, []);

    useEffect(() => {
      let alive = true;
      pushApi
        .getStatus()
        .then((s) => {
          if (alive) setStatus(s);
        })
        .finally(() => {
          if (alive) setLoading(false);
        });
      return () => {
        alive = false;
      };
    }, [refreshKey]);

    useImperativeHandle(ref, () => ({ refresh: load }), [load]);

    if (loading && !status) {
      return (
        <div
          className={
            'rounded-xl border border-gray-200 bg-white px-4 py-3 flex items-center gap-2 text-sm text-gray-500 ' +
            className
          }
        >
          <Loader2 className="w-4 h-4 animate-spin" /> Checking Shopify sync status…
        </div>
      );
    }

    // RC-E/OS-018: the status READ itself failed — branch on WHY before ever
    // claiming a posture. A 403 must not render the amber "writes OFF" banner:
    // catalog/design managers would see a false DARK while pushes are LIVE.
    const failure = status?.status_reason ?? null;
    if (failure === 'forbidden') {
      return (
        <div
          className={
            'rounded-xl border border-gray-200 bg-gray-50 px-4 py-3 flex flex-wrap items-center gap-x-3 gap-y-1 ' +
            className
          }
          role="status"
        >
          <span className="inline-flex items-center gap-1.5 rounded-full bg-gray-100 text-gray-700 border border-gray-200 px-2.5 py-1 text-xs font-semibold">
            <EyeOff className="w-3.5 h-3.5" /> Push gate details are admin-only
          </span>
          {/* HQ-UX-08: the Online Store home's module status (readable by this
              role) DOES report the real switch -- one explanation, not two
              contradicting ones. Which gate is off stays admin-only. */}
          <span className="text-sm text-gray-600">
            Whether Shopify push is LIVE or OFF is shown in the module status on the Online
            Store home; only which gate (switch, dispatch, credentials) is admin-only.
          </span>
        </div>
      );
    }
    if (failure === 'error') {
      return (
        <div
          className={
            'rounded-xl border border-red-200 bg-red-50 px-4 py-3 flex flex-wrap items-center gap-x-3 gap-y-1 ' +
            className
          }
          role="status"
        >
          <span className="inline-flex items-center gap-1.5 rounded-full bg-red-100 text-red-800 border border-red-200 px-2.5 py-1 text-xs font-semibold">
            <AlertTriangle className="w-3.5 h-3.5" /> Couldn't check Shopify sync status
          </span>
          <span className="text-sm text-red-900">
            The status read failed — the current posture is unknown (not necessarily off).
          </span>
          <button
            type="button"
            onClick={load}
            disabled={loading}
            className="ml-auto inline-flex items-center gap-1 text-xs font-medium text-red-800 hover:text-red-900 disabled:opacity-50"
            title="Retry"
          >
            <RefreshCw className={'w-3.5 h-3.5 ' + (loading ? 'animate-spin' : '')} /> Retry
          </button>
        </div>
      );
    }
    if (failure === 'unavailable') {
      return (
        <div
          className={
            'rounded-xl border border-blue-200 bg-blue-50 px-4 py-3 flex flex-wrap items-center gap-x-3 gap-y-1 ' +
            className
          }
          role="status"
        >
          <span className="inline-flex items-center gap-1.5 rounded-full bg-blue-100 text-blue-800 border border-blue-200 px-2.5 py-1 text-xs font-semibold">
            Sync status not served by this deploy
          </span>
          <span className="text-sm text-blue-900">
            The push-status endpoint isn't available yet — posture unknown.
          </span>
          <button
            type="button"
            onClick={load}
            disabled={loading}
            className="ml-auto inline-flex items-center gap-1 text-xs text-blue-800 hover:text-blue-900 disabled:opacity-50"
            title="Re-check"
          >
            <RefreshCw className={'w-3.5 h-3.5 ' + (loading ? 'animate-spin' : '')} /> Re-check
          </button>
        </div>
      );
    }

    const live = !!status?.mode?.is_live;

    if (live) {
      return (
        <div
          className={
            'rounded-xl border border-green-200 bg-green-50 px-4 py-3 flex flex-wrap items-center gap-x-3 gap-y-1 ' +
            className
          }
          role="status"
        >
          <span className="inline-flex items-center gap-1.5 rounded-full bg-green-100 text-green-800 border border-green-200 px-2.5 py-1 text-xs font-semibold">
            <Zap className="w-3.5 h-3.5" /> Shopify writes LIVE
          </span>
          <span className="text-sm text-green-900">
            Publishing here writes to the live storefront.
          </span>
          {status?.mode?.api_version && (
            <span className="text-xs text-green-700/80">API {status.mode.api_version}</span>
          )}
        </div>
      );
    }

    // DARK (default) — make it impossible to mistake a dry-run for a live push.
    const reasons = darkReasons(status);
    return (
      <div
        className={
          'rounded-xl border border-amber-300 bg-amber-50 px-4 py-3 ' + className
        }
        role="status"
      >
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          <span className="inline-flex items-center gap-1.5 rounded-full bg-amber-100 text-amber-900 border border-amber-300 px-2.5 py-1 text-xs font-semibold">
            <ShieldAlert className="w-3.5 h-3.5" /> Shopify writes OFF — preview / dry-run only
          </span>
          <span className="text-sm text-amber-900">
            Website writes are switched off on the server; a press is only a preview. Nothing reaches the website.
          </span>
          <button
            type="button"
            onClick={load}
            disabled={loading}
            className="ml-auto inline-flex items-center gap-1 text-xs text-amber-800 hover:text-amber-900 disabled:opacity-50"
            title="Re-check status"
          >
            <RefreshCw className={'w-3.5 h-3.5 ' + (loading ? 'animate-spin' : '')} /> Re-check
          </button>
        </div>
        {reasons.length > 0 && (
          <p className="mt-1.5 text-xs text-amber-800/90">
            Off because: {reasons.join('; ')}.
          </p>
        )}
      </div>
    );
  },
);

export default OnlineStoreSyncBanner;

// ----------------------------------------------------------------------------
// SyncChip — a tiny per-entity "synced / pending" status pill reused on the row
// / card next to a Publish control. Driven by whether the entity already carries
// a Shopify id (synced) and/or is locally modified (pending).
// ----------------------------------------------------------------------------
export function SyncChip({
  synced,
  pending,
  className = '',
}: {
  /** The entity already has a Shopify id (was pushed at least once). */
  synced: boolean;
  /** The entity has local edits not yet pushed (dirty). */
  pending?: boolean;
  className?: string;
}) {
  if (synced && !pending) {
    return (
      <span
        className={
          'inline-flex items-center rounded-full bg-green-100 text-green-800 border border-green-200 px-2 py-0.5 text-[11px] font-medium whitespace-nowrap ' +
          className
        }
        title="Mapped to a Shopify id"
      >
        Synced
      </span>
    );
  }
  if (synced && pending) {
    return (
      <span
        className={
          'inline-flex items-center rounded-full bg-amber-100 text-amber-800 border border-amber-200 px-2 py-0.5 text-[11px] font-medium whitespace-nowrap ' +
          className
        }
        title="Pushed before, but edited since — re-publish to update Shopify"
      >
        Pending changes
      </span>
    );
  }
  return (
    <span
      className={
        'inline-flex items-center rounded-full bg-gray-100 text-gray-600 border border-gray-200 px-2 py-0.5 text-[11px] font-medium whitespace-nowrap ' +
        className
      }
      title="Not yet pushed to Shopify"
    >
      Not pushed
    </span>
  );
}

// ----------------------------------------------------------------------------
// formatPushResult — a consistent toast message for a publish outcome, making
// the SIMULATED-vs-LIVE distinction explicit (so a dry-run is never mistaken for
// a live write) and surfacing the shopify_id when present.
// ----------------------------------------------------------------------------
// SOLD OUT is the WRITER's word (backend push_skus_stock `stock.sold_out`:
// a LIVE press Shopify accepted where every number written was 0). Correct
// (IMS is master, the shelf really is empty) but the listing is now live and
// SOLD OUT, and the press flips tracked=true + DENY before it publishes, so a
// clean `ok` with no code read as a plain success. This used to be re-derived
// here from `stock.quantities` while the sweep's tally spelled it a second way
// (recheck round 2): one stamp, printed on the toast and on the sweep line.
export function formatPushResult(label: string, r: PushResult): string {
  const where = r.mode === 'LIVE' ? 'LIVE' : 'dry-run (SIMULATED)';
  // An ok result that carries a code (PRICE_NOT_SYNCED: live, at the OLD
  // price) is not a clean push either -- the message and the code go on the line.
  if (!r.ok || r.code) {
    const codePart = r.code ? ` [${r.code}]` : '';
    return `${label}: ${where} — ${r.error || r.reason || 'not pushed'}${codePart}`;
  }
  const idPart = r.shopify_id ? ` · ${r.shopify_id}` : '';
  const actionPart = r.action ? ` (${r.action})` : '';
  const soldOut = r.stock?.sold_out ? ' — 0 at every shop, so it is live and SOLD OUT' : '';
  return `${label}: ${where}${actionPart}${idPart}${soldOut}`;
}

// ----------------------------------------------------------------------------
// formatPhotoPublish — the Design Queue's Publish toast in plain words. A LIVE
// press says what happened to the photo on the website (backend push_image:
// create = sent, update = swapped, noop = already there and READY, processing
// = there but Shopify is still finishing it, dedupe = IMS's extra copy taken
// down; never a raw id); a refusal is the backend's own plain sentence. A
// dry-run keeps the SIMULATED line above.
// ----------------------------------------------------------------------------
const PHOTO_OUTCOME: Record<string, string> = {
  create: 'sent to the website.',
  update: 'the new photo is on the website and the old one was taken down.',
  noop: 'already on the website, so nothing was sent.',
  processing: 'sent to the website - Shopify is still processing it.',
  dedupe: 'two copies were on the website - IMS took the extra one down.',
};

export function formatPhotoPublish(label: string, r: PushResult): string {
  if (r.mode !== 'LIVE') return formatPushResult(label, r);
  if (!r.ok) return `${label}: ${r.error || 'not published'}`;
  return `${label}: ${PHOTO_OUTCOME[r.action] || 'published.'}`;
}

// ----------------------------------------------------------------------------
// pushToastLevel — how LOUD that line should be, in ONE place. An ok result
// carrying a code did all it could but not all it was pressed for: the product
// is live at the OLD price (PRICE_NOT_SYNCED), or live with its stock refused
// (STORE_UNMAPPED — tracked + DENY behind no quantity, i.e. sold out at every
// location until a shop is mapped). formatPushResult already puts that on the
// line; a GREEN toast over it is how the owner's first press on a fresh
// catalogue read as a clean success.
// ----------------------------------------------------------------------------
export function pushToastLevel(r: PushResult): 'success' | 'warning' | 'error' {
  if (!r.ok || r.code === 'PHOTOS_SYNC_FAILED' || r.photos?.sync_state === 'failed') return 'error';
  return r.code ? 'warning' : 'success';
}
