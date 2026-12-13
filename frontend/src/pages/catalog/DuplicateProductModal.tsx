// ============================================================================
// IMS 2.0 - Duplicate-product rescue popup (Hub Phase 1 / variant assist)
// ============================================================================
// Shown when a product create is refused with the DUPLICATE_PRODUCT 409. The
// enriched conflict payload (see backend product_master._duplicate_error)
// carries the EXISTING row's display fields, so this popup shows the product
// the operator just collided with and offers the three rescue paths:
//
//   1. "Add a new colour/size of this model"  (default — Enter)
//      -> flips the Add-Product form into VARIANT MODE seeded from the
//         existing product (handled by the caller via onAddVariant).
//   2. "Open the existing product"
//      -> navigates to the catalog list focused on that SKU (caller-provided).
//   3. "Go back"                              (Esc)
//      -> just closes; the form behind is left FULLY intact.
//
// There is deliberately NO "create anyway" — the owner ruled duplicates are
// never creatable.
//
// "MAYBE" mode (409 NEAR_DUPLICATE, owner 2026-11-01): the same model written
// differently (RB4340 vs 4340) in the same colour + size. "Is this the same
// product?" with "Open it" (a NEW TAB -- the typed form and photos stay),
// "Add a new colour or size of <stored model>" and "It's a different product"
// (a reason is required; the save is sent again with distinct_from). NO
// Enter default here: one key press must never decide it. Extracted as its own component (not inline in QuickAddPage)
// per the components-outside-components rule.

import { useEffect, useRef, useState } from 'react';
import { CopyPlus, ExternalLink, Undo2, ImageOff, AlertTriangle } from 'lucide-react';
import type { DuplicateProductInfo } from '../../services/api/products';
import { resolveApiAssetUrl } from '../../services/api/client';
import { CANONICAL_TO_PICKER, CATEGORIES } from '../../domain/catalog/productAdd/categoryFields';
import { DifferentProductReason, addedBy, openInNewTab } from './DifferentProductReason';

export interface DuplicateProductModalProps {
  /** The 409 `existing` payload. */
  info: DuplicateProductInfo;
  /** Primary action (Enter): flip the form into variant mode from this product. */
  onAddVariant: () => void;
  /** Navigate to the existing product's row in the catalog. */
  onOpenExisting: () => void;
  /** Close and leave the form untouched (Esc / Go back / backdrop). */
  onClose: () => void;
  /** Disables the actions while the variant seed is being fetched. */
  busy?: boolean;
  /** 409 NEAR_DUPLICATE: the "Is this the same product?" mode. */
  maybe?: boolean;
  /** What was typed (the maybe mode's body names it). */
  typed?: { model?: string; colour?: string; size?: string };
  /** Maybe mode: "It's a different product" with its reason -> save again. */
  onDifferent?: (reason: string) => void;
}

/** Rupee display for the price line; '' when absent. */
function rupees(v: number | null | undefined): string {
  return v === null || v === undefined || !Number.isFinite(Number(v))
    ? ''
    : `₹${Number(v).toLocaleString('en-IN')}`;
}

/** A category as the picker names it ('Wrist Watch', 'Clock'), so the popup,
 *  the hint and the category tiles say one thing. */
function pickerName(category: unknown): string {
  const raw = String(category || '').toUpperCase();
  const code = CANONICAL_TO_PICKER[raw] || raw;
  return (
    CATEGORIES.find((c) => c.code === code)?.name ||
    (raw ? raw.toLowerCase().replace(/_/g, ' ') : 'another category')
  );
}

/** Small active/draft/inactive status note for the existing row. */
function statusNote(info: DuplicateProductInfo): { text: string; tone: 'ok' | 'warn' } {
  if (info.provisional) {
    return {
      text: 'Ordered before it was catalogued — finish this one; its held stock goes on the shelf when you save',
      tone: 'warn',
    };
  }
  if (info.discarded_draft) {
    // Same kind of product: the server already brought it back (provisional
    // above). Another kind: say how to bring it back, never a dead "archived".
    const kind = pickerName(info.category);
    return {
      text: `A discarded draft, ordered before as ${kind} — choose ${kind} as the category to bring it back`,
      tone: 'warn',
    };
  }
  if (info.is_active === false) return { text: 'Inactive (archived)', tone: 'warn' };
  if (String(info.catalog_status || '').toUpperCase() === 'DRAFT') {
    // HQ-UX-05: DRAFT never blocks the counter (POS-ready). A draft whose only
    // gap is the cost price holds back neither a supplier order nor the
    // website (product_master.gaps_before_cost) -- the purchase brings the cost.
    const gaps = info.catalog_gaps;
    if (Array.isArray(gaps) && gaps.length === 0) {
      return { text: 'POS-ready. Only the cost price is pending — the first purchase brings it.', tone: 'warn' };
    }
    if (Array.isArray(gaps)) {
      return { text: 'POS-ready, catalogue not finished — finish it before a supplier order or the website', tone: 'warn' };
    }
    return { text: 'POS-ready, catalogue not finished', tone: 'warn' };
  }
  return { text: 'Active in your catalog', tone: 'ok' };
}

export function DuplicateProductModal({
  info,
  onAddVariant,
  onOpenExisting,
  onClose,
  busy = false,
  maybe = false,
  typed,
  onDifferent,
}: DuplicateProductModalProps) {
  const primaryRef = useRef<HTMLButtonElement | null>(null);
  const dialogRef = useRef<HTMLDivElement | null>(null);
  const [asking, setAsking] = useState(false);
  // Audit C3: a manager's typed-in draft is not "a product to add a variant
  // to" -- it is THE product, waiting to be finished. Lead there.
  const finishDraft = Boolean(info.provisional);
  // A discarded draft typed as another kind: neither a variant of it nor the
  // stock list (it is in neither) -- the only way on is back, to choose its
  // kind (the hint offers no link for it either).
  const discardedOther = Boolean(info.discarded_draft) && !finishDraft;
  const onPrimary = discardedOther ? onClose : finishDraft ? onOpenExisting : onAddVariant;

  // Keyboard contract: Enter = default action (add variant), Esc = go back.
  // Bound on window so it works no matter where focus sits; the parent form's
  // own Ctrl+Enter save shortcut is suppressed while this popup is open.
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation();
        onClose();
      } else if (maybe) {
        // No Enter default in the maybe mode (the reason box keeps its keys).
      } else if (e.key === 'Enter' && !busy) {
        e.preventDefault();
        e.stopPropagation();
        onPrimary();
      }
    };
    window.addEventListener('keydown', onKeyDown, true);
    return () => window.removeEventListener('keydown', onKeyDown, true);
  }, [onPrimary, onClose, busy, maybe]);

  // Land focus on the primary action so Enter/Tab flow starts there -- in the
  // maybe mode on the dialog itself, so Enter presses no button.
  useEffect(() => {
    (maybe ? dialogRef.current : primaryRef.current)?.focus();
  }, [maybe]);

  const name =
    info.name || [info.brand, info.model].filter(Boolean).join(' ') || 'this product';
  const imageUrl = info.image_url ? resolveApiAssetUrl(info.image_url) : '';
  const note = statusNote(info);
  const priceLine = [
    rupees(info.mrp) && `MRP ${rupees(info.mrp)}`,
    rupees(info.offer_price) &&
      info.offer_price !== info.mrp &&
      `Offer ${rupees(info.offer_price)}`,
  ]
    .filter(Boolean)
    .join(' · ');

  return (
    <div
      className="fixed inset-0 bg-black/50 z-50 flex items-center justify-center p-4"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
      role="presentation"
    >
      <div
        ref={dialogRef}
        tabIndex={-1}
        role="dialog"
        aria-modal="true"
        aria-label={maybe ? 'Is this the same product?' : 'Product already exists'}
        className="bg-white rounded-xl shadow-xl w-full max-w-md overflow-hidden outline-none"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="px-5 py-4 border-b border-gray-100 flex items-start gap-3">
          <span className="mt-0.5 p-1.5 rounded-lg bg-amber-100 text-amber-700 shrink-0">
            <AlertTriangle className="w-4 h-4" />
          </span>
          <div>
            {maybe ? (
              <>
                <h2 className="text-base font-bold text-gray-900">Is this the same product?</h2>
                <p className="text-xs text-gray-600 mt-0.5">
                  {[info.brand, info.model, info.colour_code].filter(Boolean).join(' ')}
                  {info.size ? ` size ${info.size}` : ''} is already in the catalogue. Saving{' '}
                  {[typed?.model, typed?.colour].filter(Boolean).join(' ')}
                  {typed?.size ? ` size ${typed.size}` : ''} would make a second copy, and its stock and
                  sales would be split between the two.
                </p>
              </>
            ) : (
              <>
                <h2 className="text-base font-bold text-gray-900">
                  This product already exists
                </h2>
                <p className="text-xs text-gray-500 mt-0.5">
                  Same brand + model + colour{info.size ? ' + size' : ''} as an existing
                  SKU — duplicates can&apos;t be created.
                </p>
              </>
            )}
          </div>
        </div>

        {/* Existing product summary */}
        <div className="px-5 py-4">
          <div className="flex items-start gap-3 rounded-lg border border-gray-200 bg-gray-50/60 p-3">
            {imageUrl ? (
              <img
                src={imageUrl}
                alt={name}
                className="w-16 h-16 rounded-lg object-cover border border-gray-200 bg-white shrink-0"
                onError={(e) => {
                  (e.currentTarget as HTMLImageElement).style.display = 'none';
                }}
              />
            ) : (
              <span className="w-16 h-16 rounded-lg border border-gray-200 bg-white flex items-center justify-center text-gray-300 shrink-0">
                <ImageOff className="w-6 h-6" />
              </span>
            )}
            <div className="min-w-0 flex-1">
              <p className="font-semibold text-gray-900 text-sm truncate">{name}</p>
              <p className="text-xs text-gray-500 mt-0.5 truncate">
                {info.sku ? <>SKU <span className="font-medium text-gray-700">{info.sku}</span></> : null}
                {info.colour_code ? <> · Colour {info.colour_code}</> : null}
                {info.size ? <> · Size {info.size}</> : null}
              </p>
              {priceLine && <p className="text-xs text-gray-600 mt-0.5">{priceLine}</p>}
              {maybe && addedBy(info) && <p className="text-xs text-gray-500 mt-0.5">{addedBy(info)}</p>}
              <p
                className={
                  note.tone === 'ok'
                    ? 'text-xs text-emerald-600 mt-0.5'
                    : 'text-xs text-amber-600 mt-0.5'
                }
              >
                {note.text}
              </p>
            </div>
          </div>

          {/* Actions */}
          {maybe ? (
            asking ? (
              <DifferentProductReason
                onCancel={() => setAsking(false)}
                onSave={(reason) => onDifferent?.(reason)}
              />
            ) : (
              <div className="mt-4 space-y-2">
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => openInNewTab(info)}
                  className="btn-secondary w-full flex items-center justify-center gap-2 disabled:opacity-60"
                >
                  <ExternalLink className="w-4 h-4" />
                  Open it
                </button>
                <button
                  type="button"
                  disabled={busy}
                  onClick={onAddVariant}
                  className="btn-secondary w-full flex items-center justify-center gap-2 disabled:opacity-60"
                >
                  <CopyPlus className="w-4 h-4" />
                  {busy ? 'Loading…' : `Add a new colour or size of ${info.model || 'this model'}`}
                </button>
                {onDifferent && (
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => setAsking(true)}
                    className="btn-secondary w-full flex items-center justify-center gap-2 disabled:opacity-60"
                  >
                    It&apos;s a different product
                  </button>
                )}
                <button
                  type="button"
                  onClick={onClose}
                  className="w-full flex items-center justify-center gap-2 px-4 py-2 rounded-lg text-sm font-medium text-gray-600 hover:bg-gray-100"
                >
                  <Undo2 className="w-4 h-4" />
                  Go back <kbd className="qa-kbd ml-1">Esc</kbd>
                </button>
              </div>
            )
          ) : discardedOther ? (
            <div className="mt-4">
              <button
                ref={primaryRef}
                type="button"
                onClick={onClose}
                className="btn-primary w-full flex items-center justify-center gap-2"
              >
                <Undo2 className="w-4 h-4" />
                Go back and choose {pickerName(info.category)}
                <kbd className="qa-kbd ml-1">Enter</kbd>
              </button>
            </div>
          ) : (
          <div className="mt-4 space-y-2">
            <button
              ref={primaryRef}
              type="button"
              disabled={busy}
              onClick={onPrimary}
              className="btn-primary w-full flex items-center justify-center gap-2 disabled:opacity-60 disabled:cursor-not-allowed"
            >
              {finishDraft ? <ExternalLink className="w-4 h-4" /> : <CopyPlus className="w-4 h-4" />}
              {busy
                ? 'Loading…'
                : finishDraft
                  ? 'Finish the ordered item'
                  : 'Add a new colour/size of this model'}
              {!busy && <kbd className="qa-kbd ml-1">Enter</kbd>}
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={finishDraft ? onAddVariant : onOpenExisting}
              className="btn-secondary w-full flex items-center justify-center gap-2 disabled:opacity-60 disabled:cursor-not-allowed"
            >
              {finishDraft ? <CopyPlus className="w-4 h-4" /> : <ExternalLink className="w-4 h-4" />}
              {finishDraft ? 'Add a new colour/size of this model' : 'Open the existing product'}
            </button>
            <button
              type="button"
              onClick={onClose}
              className="w-full flex items-center justify-center gap-2 px-4 py-2 rounded-lg text-sm font-medium text-gray-600 hover:bg-gray-100"
            >
              <Undo2 className="w-4 h-4" />
              Go back <kbd className="qa-kbd ml-1">Esc</kbd>
            </button>
          </div>
          )}
        </div>
      </div>
    </div>
  );
}

export default DuplicateProductModal;
