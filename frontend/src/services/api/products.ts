// ============================================================================
// IMS 2.0 - Product / Catalog API
// ============================================================================

import api, { resolveApiAssetUrl } from './client';

// ---------------------------------------------------------------------------
// Canonical category field registry (GET /products/categories).
// The single source of truth for which attribute fields are required vs
// optional per product category, sourced from the backend product_master
// CATEGORY_SPECS the create/update gate enforces. The three product-entry doors
// derive their required-ness from this so the FE can never drift from the
// server enforcement.
// ---------------------------------------------------------------------------
export interface CategoryRegistryField {
  name: string;
  label: string;
  required: boolean;
  // Catalog Dictionary: owner-configured allowed values for this field
  // (Settings -> Catalog Dictionary; brand_name comes from the Brand Master).
  // When present the form renders a select restricted to these values — the
  // backend enforces the same list at create/update.
  options?: string[];
  /** Model families (G1): 'model' = shared by every colour/size of a model
   *  (filled from the model, edited only on it); 'variant' = per item. The
   *  ONE list is the server's product_master.MODEL_LEVEL_FIELDS. */
  level?: 'model' | 'variant';
}

export interface CategoryRegistryEntry {
  code: string; // canonical long-form (e.g. "FRAME")
  sku_prefix: string; // short SKU-prefix code the FE picker keys on (e.g. "FR")
  name: string;
  required_fields: string[];
  optional_fields: string[];
  fields: CategoryRegistryField[];
  forced_discount_category: string | null;
  /** G1: same-model items of this category are one product's colours/sizes. */
  has_families?: boolean;
  /** G1: this category's model-level fields (shared by the whole model). */
  model_fields?: string[];
}

/** G1: one item of a model (GET /products/{id}/family, the grouped list). */
export interface FamilyMember {
  created_by?: string | null;
  created_by_name?: string | null;
  created_at?: string | null;
  updated_by?: string | null;
  updated_by_name?: string | null;
  last_edited_at?: string | null;
  product_id: string;
  sku?: string;
  name?: string;
  color: string;
  size: string;
  mrp?: number | null;
  offer_price?: number | null;
  is_active: boolean;
  is_lead: boolean;
  archived?: boolean;
}

/** G1: a product's model as the drawer shows it. */
export interface ProductFamily {
  product_id: string;
  lead_id: string | null;
  family_category: boolean;
  opted_out: boolean;
  candidate_lead: { product_id: string; sku?: string; name?: string } | null;
  members: FamilyMember[];
}

/** G1: the model a new item joins on Save (GET /products/similar `family`). */
export interface FamilyHint {
  lead_id: string;
  lead_sku?: string;
  label: string;
  count: number;
  chips: string[];
}

export interface CategoryRegistryResponse {
  categories: CategoryRegistryEntry[];
}

// Result of POST /products/image. `url` points at the backend serve endpoint
// (GET /products/image/{file_id}) and is what gets stored in the product
// `images` array.
export interface UploadedProductImage {
  file_id: string;
  url: string;
  filename: string;
  content_type: string;
  size: number;
}

export interface CreateProductPayload {
  category: string;
  // SKU is AUTO-MINTED by the backend (product_master mints the clean semantic
  // SKU when none is supplied). Only send one when the operator explicitly
  // provided it (e.g. a legacy/imported SKU); otherwise OMIT it so the backend
  // mints the canonical value — the FE no longer fabricates a Date.now() SKU.
  sku?: string;
  brand: string;
  model: string;
  attributes: Record<string, string | number>;
  description?: string;
  hsn_code?: string;
  // Pricing is FLAT to match the backend `ProductCreate` schema. It used
  // to be nested under `pricing` / `inventory`, which pydantic silently
  // dropped — so MRP, offer_price and gst_rate never persisted. ProductCreate
  // has no stock field, so initial quantity is not sent here (stock is
  // created later via GRN, not at product-create time).
  mrp: number;
  offer_price?: number;
  gst_rate?: number;
  weight?: number;
  // ---- Contact-lens (CL) identity fields. Top-level on ProductCreate,
  // optional + additive. Only sent for CONTACT_LENS / COLORED_CONTACT_LENS. ----
  cl_series?: string;
  modality?: string;
  base_curve?: number;
  diameter?: number;
  cl_power?: number;
  cl_cyl?: number;
  cl_axis?: number;
  cl_add?: number;
  pack_size?: number;
  // ---- Spectacle-lens stock-power identity (drives the SPH x CYL Power Grid).
  // Top-level on ProductCreate, optional. Only sent for the lens category. ----
  sph?: number;
  cyl?: number;
  axis?: number;
  add?: number;
  // Extra fields the form collects; the backend ignores keys it doesn't
  // model, so these are harmless passthrough until ProductCreate grows them.
  cost_price?: number;
  discount_category?: string;
  images?: string[];
  /** G1: the model's lead product_id -- this is a new colour/size of it. */
  variant_of?: string;
  /** G1: 'This is a different model' -- never link it automatically. */
  family_opt_out?: boolean;
  /** ONLY the Add Product form (and its edit form) sends it: a same colour +
   *  size twin under another model spelling (RB4340 / 4340) not answered in
   *  distinct_from -> 409 NEAR_DUPLICATE. */
  check_near_duplicates?: boolean;
  /** "It's a different product" answers; the server stamps who and when. */
  distinct_from?: DistinctAnswer[];
}

/** "It's a different product" (owner 2026-11-01): the product it is not, and why. */
export interface DistinctAnswer {
  product_id: string;
  reason: string;
}

// ---------------------------------------------------------------------------
// Duplicate-product 409 (Hub Phase 1 hard-block + variant-assist rescue).
// The backend refuses a create that collides by SKU / brand+model+colour
// identity / barcode with a structured detail:
//   { message, code: "DUPLICATE_PRODUCT", existing: DuplicateProductInfo }
// `existing` carries the display fields the duplicate-rescue popup renders
// (see product_master._duplicate_error). createProduct() below preserves this
// payload as a typed DuplicateProductError — the shared axios interceptor
// would otherwise flatten the object detail into a generic string Error.
// ---------------------------------------------------------------------------
/** One Brand Master row as the Add-product form needs it. */
export interface BrandOption {
  name: string;
  subbrands: string[];
  tier?: string;
}

export interface DuplicateProductInfo {
  product_id?: string | null;
  sku?: string | null;
  identity_key?: string | null;
  barcode?: string | null;
  name?: string | null;
  category?: string | null;
  brand?: string | null;
  model?: string | null;
  colour_code?: string | null;
  size?: string | null;
  mrp?: number | null;
  offer_price?: number | null;
  is_active?: boolean | null;
  catalog_status?: string | null;
  /** Ordered on a PO before it was catalogued: finish THIS one (audit C3). */
  provisional?: boolean | null;
  /** A draft an admin discarded, ordered before as ANOTHER kind of product
   *  (typed as the same kind the server brings it back -- R1-64). */
  discarded_draft?: boolean | null;
  image_url?: string | null;
  /** Who added it and when ("added by priya on 12 Sep"). */
  created_by_name?: string | null;
  created_at?: string | null;
}

export class DuplicateProductError extends Error {
  /** DUPLICATE_PRODUCT: the same item (hard). NEAR_DUPLICATE: the same model
   *  written differently in the same colour + size -- the cataloguer answers. */
  readonly code: 'DUPLICATE_PRODUCT' | 'NEAR_DUPLICATE';
  readonly existing: DuplicateProductInfo;
  constructor(
    message: string,
    existing: DuplicateProductInfo,
    code: 'DUPLICATE_PRODUCT' | 'NEAR_DUPLICATE' = 'DUPLICATE_PRODUCT',
  ) {
    super(message);
    this.name = 'DuplicateProductError';
    this.existing = existing || {};
    this.code = code;
  }
}

// ---------------------------------------------------------------------------
// Live "similar products" lookup (dup-detect Phase 2, GET /products/similar).
// The backend answers "exact" with THE create door's own rule
// (identity_conflict): `exact_match` = the row Save would 409 against; `siblings` = other colours/sizes of the same category+brand+model
// (capped at 12); `model_colour_count` = the true distinct-colour total.
// Fail-soft server-side: DB trouble returns the empty shape with 200.
// Each summary row is product_master.existing_product_summary — the same
// projection the duplicate-rescue 409 popup renders.
// ---------------------------------------------------------------------------
export type SimilarProductSummary = DuplicateProductInfo;

/** The same model under another stored spelling (RB4340 for a typed 4340). */
export interface SimilarModelGroup {
  /** The model as stored. */
  model?: string | null;
  brand?: string | null;
  /** A product in it is this colour and size: it looks like the same item. */
  same_colour_size: boolean;
  /** The twin rows first. */
  products: SimilarProductSummary[];
}

export interface SimilarProductsResponse {
  exact_match: SimilarProductSummary | null;
  /** The same model written differently (owner 2026-11-01); hidden in
   *  variant mode like the siblings. */
  similar_models?: SimilarModelGroup[];
  /** Typed without the eye size this item is catalogued by: the eye sizes
   *  Save's 422 EYE_SIZE_NEEDED names (the door's one rule), else []. */
  eye_size_needed?: string[];
  siblings: SimilarProductSummary[];
  model_colour_count: number;
  /** The typed attributes that decide this answer (the server's identity
   *  rule, product_master.identity_inputs): a change to any other one leaves
   *  it true. Absent = every attribute decides. */
  identity_fields?: string[];
  /** G1: the model this item joins on Save (null: no model yet). */
  family?: FamilyHint | null;
  /** The model number as typed carries the brand in front of it: the
   *  duplicate key's own fold (product_master.brand_in_model, #1271). Drives
   *  the form's amber hint; never a block. */
  brand_in_model?: boolean;
}

// ---------------------------------------------------------------------------
// Cataloguer attribution (GET /products/cataloguers).
// One row per distinct product creator, with the display name and per-user
// created count -- drives the Inventory "Catalogued by" filter dropdown and
// the owner's cataloguing-performance view. Manager-ladder gated on the
// backend (403 for regular staff); callers should catch and hide the filter.
// ---------------------------------------------------------------------------
export interface Cataloguer {
  user_id: string;
  /** Display name (username); falls back to the raw user_id server-side. */
  name: string;
  created_count: number;
  last_created_at: string | null;
}

export interface CataloguersResponse {
  cataloguers: Cataloguer[];
}

// ---------------------------------------------------------------------------
// Cataloguing scorecard (GET /products/cataloguing-scorecard) — attribution
// phase 2. One row per user with creations (or promote approvals) in the
// rolling window. corrections_received is fully field-classified (every edit
// door writes field-level audit rows; pricing/stock/active-flag edits never
// count); corrections_classified carries the same number. Manager-ladder
// gated.
// ---------------------------------------------------------------------------
export interface ScorecardQcStats {
  sampled: number;
  errors: number;
  /** 0..100 percentage over reviewed samples; 0 when none reviewed. */
  error_rate: number;
}

export interface ScorecardRow {
  user_id: string;
  name: string;
  created_count: number;
  created_today: number;
  per_day_rate: number;
  approvals: number;
  corrections_received: number;
  corrections_classified: number;
  category_coverage: Record<string, number>;
  qc: ScorecardQcStats;
}

export interface ScorecardResponse {
  days: number;
  generated_at: string;
  rows: ScorecardRow[];
}

// Partial update payload for `PUT /products/{id}`. Mirrors the backend
// `ProductUpdate` schema (snake_case). Every field is optional; the backend
// merges only what is sent and re-runs the category + MRP>=offer validators.
export interface UpdateProductPayload {
  category?: string;
  brand?: string;
  model?: string;
  color?: string;
  // Partial attributes patch — DEEP-MERGED onto the existing attributes by the
  // backend (an explicit value wins; other keys are preserved). Dictionary
  // enforcement runs on the merged result.
  attributes?: Record<string, string | number>;
  mrp?: number;
  offer_price?: number;
  cost_price?: number;
  hsn_code?: string;
  gst_rate?: number;
  is_active?: boolean;
  description?: string;
  /** Weight in grams (matches the create form's top-level field). */
  weight?: number;
  // Governed product tags; an explicit empty list clears all tags.
  tags?: string[];
  // Discount cap tier (MASS/PREMIUM/LUXURY/...).
  discount_category?: string;
  // Product images — replaces the WHOLE array.
  images?: string[];
  // Scan-to-sell barcode persisted on the product master.
  barcode?: string;
  // An imported product's notes from the import tool: the reviewer saves the
  // list without the ones dismissed ([] dismisses all).
  review_notes?: Array<{
    code: string;
    message: string;
    severity?: 'info' | 'warning' | 'problem';
    field?: string;
    suggestion?: string;
  }>;
  // Per-product reorder configuration (Reorder dashboard). The reorder LEVEL
  // is per shop: reorderApi.setShopLevel (owner ruling D12).
  reorder_quantity?: number;
  max_stock?: number;
  lead_time_days?: number;
  // CL identity
  cl_series?: string;
  modality?: string;
  base_curve?: number;
  diameter?: number;
  cl_power?: number;
  cl_cyl?: number;
  cl_axis?: number;
  cl_add?: number;
  pack_size?: number;
  // Spectacle-lens power identity
  sph?: number;
  cyl?: number;
  axis?: number;
  add?: number;
  /** The Add Product edit form's same-model check (CreateProductPayload). */
  check_near_duplicates?: boolean;
  distinct_from?: DistinctAnswer[];
}

// ============================================================================
// Catalog API - Online (Shopify) status
// ----------------------------------------------------------------------------
// Reads the IMS catalog (catalog_products.ecom + catalog_variants — the sole
// online truth since BVI was retired 2026-07-20) to tell, per SKU/barcode,
// whether a product is online (on Shopify). The live LISTED quantity stays on
// Shopify, so online_stock is null (unknown) here — never a fake 0. Fully
// fail-soft on the backend: any failure returns {}.
// ============================================================================

export interface OnlineStatus {
  /** Live on the website: the listing (a size's parent's) is published on
   *  Shopify -- the one reader the Online Stock views and the nightly parity
   *  use, so a draft or taken-down listing is not online. null = IMS could
   *  not read which listings are live (show it as unverified, never
   *  "in-store only"). */
  online: boolean | null;
  /** The listing is live but its Shopify item is shared with another IMS
   *  product (the writer refuses it): online is null, and this names why. */
  shares_item?: boolean;
  /** Live Shopify listed qty is not mirrored in IMS — null = unknown. */
  online_stock: number | null;
  status?: string | null;
}

export const catalogApi = {
  /** Per-identifier online status. Pass any mix of SKUs / barcodes; the
   *  backend matches each against sku, storeBarcode or barcode and keys the
   *  result by the identifier you sent. Empty {} when the bridge is off. */
  getOnlineStatus: async (skus: string[]): Promise<Record<string, OnlineStatus>> => {
    const clean = Array.from(new Set((skus || []).map(s => String(s || '').trim()).filter(Boolean)));
    if (clean.length === 0) return {};
    // POST (SKU list in the body), not GET with a comma-joined ?skus= query.
    // The inventory page can pass thousands of SKUs; a query string that long
    // tripped server/proxy URL limits -> net::ERR_CONNECTION_CLOSED and a blank
    // "Online" column (QA F12). The body has no practical length limit.
    const response = await api.post('/catalog/online-status', { skus: clean });
    return (response.data?.statuses || {}) as Record<string, OnlineStatus>;
  },

  /** Diagnostic: is the IMS online catalog populated (Shopify-mapped) + counts.
   *  `catalog` is the Catalog screen's counts row + the sidebar badges, tallied
   *  on the server with the same per-row rule the list rows carry. */
  getOnlineSummary: async () => {
    const response = await api.get('/catalog/online-summary');
    return response.data as {
      configured: boolean;
      reachable: boolean;
      source?: string;
      online_products?: number;
      online_variants?: number;
      published_products?: number;
      draft_products?: number;
      /** null: the server could not read the tally (show no figures). */
      catalog?: CatalogCounts | null;
    };
  },
};

/** GET /products/facets: each filter's options with counts ('Black (179)'). */
export interface CatalogFacets {
  total: number;
  brand?: Array<{ value: string; count: number }>;
  frame_color?: Array<{ value: string; count: number }>;
  lens_colour?: Array<{ value: string; count: number }>;
  gender?: Array<{ value: string; count: number }>;
  shape?: Array<{ value: string; count: number }>;
  frame_type?: Array<{ value: string; count: number }>;
  frame_material?: Array<{ value: string; count: number }>;
  /** People who added products: user id, full name, count. */
  created_by?: Array<{ value: string; label: string; count: number }>;
  /** People who last edited products, plus value 'none' = Never edited. */
  updated_by?: Array<{ value: string; label: string; count: number }>;
  flags?: {
    /** Products with any open flag. */
    open: number;
    /** ...of them, added by the signed-in user. */
    mine: number;
    by_type: Record<string, number>;
    /** Admins only. */
    archived?: number;
  };
}

/** The Catalog screen's counts row, from GET /catalog/online-summary. */
export interface CatalogCounts {
  in_catalog: number;
  smartglasses: number;
  own: number;
  /** No usable photo — cannot go online. */
  no_photo: number;
  /** Linked to a Shopify listing -- INCLUDES Shopify drafts (CAT-08). */
  live: number;
  /** Of `live`: published (Shopify ACTIVE), a page a shopper can open. */
  published?: number;
  /** Queued for the next sync (the scheduled run first-publishes too).
   *  null (D102): the push gate (Brand Master) could not be read, so the
   *  figure is not available. */
  pending: number | null;
  /** Imports awaiting review (the review queue's total). */
  needs_review: number;
}

export const productApi = {
  // GET /products (the billing/stock SPINE list). `total` is the LEGACY page
  // length; `total_count` is the true pre-slice count of the applied filter
  // (feeds pagination). `is_active`: absent = legacy per-path behaviour,
  // 'true'/'false' filter explicitly, 'all' = everything (include inactive).
  getProducts: async (params?: {
    category?: string;
    brand?: string;
    search?: string;
    /** 'anywhere' = the purchase-order product box's wide search (model
     *  number anywhere, brand spelt any way, colour words, GTIN -- audit F21).
     *  Omit for the till's rule: every word STARTS a word of the brand, model,
     *  product name, model name or sub-brand ("optix" finds "Air Optix"), or
     *  the start of the SKU / variant / barcode, or the whole text is a
     *  maker's GTIN (exact and complete); what the old rule (start of
     *  brand / model / SKU / variant / barcode) found is listed first. POS
     *  and every other search box omit it. */
    match?: 'anywhere';
    store_id?: string;
    skip?: number;
    limit?: number;
    is_active?: 'true' | 'false' | 'all';
    /** Cataloguer attribution filter: only products created by this user_id. */
    created_by?: string;
    /** 'has' = a usable photo by the Shopify push's own predicate (judged on
     *  the product's catalog twin, the doc the push reads); 'missing' = none.
     *  Rows come back stamped with has_photo + online either way. */
    photo?: 'has' | 'missing';
    /** The Catalog page's sort + filters (owner 2026-10-12). Any one of them
     *  makes the server sort the WHOLE filtered result (Recently edited by
     *  default) and page it; options match trimmed + case-insensitive. */
    sort?: string;
    frame_color?: string;
    lens_colour?: string;
    gender?: string;
    shape?: string;
    frame_type?: string;
    frame_material?: string;
    /** Last edited by this user_id; 'none' = never edited. */
    updated_by?: string;
    /** Which date From / To read: when it was added, or last edited. */
    date_on?: 'added' | 'edited';
    /** India days (YYYY-MM-DD), both included. */
    date_from?: string;
    date_to?: string;
    /** 'any' | 'mine' | a flag type | 'archived' (admins only). */
    flag?: string;
    /** 'model' = one row per model, its colours/sizes in `family` (G1). */
    group?: 'model';
  }) => {
    const response = await api.get('/products', { params });
    return response.data;
  },

  /** The Catalog page's filter options with counts + the open-flag counts
   *  for the red banner (manager ladder). `is_active: 'all'` = Include
   *  inactive. Import DIRECTLY from this module (TS2614). */
  getFacets: async (params?: { is_active?: 'true' | 'all' }): Promise<CatalogFacets> => {
    const response = await api.get('/products/facets', { params });
    return response.data as CatalogFacets;
  },

  // Cataloguer roster for the "Catalogued by" filter + performance counts.
  // Manager-ladder gated on the backend (403 for regular staff) -- import this
  // DIRECTLY from this module (not the api barrel), the barrel re-export fails
  // to resolve for new methods (TS2614).
  getCataloguers: async (): Promise<CataloguersResponse> => {
    const response = await api.get('/products/cataloguers');
    return response.data as CataloguersResponse;
  },

  // Cataloguing performance scorecard (attribution phase 2). Manager-ladder
  // gated. Import DIRECTLY from this module (not the api barrel) -- TS2614.
  getCataloguingScorecard: async (days: number = 30): Promise<ScorecardResponse> => {
    const response = await api.get('/products/cataloguing-scorecard', {
      params: { days },
    });
    return response.data as ScorecardResponse;
  },

  getProduct: async (productId: string) => {
    const response = await api.get(`/products/${productId}`);
    return response.data;
  },

  getCategories: async () => {
    const response = await api.get('/products/categories/list');
    return response.data;
  },

  // THE canonical per-category field registry (single source of truth). Drives
  // the required/optional fields all three product-entry doors render + validate,
  // sourced from the backend product_master CATEGORY_SPECS the create gate
  // enforces. See loadCategoryRegistry in
  // domain/catalog/productAdd/categoryFields.ts (cached once).
  getCategoryRegistry: async (): Promise<CategoryRegistryResponse> => {
    const response = await api.get('/products/categories');
    return response.data;
  },

  // Brand Master read-projection for the Add-Product form: active brands
  // applicable to the category (short code like 'FR' or canonical), each with
  // its sub-brand names — drives the Brand Name select and restricts the
  // Sub Brand select per selected brand. Authenticated (not admin-gated).
  getBrandOptions: async (category?: string): Promise<{ brands: BrandOption[] }> => {
    const response = await api.get('/products/brand-options', { params: { category } });
    return response.data as { brands: BrandOption[] };
  },

  // Whether a product of this brand goes to the website, and why not: THE
  // push gate's own answer (shopify_push.product_push_refusal -- a push-locked
  // brand, or the brand's Brand Master default). The form shows it and never
  // works it out itself.
  getWebsiteVerdict: async (
    brand: string
  ): Promise<{ brand: string; online: boolean; reason: string | null; web_page_types_enabled?: boolean }> => {
    const response = await api.get('/products/website-verdict', { params: { brand } });
    return response.data as { brand: string; online: boolean; reason: string | null; web_page_types_enabled?: boolean };
  },

  // What keeps a SAVED product off the website -- the same route, asked about
  // one product: the push gate's reasons, a photo, a selling price (`needs`)
  // and the catalogue fields it waits on (`gaps`, never the cost price).
  // needs null = could not be read.
  getWebsiteNeeds: async (
    productId: string
  ): Promise<{ needs: string[] | null; gaps: string[] }> => {
    const response = await api.get('/products/website-verdict', { params: { product_id: productId } });
    const d = response.data as { needs?: string[] | null; gaps?: string[] };
    return { needs: d.needs ?? null, gaps: d.gaps ?? [] };
  },

  // The SKU a NEW product will get, from the server's one minter
  // (product_master.build_sku) -- the form shows it before saving and never
  // builds a SKU itself. `taken`: another product already has it, so the save
  // adds a number to the end (product_master.sku_taken, the save's question).
  previewSku: async (
    category: string,
    attributes: Record<string, string>
  ): Promise<{ category: string | null; sku: string; taken?: boolean; identity_fields?: string[] }> => {
    const response = await api.post('/products/sku-preview', { category, attributes });
    // identity_fields: what decides this SKU -- the form asks again only when one moves.
    return response.data as { category: string | null; sku: string; taken?: boolean; identity_fields?: string[] };
  },

  getBrands: async (category?: string) => {
    const response = await api.get('/products/brands/list', { params: { category } });
    return response.data;
  },

  searchProducts: async (query: string, category?: string) => {
    // Backend exposes search via the list endpoint's `search` param, not a
    // dedicated /products/search route (which 404'd).
    const response = await api.get('/products', { params: { search: query, category } });
    return response.data;
  },

  // Live "similar products" check for the Add-Product form (dup-detect
  // Phase 2). ABORTABLE: pass an AbortSignal so the as-you-type caller can
  // cancel the in-flight request on every keystroke (useSimilarProducts).
  // `category` accepts the FE picker code (SG/FR/...) — the backend resolves
  // it through the canonical alias table. Import this DIRECTLY from this
  // module (not the api barrel) — the barrel re-export fails for new methods
  // (TS2614).
  getSimilarProducts: async (
    // The category and the form's attributes as typed: the server keys them
    // with the create door's own identity rule.
    params: { category: string; [attribute: string]: string },
    signal?: AbortSignal
  ): Promise<SimilarProductsResponse> => {
    const response = await api.get('/products/similar', { params, signal });
    return response.data as SimilarProductsResponse;
  },

  // ---- Model families (G1, owner 2026-10-18) ----
  getFamily: async (productId: string): Promise<ProductFamily> => {
    const response = await api.get(`/products/${encodeURIComponent(productId)}/family`);
    return response.data as ProductFamily;
  },

  /** Catalogue review's "Link to model": no leadId = the model's own lead. */
  linkToModel: async (productId: string, leadId?: string) => {
    const response = await api.post(`/products/${encodeURIComponent(productId)}/link-to-model`, {
      lead_id: leadId ?? null,
    });
    return response.data;
  },

  unlinkFromModel: async (productId: string) => {
    const response = await api.post(`/products/${encodeURIComponent(productId)}/unlink-from-model`);
    return response.data;
  },

  createProduct: async (data: CreateProductPayload) => {
    // The duplicate 409 returns a STRUCTURED detail ({message, code, existing})
    // that the shared axios error interceptor would flatten into a generic
    // string Error (same problem approvals.ts documents). THIS call alone lets
    // the 409 through validateStatus so the payload survives intact and is
    // re-thrown as a typed DuplicateProductError the Add-Product form can
    // branch on (duplicate-rescue popup). Every other status keeps the normal
    // interceptor path unchanged (retries, 401 logout, flattened messages).
    const response = await api.post('/products', data, {
      validateStatus: (s) => (s >= 200 && s < 300) || s === 409,
    });
    if (response.status === 409) {
      const detail = (response.data as { detail?: unknown } | null | undefined)
        ?.detail;
      const d = (detail && typeof detail === 'object' ? detail : {}) as {
        message?: string;
        code?: string;
        existing?: DuplicateProductInfo;
      };
      throw new DuplicateProductError(
        d.message ||
          (typeof detail === 'string'
            ? detail
            : 'A product with this identity already exists.'),
        d.existing || {},
        d.code === 'NEAR_DUPLICATE' ? 'NEAR_DUPLICATE' : 'DUPLICATE_PRODUCT',
      );
    }
    return response.data;
  },

  // AI product description (Add-Product form "Auto-fill with AI" button).
  // POSTs the category + all FILLED attribute values; the backend drafts a
  // short retail description. status: 'GENERATED' carries a description;
  // anything else (e.g. 'FAILED_NO_KEY' = Anthropic key not configured in
  // Settings) is surfaced to the operator as a toast — generation NEVER
  // blocks saving the product. Import this DIRECTLY from this module (not
  // the api barrel) — the barrel re-export fails for new methods (TS2614).
  generateDescription: async (payload: {
    category: string;
    attributes: Record<string, string>;
    max_length?: number;
  }): Promise<GenerateDescriptionResponse> => {
    // LLM round-trip can exceed the global 10s timeout.
    const response = await api.post('/products/generate-description', payload, {
      timeout: 60000,
    });
    return response.data as GenerateDescriptionResponse;
  },

  // Suggested colour name from photo 1 (never writes; Accept saves it through
  // the normal product save). A vision round-trip can exceed the 10s default;
  // the browser waits longer than the server's 60s model timeout.
  suggestColourName: async (payload: {
    product_id?: string;
    catalog_id?: string;
    image_url?: string;
    category?: string;
    attributes?: Record<string, string>;
  }): Promise<SuggestColourNameResponse> => {
    const response = await api.post('/products/suggest-colour-name', payload, { timeout: 90000 });
    return response.data as SuggestColourNameResponse;
  },

  // Upload a single product image (multipart). Persists the bytes durably on the
  // backend (GridFS) and returns a stable, self-hosted URL to embed in the
  // product `images` array. Import this DIRECTLY from this module (not the api
  // barrel) — the barrel re-export fails to resolve for new methods (TS2614).
  uploadProductImage: async (file: File): Promise<UploadedProductImage> => {
    const formData = new FormData();
    formData.append('file', file);
    const response = await api.post('/products/image', formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
      // Phone photos over store Wi-Fi can exceed the global 10s timeout.
      timeout: 60000,
    });
    const data = response.data as UploadedProductImage;
    // Absolutize: the deployed FE is on a different origin than the API, so a
    // relative url would render (and be stored) as a broken image.
    return { ...data, url: resolveApiAssetUrl(data.url) };
  },

  // RE-HOST an external image URL (a brand-site photo): the backend
  // copies the bytes into OUR file store via an SSRF-hardened server-side
  // fetch, so the product never depends on the brand site keeping the file.
  // Same response shape as uploadProductImage, with a stable internal url.
  rehostProductImage: async (url: string): Promise<UploadedProductImage> => {
    const response = await api.post('/products/image/from-url', { url }, { timeout: 60000 });
    const data = response.data as UploadedProductImage;
    return { ...data, url: resolveApiAssetUrl(data.url) };
  },

  // Remove the background of a previously-uploaded product image and resize to
  // the catalog standard (Photoroom cut-out pipeline on the backend). The
  // ORIGINAL image is untouched — a NEW {file_id, url} is returned so the caller
  // swaps the entry it just edited. Import this DIRECTLY from this module (not
  // the api barrel) — the barrel re-export fails to resolve for new methods
  // (TS2614).
  editProductImage: async (fileId: string): Promise<{ file_id: string; url: string }> => {
    // Photoroom round-trip (fetch -> provider -> store) can exceed 10s.
    const response = await api.post(`/products/image/${fileId}/edit`, undefined, {
      timeout: 60000,
    });
    const data = response.data as { file_id: string; url: string };
    return { ...data, url: resolveApiAssetUrl(data.url) };
  },

  // Update a product through the SINGLE validated path (`PUT /products/{id}`).
  // The backend ProductUpdate schema enforces category (422) + MRP >= offer
  // and persists only modelled fields (snake_case). Use this instead of the
  // retired, unvalidated `adminProductApi.updateProduct`. `productId` is the
  // canonical product_id. All fields optional; send only what changes.
  updateProduct: async (productId: string, data: UpdateProductPayload) => {
    const response = await api.put(`/products/${productId}`, data);
    return response.data;
  },

  // Approve a product the import door brought in (POST /products/{id}/
  // approve-import): it is switched on. The server refuses it to the login
  // that imported it, and while a field other than the cost is missing.
  approveImport: async (productId: string) => {
    const response = await api.post(`/products/${encodeURIComponent(productId)}/approve-import`);
    return response.data as {
      product_id: string;
      sku?: string;
      is_active?: boolean;
      catalog_status?: string;
    };
  },


};

// Response of POST /products/suggest-colour-name (`message` explains a non-SUGGESTED status).
export interface SuggestColourNameResponse {
  status: 'SUGGESTED' | 'NO_PHOTO' | 'FAILED_NO_KEY' | 'FAILED_GENERATION';
  suggestion: string;
  message?: string;
}

// Response of POST /products/generate-description. `description` is present
// when status === 'GENERATED'; `message` (when present) is an operator-facing
// explanation for non-generated statuses.
export interface GenerateDescriptionResponse {
  description?: string;
  status: string;
  message?: string;
}

// ============================================================================
// Bulk pricing / offers API  (v2 Pricing & Offers screen)
// ----------------------------------------------------------------------------
// Dry-run-first + cap-enforced. The backend returns per-row before/after plus
// a per-row cap classification; the UI previews on dry-run then commits the
// valid rows. Import this DIRECTLY from this module (not the api barrel).

export interface BulkScope {
  category?: string;
  brand?: string;
  store_id?: string;
  limit?: number;
  // L1-F47: an Apply names every previewed row and the prices it showed.
  expected?: BulkReviewedRow[];
}

export interface BulkReviewedRow {
  product_id: string;
  mrp: number;
  offer_price: number;
  // D94: the row's version in the preview; a row written since is left alone.
  version: string;
}

export interface BulkRowResult {
  product_id: string;
  sku?: string;
  brand?: string;
  model?: string;
  category?: string;
  discount_category?: string;
  // bulk-price returns old_mrp/new_mrp; bulk-offer returns mrp.
  old_mrp?: number;
  new_mrp?: number;
  mrp?: number;
  old_offer_price: number;
  new_offer_price: number;
  effective_cap_pct: number;
  implied_discount_pct: number;
  ok: boolean;
  reason: string | null;
  message: string | null;
  changed: boolean;
  applied?: boolean;
  // An earlier Apply of the same preview already saved this row.
  already_applied?: boolean;
  // Applied rows only: false = billing price saved, website copy not updated.
  website_synced?: boolean;
  // When a bulk Apply moved this row's price in the last hour (UTC ISO), else null.
  recent_bulk_change_at?: string | null;
  // D94: the row's version; an Apply sends it back with the reviewed row.
  version?: string;
}

export interface BulkSummary {
  operation: string;
  store_id?: string | null;
  category?: string | null;
  brand?: string | null;
  reason?: string | null;
  applied: boolean;
  counts: {
    total: number; valid: number; violations: number; unchanged: number; already_applied?: number;
    // D94: rows written by someone since the preview, left alone by the Apply.
    changed_since_preview?: number;
  };
  committed: number;
  website_failed?: number;
  [k: string]: unknown;
}

export interface BulkResponse {
  dry_run: boolean;
  summary: BulkSummary;
  rows: BulkRowResult[];
}

export interface BulkPricePayload extends BulkScope {
  mode: 'PERCENT' | 'FLAT';
  target: 'OFFER' | 'MRP' | 'BOTH';
  amount: number;
  apply?: boolean;
  reason?: string;
}

export interface BulkOfferPayload extends BulkScope {
  action: 'SET' | 'CLEAR';
  discount_percent?: number;
  offer_price?: number;
  apply?: boolean;
  reason?: string;
}

export const pricingApi = {
  bulkPrice: async (payload: BulkPricePayload): Promise<BulkResponse> => {
    const response = await api.post('/products/bulk-price', payload);
    return response.data;
  },

  bulkOffer: async (payload: BulkOfferPayload): Promise<BulkResponse> => {
    const response = await api.post('/products/bulk-offer', payload);
    return response.data;
  },
};

// ============================================================================
// Categories are a FIXED reference (CATEGORY_DEFINITIONS) that drives GST via
// the HSN/GST master -- there is no category CRUD. The old adminCategoryApi
// (/admin/categories writer) was removed: it had zero consumers and was a
// confusing duplicate source for category + GST data.
// ============================================================================

// ============================================================================
// Admin API - Brand Master
// ============================================================================

export const adminBrandApi = {
  getBrands: async (params?: { category?: string; tier?: string }) => {
    const response = await api.get('/admin/brands', { params });
    return response.data;
  },

  getBrand: async (brandId: string) => {
    const response = await api.get(`/admin/brands/${brandId}`);
    return response.data;
  },

  createBrand: async (data: {
    name: string;
    code: string;
    categories: string[];
    tier: 'MASS' | 'PREMIUM' | 'LUXURY';
    warranty?: number;
    description?: string;
    status?: string;
    /** Whether this brand's products go to the website (D6; the push gate reads it live). */
    sync_to_shopify_default?: boolean;
    /** SUPERADMIN-only hard block (the server 403s anyone else changing it). */
    never_sell_online?: boolean;
  }) => {
    const response = await api.post('/admin/brands', data);
    return response.data;
  },

  updateBrand: async (brandId: string, data: Partial<{
    name: string;
    code: string;
    categories: string[];
    tier: string;
    warranty: number;
    description: string;
    status: string;
    sync_to_shopify_default: boolean;
    never_sell_online: boolean;
  }>) => {
    const response = await api.put(`/admin/brands/${brandId}`, data);
    return response.data;
  },

  deleteBrand: async (brandId: string) => {
    const response = await api.delete(`/admin/brands/${brandId}`);
    return response.data;
  },

  // Sub-brands
  getSubbrands: async (brandId: string) => {
    const response = await api.get(`/admin/brands/${brandId}/subbrands`);
    return response.data;
  },

  createSubbrand: async (brandId: string, data: {
    name: string;
    code: string;
    description?: string;
  }) => {
    const response = await api.post(`/admin/brands/${brandId}/subbrands`, data);
    return response.data;
  },

  deleteSubbrand: async (brandId: string, subbrandId: string) => {
    const response = await api.delete(`/admin/brands/${brandId}/subbrands/${subbrandId}`);
    return response.data;
  },
};

// ============================================================================
// Admin API - Lens Master
// ============================================================================

// L1-F07: the server keys each Lens Master row by brand_id / index_id /
// coating_id / addon_id and stores an index's label in `description`. Every
// screen read `.id` / `.name`, so rename/delete hit `/undefined`. Give each
// row the generic `id` (and an index its `name`) here, once, for all readers.
type LensRow = Record<string, unknown>;
// Returns the same loose shape axios gave the callers before (any).
// eslint-disable-next-line @typescript-eslint/no-explicit-any
const withLensIds = (data: unknown, listKey: string, idKey: string): any => {
  const rows = (Array.isArray(data) ? data : (data as Record<string, unknown>)?.[listKey]) as LensRow[] | undefined;
  const norm = (rows || []).map((r) => ({
    ...r,
    id: r.id ?? r[idKey],
    ...(listKey === 'indices' ? { name: r.name ?? r.description ?? '' } : {}),
  }));
  return { ...(Array.isArray(data) ? {} : (data as object)), [listKey]: norm };
};

export const adminLensApi = {
  // Lens Brands
  getLensBrands: async () => {
    const response = await api.get('/admin/lens/brands');
    return withLensIds(response.data, 'brands', 'brand_id');
  },

  createLensBrand: async (data: { name: string; code: string; tier?: string }) => {
    const response = await api.post('/admin/lens/brands', data);
    return response.data;
  },

  updateLensBrand: async (brandId: string, data: Partial<{ name: string; code: string; tier: string }>) => {
    const response = await api.put(`/admin/lens/brands/${brandId}`, data);
    return response.data;
  },

  deleteLensBrand: async (brandId: string) => {
    const response = await api.delete(`/admin/lens/brands/${brandId}`);
    return response.data;
  },

  // Lens Indices
  getLensIndices: async () => {
    const response = await api.get('/admin/lens/indices');
    return withLensIds(response.data, 'indices', 'index_id');
  },

  createLensIndex: async (data: { value: string; multiplier: number; description?: string }) => {
    const response = await api.post('/admin/lens/indices', data);
    return response.data;
  },

  updateLensIndex: async (indexId: string, data: Partial<{ value: string; multiplier: number; description: string }>) => {
    const response = await api.put(`/admin/lens/indices/${indexId}`, data);
    return response.data;
  },

  deleteLensIndex: async (indexId: string) => {
    const response = await api.delete(`/admin/lens/indices/${indexId}`);
    return response.data;
  },

  // Lens Coatings
  getLensCoatings: async () => {
    const response = await api.get('/admin/lens/coatings');
    return withLensIds(response.data, 'coatings', 'coating_id');
  },

  createLensCoating: async (data: { name: string; code: string; price: number; description?: string }) => {
    const response = await api.post('/admin/lens/coatings', data);
    return response.data;
  },

  updateLensCoating: async (coatingId: string, data: Partial<{ name: string; code: string; price: number; description: string }>) => {
    const response = await api.put(`/admin/lens/coatings/${coatingId}`, data);
    return response.data;
  },

  deleteLensCoating: async (coatingId: string) => {
    const response = await api.delete(`/admin/lens/coatings/${coatingId}`);
    return response.data;
  },

  // Lens Add-ons
  getLensAddons: async () => {
    const response = await api.get('/admin/lens/addons');
    return withLensIds(response.data, 'addons', 'addon_id');
  },

  createLensAddon: async (data: { name: string; code: string; price: number; type: string; description?: string }) => {
    const response = await api.post('/admin/lens/addons', data);
    return response.data;
  },

  updateLensAddon: async (addonId: string, data: Partial<{ name: string; code: string; price: number; type: string; description: string }>) => {
    const response = await api.put(`/admin/lens/addons/${addonId}`, data);
    return response.data;
  },

  deleteLensAddon: async (addonId: string) => {
    const response = await api.delete(`/admin/lens/addons/${addonId}`);
    return response.data;
  },

  // Lens Pricing Matrix
  getLensPricing: async (brandId?: string) => {
    const response = await api.get('/admin/lens/pricing', { params: { brand_id: brandId } });
    return response.data;
  },

  setLensPricing: async (data: {
    brandId: string;
    indexId: string;
    category: string;
    basePrice: number;
  }) => {
    const response = await api.post('/admin/lens/pricing', data);
    return response.data;
  },

  // ----- Range pricing (May 2026) ------------------------------------
  // Bracket-based tier pricing (e.g. SPH 0-2.00 = ₹1,200 · 2.25-4.00 =
  // ₹1,500). Avoids the per-SKU explosion when there are 80+ Rx combos.
  // /admin/lens/pricing-ranges/quote is not called anywhere yet (the till
  // prices a made-to-order lens in LensDetailsModal).
  listLensPricingRanges: async (params?: {
    brand_id?: string;
    index_id?: string;
    category?: string;
  }) => {
    const response = await api.get('/admin/lens/pricing-ranges', { params });
    return response.data as {
      ranges: Array<{
        range_id: string;
        brand_id: string;
        index_id: string;
        category: string;
        parameter: 'sphere' | 'cylinder' | 'addition';
        min_value: number;
        max_value: number;
        base_price: number;
        is_active: boolean;
      }>;
      total: number;
    };
  },

  createLensPricingRange: async (data: {
    brand_id: string;
    index_id: string;
    category: string;
    parameter: 'sphere' | 'cylinder' | 'addition';
    min_value: number;
    max_value: number;
    base_price: number;
  }) => {
    const response = await api.post('/admin/lens/pricing-ranges', data);
    return response.data;
  },

  updateLensPricingRange: async (
    rangeId: string,
    patch: Partial<{
      min_value: number;
      max_value: number;
      base_price: number;
      is_active: boolean;
    }>,
  ) => {
    const response = await api.put(`/admin/lens/pricing-ranges/${rangeId}`, patch);
    return response.data;
  },

  deleteLensPricingRange: async (rangeId: string) => {
    const response = await api.delete(`/admin/lens/pricing-ranges/${rangeId}`);
    return response.data;
  },

  quoteLensPrice: async (input: {
    brand_id: string;
    index_id: string;
    category: string;
    sphere?: number;
    cylinder?: number;
    addition?: number;
    coatings?: string[];
  }) => {
    const response = await api.post('/admin/lens/pricing-ranges/quote', input);
    return response.data as {
      ok: boolean;
      source?: 'exact_match' | 'range_match' | 'no_pricing';
      base_price?: number;
      total?: number;
      breakdown?: {
        base_price: number;
        brand_multiplier?: number;
        index_multiplier?: number;
        coatings_subtotal?: number;
      };
      hint?: string;
    };
  },
};
