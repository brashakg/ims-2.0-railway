// ============================================================================
// Quick Add - shared vocabulary (accordion ids, the error->section rule and
// the "open the existing product" destination). MOVED verbatim out of
// QuickAddPage.tsx by the Wave 3 file diet; QuickAddPage re-exports
// productListPath from its old path so existing importers are untouched.
// ============================================================================

export type SectionId = 'identity' | 'pricing' | 'inventory';

// Which accordion a validator key lives in. The discount tier sits in Pricing,
// so a discount_category error must open Pricing (not Identity) or the inline
// error would stay hidden. Everything else the validator names is Identity.
const PRICING_ERROR_KEYS: ReadonlySet<string> = new Set(['mrp', 'offer_price', 'discount_category']);
export const sectionOfError = (key: string): SectionId =>
  PRICING_ERROR_KEYS.has(key) ? 'pricing' : 'identity';

/** Where "open the existing product" lands. There is no per-product detail
 *  route yet; the Inventory stock ledger is the canonical product list and it
 *  seeds its search box from `?search=`. This used to link the mega-page tab
 *  `/inventory?tab=catalog`, which the Wave 2 split turned into a redirect —
 *  the real address is linked directly now (the shim stays for bookmarks). */
export const productListPath = (sku?: string | null): string =>
  `/inventory/stock${sku ? `?search=${encodeURIComponent(sku)}` : ''}`;

/** Where "open the existing product" lands for a product the server named
 *  (the 409 popup, the exact-match hint): an item ordered before it was
 *  catalogued opens in THIS editor to be finished (audit C3) -- its held
 *  stock goes on the shelf when it is saved; anything else, the product list. */
export const existingProductPath = (
  info?: { sku?: string | null; product_id?: string | null; provisional?: boolean | null } | null,
): string =>
  info?.provisional && info.product_id
    ? `/catalog/add?edit=${encodeURIComponent(info.product_id)}`
    : productListPath(info?.sku);

import type { ProductFlag } from '../../../services/api/catalog';

// The page's edit target, discriminated by which collection it edits:
//   kind='spine'   — /catalog/add?edit=<id>: EDIT-IN-PLACE of a billing
//                    `products` row (one validated PUT /products/{id}).
//   kind='catalog' — /catalog/add?review=<id>: FULL-PAGE REVIEW of an
//                    imported `catalog_products` doc (diff-only PUT
//                    /catalog/products/{id} + promote to approve).
//   null           — plain create (also clone / variant seeding).
// orderedDraft: a spine item ordered on a PO before it was catalogued and not
// finished yet (the server's `ordered_draft`) -- nothing of it is on the shelf
// or sold, so its category can still be put right in the editor.
// importPending: a spine product the import door (POST /products/import)
// brought in, waiting for a person's Approve (the server's `import_pending`);
// its category can still be put right, and the import tool's notes show.
export type ImportReviewNote = {
  code: string;
  message: string;
  severity?: 'info' | 'warning' | 'problem';
  field?: string;
  suggestion?: string;
};

export type ImportSourceInfo = {
  system?: string;
  key?: string;
  label?: string;
  group?: string;
  barcodes?: string[];
  urls?: string[];
  batch?: string;
};

export type EditMode = {
  kind: 'spine' | 'catalog';
  id: string;
  sku: string;
  orderedDraft?: boolean;
  importPending?: boolean;
  reviewNotes?: ImportReviewNote[];
  importSource?: ImportSourceInfo;
  /** G1: the model's lead when the product is a colour/size of a model --
   *  its model-level fields are edited on the model. */
  variantOf?: string;
  /** ?edit only: the catalogue flags the product carried as loaded (the
   *  flags panel shows them -- the product is fetched once). */
  flags?: ProductFlag[];
} | null;
