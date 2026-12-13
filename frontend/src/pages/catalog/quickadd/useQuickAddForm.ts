// ============================================================================
// Quick Add - the form itself: state, validation, submit and the loaders.
// ============================================================================
// MOVED verbatim out of QuickAddPage.tsx by the Wave 3 file diet. Nothing in
// here is new or rewritten: the same state, the same effects in the same order,
// the same handlers with the same dependency arrays. QuickAddPage now calls
// this once and hands the returned object to each block, so there is still
// exactly ONE copy of the form state - the blocks read it, they never own it.
//
// The image machinery lives next door in useProductImages (its return is
// spread into this one, so the blocks see the same flat names as before).

import { useState, useEffect, useRef, useCallback, useMemo } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import type { NavigateFunction, SetURLSearchParams } from 'react-router-dom';
import { useAuth } from '../../../context/AuthContext';
import { useUnsavedGuard, ownNavigation } from '../../../hooks/useUnsavedGuard';
import { getErrorStatus } from '../../../utils/errorHandler';
import { useToast } from '../../../context/ToastContext';
import { COST_ROLES } from '../../../components/common/CostCell';
import {
  productApi,
  DuplicateProductError,
  type DistinctAnswer,
  type DuplicateProductInfo,
  type FamilyHint,
  type SimilarProductSummary,
} from '../../../services/api/products';
// Catalog-products (imported review docs) API — DIRECT module import (TS2614).
import {
  catalogProductsApi,
  CatalogRequestError,
  type CatalogProductDoc,
  type PromoteDryRunResult,
  type ProductFlag,
} from '../../../services/api/catalog';
import {
  buildProductPayload,
  catalogDocToFormValues,
  dictionaryErrorField,
  fieldLabelFor,
  forcedHsn,
  formValuesToCatalogUpdate,
  hsnImpliesCategoryRate,
  loadCategoryRegistry,
  modelFields,
  overlayChangedFormValues,
  productToCloneValues,
  productToFormValues,
  productToVariantFormValues,
  promoteGapsToFormErrors,
  resolveHsnGst,
  type ProductDoc,
  type ProductFormValues,
  validateProductForm,
  validateReviewForm,
  variantFieldRule,
  variantFlaggedFormFields,
} from '../productAddShared';
import {
  backToQueueAddress,
  queueSort,
  readReviewQueue,
  writeReviewQueue,
  removeFromReviewQueue,
  EDIT_QUEUE_KEY,
  editListAddress,
  clearReviewQueue,
  type ReviewQueueStash,
} from '../reviewQueue';
import { IDENTITY_DEBOUNCE_MS, answerStillHolds, typedAttributes } from '../identityAnswer';
import { useSimilarProducts } from '../useSimilarProducts';
import { existingProductPath, sectionOfError, type EditMode, type SectionId } from './shared';
import { useProductImages } from './useProductImages';
import { ApiError } from '../../../services/api/client';
import { copyableSpecs, softWarnings as buildSoftWarnings } from './formHelpers';
import { reorderApi } from '../../../services/api/inventory';
import { resolveGstRate } from '../../../constants/gstRuntime';
import { REORDER_LEVEL_ROLES } from '../../inventory/inventoryRoles';
import { PURCHASE_ROLES } from '../../purchase/purchaseRoles';
import { typedLevel, levelText, isLevelInputValid, LEVEL_INPUT_ERROR } from '../../../utils/reorderLevel';

export function useQuickAddForm() {
  const { hasRole, user } = useAuth();
  const toast = useToast();
  // D51: `routerNavigate` / `routerSetSearchParams` are staff exits the
  // unsaved-work guard asks about (the page's buttons, a toast action).
  // `navigate` / `setSearchParams` below are this form's OWN moves: after a
  // successful save, after its own Skip / Cancel question, the duplicate
  // popup's / exact-match hint's "open the existing one" and a sibling chip
  // (each asks first via editLeaveOk while the form holds unsaved work, a new
  // product included -- D89), or an address rewrite while loading.
  const routerNavigate = useNavigate();
  const [searchParams, routerSetSearchParams] = useSearchParams();
  const navigate = useCallback(
    ((...a: Parameters<NavigateFunction>) =>
      ownNavigation(() => routerNavigate(...(a as unknown as [string])))) as NavigateFunction,
    [routerNavigate],
  );
  const setSearchParams = useCallback<SetURLSearchParams>(
    (...a) => ownNavigation(() => routerSetSearchParams(...a)),
    [routerSetSearchParams],
  );

  // ---- Form state (mirrors the wizard's fields exactly) --------------------
  const [selectedCategory, setSelectedCategory] = useState<string>('');
  // CAT-04 / D51: the new-product form as it stood when last blank / seeded
  // (a variant prefill, Save + New's kept brand) -- typed work differs from it.
  const [createBaseline, setCreateBaseline] = useState<string | null>(null);
  const [attributes, setAttributes] = useState<Record<string, string>>({});
  const [description, setDescription] = useState('');
  const [hsnCode, setHsnCode] = useState('');
  const [gstRate, setGstRate] = useState('18');
  // A deliberate HSN pick in Advanced (not the category autofill) is typed
  // work on a new form (D89(1)); cleared whenever the form is reset / seeded.
  const [hsnPicked, setHsnPicked] = useState(false);
  const pickHsnCode = useCallback((v: string) => {
    setHsnCode(v);
    setHsnPicked(true);
  }, []);
  const [weight, setWeight] = useState('');

  // Pricing
  const [mrp, setMrp] = useState('');
  const [offerPrice, setOfferPrice] = useState('');
  const [costPrice, setCostPrice] = useState('');
  const [discountCategory, setDiscountCategory] = useState('');

  // Inventory. Stock is added via Goods Receipt (GRN), and both the SKU and our
  // internal barcode are auto-assigned (SKU at create, barcode at GRN) — there
  // is no manual quantity or barcode entry here. Only the reorder level is set:
  // the level at the user's active shop ('' = not set), written only by the
  // roles that may set a shop's level (a catalogue manager has none to set).
  const [reorderLevel, setReorderLevel] = useState('');
  // The browser's verdict on malformed number text (its value reads as '').
  const [reorderBadInput, setReorderBadInput] = useState(false);
  const reorderShop = user?.activeStoreId || '';
  const canSetReorderLevel = !!reorderShop && hasRole(REORDER_LEVEL_ROLES);
  // Edit mode: the product's per-shop levels as loaded. The field shows the
  // ACTIVE shop's (an effect, not the loader: the signed-in user -- and so
  // the shop -- can arrive after the product does on a fresh page load).
  const [editLevels, setEditLevels] = useState<Record<string, unknown> | null>(null);
  // The attributes the product being edited (?edit=) holds as stored: a
  // value already on it stays valid even when it is not in today's list
  // (formModel.offListMessage) and shows as "<value> (current)".
  const [editStoredAttrs, setEditStoredAttrs] = useState<Record<string, string> | null>(null);
  useEffect(() => {
    if (editLevels) setReorderLevel(levelText(editLevels[reorderShop]));
  }, [editLevels, reorderShop]);

  // Product images (Part 1): self-hosted URLs returned by the upload endpoint.
  const [images, setImages] = useState<string[]>([]);
  // Upload / remove / remove-background, in their own module. Created up here
  // so every door that moves the form to another product can abandon a photo
  // still uploading for the last one (discardPending, CAT-01).
  const imageCtl = useProductImages(setImages);
  const { discardPending } = imageCtl;
  // A photo still uploading or being cleaned: no save door may run until it
  // settles, or the save goes without it (L1-F45 / CAT-01).
  const imagesBusy = imageCtl.uploadingImages || imageCtl.editingImages.size > 0;
  const IMAGES_BUSY_MSG = 'A photo is still uploading. Wait for it to finish, then save.';
  // CAT-04 / D51: the form's OWN doors that swap the open product for another
  // (a similar-products sibling chip, the exact-match "Open it", the duplicate
  // popup's two buttons) bypass the shared guard, so while the form holds
  // unsaved work (edit, review or a new product) they ask the same leave
  // question first. Set once the dirty flags are known below.
  const editLeaveOk = useRef<() => boolean>(() => true);

  // UI state
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [errors, setErrors] = useState<Record<string, string>>({});
  // HSN / GST / weight open by default: they auto-fill from the category, so the
  // operator sees + can tweak them without the extra "Advanced" click.
  const [showAdvanced, setShowAdvanced] = useState(true);
  const [openSections, setOpenSections] = useState<Record<SectionId, boolean>>({
    identity: true,
    pricing: true,
    inventory: true,
  });

  // ---- Clone popover state (the header's Templates button) -----------------
  const [templatesOpen, setTemplatesOpen] = useState(false);
  const [cloneSku, setCloneSku] = useState('');
  const [cloning, setCloning] = useState(false);

  // ---- Duplicate rescue + variant mode (Phase 1) ----------------------------
  // dupInfo != null -> the rescue popup is open (the form behind stays fully
  // intact). variantCtx != null -> the form is in VARIANT MODE: adding a new
  // colour/size of an existing model, with brand/model locked, the copied
  // sizes + prices amber-flagged until touched, and a save STREAK that keeps
  // the model-level fields for the next sibling.
  const [dupInfo, setDupInfo] = useState<DuplicateProductInfo | null>(null);
  const [dupBusy, setDupBusy] = useState(false);
  // 409 NEAR_DUPLICATE (owner 2026-11-01): the popup asks "Is this the same
  // product?" -- the same model written differently, same colour + size.
  const [dupMaybe, setDupMaybe] = useState(false);
  // "It's a different product" answers (reason required), sent with the save
  // as distinct_from. A ref too, so the save sent right after an answer
  // carries it.
  const distinctRef = useRef<DistinctAnswer[]>([]);
  const [distinctAnswers, setDistinctAnswers] = useState<DistinctAnswer[]>([]);
  const markDifferent = useCallback((productIds: string[], reason: string) => {
    const next = [
      ...distinctRef.current.filter((a) => !productIds.includes(a.product_id)),
      ...productIds.map((product_id) => ({ product_id, reason })),
    ];
    distinctRef.current = next;
    setDistinctAnswers(next);
  }, []);
  const clearDifferent = useCallback(() => {
    distinctRef.current = [];
    setDistinctAnswers([]);
  }, []);
  const answeredIds = useMemo(() => new Set(distinctAnswers.map((a) => a.product_id)), [distinctAnswers]);
  // The last Save pressed: "It's a different product" in the popup sends it again.
  const lastSubmitRef = useRef<{ saveAndNew: boolean; thenNext: boolean }>({ saveAndNew: false, thenNext: false });
  const [variantCtx, setVariantCtx] = useState<{
    sourceProductId: string;
    /** G1: the model's lead -- the save sends it as variant_of. */
    leadId: string;
    /** G1: the model as the similar-products lookup counted it (banner). */
    family: FamilyHint | null;
    sourceSku: string;
    sourceLabel: string;
    locked: Set<string>;
    sourceImages: string[];
    firstClearedField: string | null;
    dictionaryNote: string;
    /** The MRP of the colour it was started from (the soft price hint). */
    modelMrp: string;
  } | null>(null);
  // G1 model families: the latest model the typed brand + model joins on
  // Save (GET /products/similar `family`), and the model the cataloguer said
  // this is NOT ('This is a different model') -- never re-joined automatically.
  const [familyHint, setFamilyHint] = useState<FamilyHint | null>(null);
  const [optedOutLeadId, setOptedOutLeadId] = useState<string | null>(null);
  // Copied-but-unconfirmed fields (attribute names + form-level keys like
  // 'mrp'/'offer_price'). Amber ring until the operator touches the field.
  const [flaggedFields, setFlaggedFields] = useState<Set<string>>(new Set());

  // ---- EDIT modes (Catalog Manager drawer -> ?edit=<id> / ?review=<id>) ----
  // kind='spine' (was `editingId`): handleSubmit issues ONE PUT /products/{id}
  // instead of a create: SKU/barcode/category are identity (read-only),
  // reorder_point rides inside the same PUT, and the dup-rescue popup can't
  // trigger (only createProduct throws DuplicateProductError). Success returns
  // the owner to the Catalog Manager with the drawer re-opened (?focus=<id>).
  // kind='catalog': the full-page review editor over an imported doc — its own
  // submit fork (handleReviewSave/handleReviewApprove) + the ReviewQueueBar.
  const [editMode, setEditMode] = useState<EditMode>(null);
  const isReviewMode = editMode?.kind === 'catalog';
  // "It's a different product" answers belong to the product being worked on:
  // every switch of it (another ?edit= id, Skip / next, review, a variant or
  // 'New model') drops them, so one product's answer is never sent with
  // another's save.
  const editKey = editMode ? `${editMode.kind}:${editMode.id}` : '';
  const variantKey = variantCtx?.sourceProductId ?? '';
  // ...and to the model as typed: an answer given on RB4340 must not ride a
  // save retyped to RB5228 (the server refuses it with a 400 and the panel
  // that took the answer is hidden, so the form could never save).
  const answerModelKey = JSON.stringify([
    selectedCategory,
    attributes.brand_name ?? '',
    attributes.model_no ?? '',
    attributes.model_name ?? '',
  ]);
  useEffect(() => {
    clearDifferent();
  }, [editKey, variantKey, answerModelKey, clearDifferent]);

  // ---- Review-mode state (?review=<id>) -------------------------------------
  // The loaded doc + the form values as loaded/last-saved — the diff base for
  // the save payload and the dirty check.
  const [reviewSnapshot, setReviewSnapshot] = useState<{
    doc: CatalogProductDoc;
    values: ProductFormValues;
  } | null>(null);
  // What the product being edited holds as stored (?edit= its spine, ?review=
  // its catalogue doc as loaded); undefined for a new product.
  const storedAttributes = useMemo<Record<string, string> | undefined>(
    () =>
      editMode?.kind === 'spine'
        ? editStoredAttrs ?? undefined
        : editMode?.kind === 'catalog'
          ? reviewSnapshot?.values.attributes
          : undefined,
    [editMode, editStoredAttrs, reviewSnapshot],
  );
  const [reviewDry, setReviewDry] = useState<PromoteDryRunResult | null>(null);
  const [reviewDryLoading, setReviewDryLoading] = useState(false);
  const [reviewApproving, setReviewApproving] = useState(false);
  // Queue position ("Item N of M") from the sessionStorage stash; null when
  // deep-linked with no stash context.
  const [queuePos, setQueuePos] = useState<{ n: number; m: number; hasPrev: boolean } | null>(
    null
  );
  // Terminal state: nothing left to review (friendly panel, never an error).
  const [queueClear, setQueueClear] = useState(false);
  // The CURRENT ?review id, kept in sync synchronously by the loader effect.
  // Post-await continuations (save/approve) check it so a slow response for
  // item A can never stomp item B's form/snapshot after Alt+Arrow navigation.
  const reviewIdRef = useRef<string | null>(null);
  // Review-only editable fields: display name (PUT `name` -> name+title) and
  // governed tags (PUT `tags`).
  const [displayName, setDisplayName] = useState('');
  const [reviewTags, setReviewTags] = useState<string[]>([]);

  const firstFieldRef = useRef<HTMLSelectElement | HTMLInputElement | null>(null);
  // Bump on registry load so the field list (required markers sourced from the
  // canonical server registry) re-renders once it arrives.
  const [registryReady, setRegistryReady] = useState(false);
  // Brand Master projection for the selected category: brand name -> its
  // sub-brand names. Drives the per-brand Sub Brand select (a brand with no
  // sub-brands keeps the field free-form). Fail-soft {}.
  const [subbrandsByBrand, setSubbrandsByBrand] = useState<Record<string, string[]>>({});
  // Brand name -> Brand Master tier (MASS/PREMIUM/LUXURY). The discount band
  // is no longer picked per product — the backend derives it from this tier
  // (category force wins); shown read-only in the Review.
  const [brandTiers, setBrandTiers] = useState<Record<string, string>>({});
  // Whether the typed brand goes to the website, and why not (D6), shown
  // read-only: THE push gate's own verdict (GET /products/website-verdict ->
  // shopify_push.product_push_refusal: a push-locked brand, or the brand's
  // Brand Master default), never worked out here, so the line cannot disagree
  // with the push. undefined = being asked; null = could not be asked.
  // The last product saved in this session (Save + New): 'Copy specs from
  // last product' fills from it, and its website line reads its id.
  const [lastSaved, setLastSaved] = useState<{
    id: string; sku: string; category: string; attributes: Record<string, string>;
  } | null>(null);
  // What keeps the SAVED product off the website (the push gate's own list,
  // GET /products/website-verdict?product_id=): the product being edited, or
  // in Add the one just saved. undefined = not asked / being asked.
  const needsId = editMode?.kind === 'spine' ? editMode.id : editMode ? '' : lastSaved?.id || '';
  const [websiteNeeds, setWebsiteNeeds] = useState<
    { needs: string[] | null; gaps: string[]; sku: string } | undefined
  >(undefined);
  useEffect(() => {
    setWebsiteNeeds(undefined);
    if (!needsId) return;
    let alive = true;
    const sku = editMode?.kind === 'spine' ? '' : lastSaved?.sku || '';
    // Promise.resolve first: a read that throws at once is a failed read too.
    Promise.resolve()
      .then(() => productApi.getWebsiteNeeds(needsId))
      .then((r) => {
        if (!alive) return;
        // Anything but a list reads as 'could not be checked', never 'ready'.
        setWebsiteNeeds({
          needs: Array.isArray(r?.needs) ? r.needs : null,
          gaps: Array.isArray(r?.gaps) ? r.gaps : [],
          sku,
        });
      })
      .catch(() => { if (alive) setWebsiteNeeds({ needs: null, gaps: [], sku }); });
    return () => { alive = false; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [needsId]);
  const [websiteVerdict, setWebsiteVerdict] = useState<
    { online: boolean; reason: string | null; web_page_types_enabled?: boolean } | null | undefined
  >(undefined);
  const verdictBrand = String(attributes.brand_name || '').trim();
  useEffect(() => {
    setWebsiteVerdict(undefined);
    if (!verdictBrand) return;
    let alive = true;
    const t = window.setTimeout(() => {
      productApi
        .getWebsiteVerdict(verdictBrand)
        .then((r) => { if (alive) setWebsiteVerdict({ online: r.online === true, reason: r.reason ?? null, web_page_types_enabled: r.web_page_types_enabled === true }); })
        .catch(() => { if (alive) setWebsiteVerdict(null); });
    }, 300);
    return () => { alive = false; window.clearTimeout(t); };
  }, [verdictBrand]);

  // Load the canonical category field registry once (shared module cache). The
  // required/optional flags the form renders + validates derive from it so they
  // match the server create gate. Fail-soft: a fetch error leaves the local
  // CATEGORY_FIELDS fallback flags in place.
  useEffect(() => {
    let alive = true;
    loadCategoryRegistry()
      .then(() => { if (alive) setRegistryReady(true); })
      .catch(() => { /* fall back to local required flags */ });
    return () => { alive = false; };
  }, []);

  // When a template/clone is loaded we set category AND an explicit HSN/GST.
  // This flag tells the category-change autofill below to skip exactly one
  // cycle so the loaded HSN/GST (which may be a 6-digit / overridden value)
  // isn't immediately clobbered by the category default.
  const skipHsnAutofillRef = useRef(false);

  // Auto-fill HSN + GST when category (or 4/6-digit toggle) changes — same
  // behaviour as the wizard's useEffect. REVIEW MODE applies NO local HSN/GST
  // overwrite on a category change: the diff-only save omits the untouched
  // pair, so the SERVER's category-change re-derivation wins (a hint chip by
  // the picker says so); the re-derived values re-seed from the PUT response.
  useEffect(() => {
    if (skipHsnAutofillRef.current) {
      skipHsnAutofillRef.current = false;
      return;
    }
    if (isReviewMode) return;
    if (selectedCategory) {
      const { hsnCode: hc, gstRate: gr } = resolveHsnGst(selectedCategory);
      if (hc) setHsnCode(hc);
      setGstRate(gr);
    }
  }, [selectedCategory, isReviewMode]);

  // Clip-on sets (D156): the server forces HSN 900410 on a frame with its
  // clip(s) in the box or a Clip-On accessory whatever is typed, so the form
  // shows it (and its rate); switching it off puts the category's back.
  const clipHsn = forcedHsn(selectedCategory, attributes);
  const clipHsnRef = useRef(clipHsn);
  useEffect(() => {
    const was = clipHsnRef.current;
    clipHsnRef.current = clipHsn;
    if (isReviewMode || clipHsn === was) return;
    if (clipHsn) {
      setHsnCode(clipHsn);
      setGstRate(String(resolveGstRate(selectedCategory, clipHsn)));
    } else if (selectedCategory) {
      const { hsnCode: hc, gstRate: gr } = resolveHsnGst(selectedCategory);
      if (hc) setHsnCode(hc);
      setGstRate(gr);
    }
  }, [clipHsn, selectedCategory, isReviewMode]);

  // Does the HSN on the form still imply the rate the form is showing?
  // The rule itself lives in domain/catalog/productAdd/formModel.ts
  // (hsnImpliesCategoryRate), where it can be tested without standing this
  // whole page up.
  const hsnMatchesCategory = useMemo(
    () => hsnImpliesCategoryRate(selectedCategory, hsnCode),
    [hsnCode, selectedCategory],
  );

  // Keyboard-first: when a category is picked, move focus to the first
  // category field so the user can start typing without reaching for the mouse.
  useEffect(() => {
    if (!selectedCategory) return;
    const t = window.setTimeout(() => firstFieldRef.current?.focus(), 60);
    return () => window.clearTimeout(t);
  }, [selectedCategory]);

  // Load the Brand Master projection (brand -> sub-brands) for the selected
  // category so the Sub Brand field can restrict to the chosen brand's
  // sub-brands. Fail-soft: any error just leaves subbrand free-form.
  useEffect(() => {
    if (!selectedCategory) {
      setSubbrandsByBrand({});
      setBrandTiers({});
      return;
    }
    let alive = true;
    productApi
      .getBrandOptions(selectedCategory)
      .then((r) => {
        if (!alive) return;
        const map: Record<string, string[]> = {};
        const tiers: Record<string, string> = {};
        (r.brands || []).forEach((b) => {
          if (b?.name) {
            map[b.name] = Array.isArray(b.subbrands) ? b.subbrands : [];
            if (b.tier) tiers[b.name] = b.tier;
          }
        });
        setSubbrandsByBrand(map);
        setBrandTiers(tiers);
      })
      .catch(() => { /* free-form fallback */ });
    return () => { alive = false; };
  }, [selectedCategory]);

  // F13/D5: the readable SKU a NEW product will get, previewed from the
  // server's one minter (POST /products/sku-preview, product_master.build_sku,
  // the function the save mints with) as soon as anything is typed -- every
  // category, Optical Lens (no model) included. Never built here. Edit/review
  // keep their existing SKU. A SKU another product has (an edit moves a
  // product's identity but never its SKU) is shown as the save mints it: with
  // a number added to the end.
  const [skuPreview, setSkuPreview] = useState('');
  // Asked again only when a field that decides the SKU moves: the server
  // names them with its answer (identity_fields, read off build_sku's own
  // identity_parts -- no list of them is kept here), the same rule the
  // similar-products strip keeps its answer by. Was: every keystroke in any
  // field (4,185 calls in 20 days). An older server without identity_fields
  // is asked on every change, as before.
  const skuAskedRef = useRef<{ category: string; typed: Record<string, string>; decides?: string[] } | null>(null);
  const skuTypedKey = JSON.stringify(typedAttributes(attributes));
  useEffect(() => {
    const typed = JSON.parse(skuTypedKey) as Record<string, string>;
    if (editMode || !selectedCategory || Object.keys(typed).length === 0) {
      skuAskedRef.current = null;
      setSkuPreview('');
      return;
    }
    const asked = skuAskedRef.current;
    if (asked && answerStillHolds(asked, asked.decides, selectedCategory, typed)) return;
    let alive = true;
    const t = window.setTimeout(() => {
      productApi
        .previewSku(selectedCategory, attributes)
        .then((r) => {
          if (!alive) return;
          skuAskedRef.current = { category: selectedCategory, typed, decides: r?.identity_fields };
          setSkuPreview(!r?.sku ? '' : r.taken ? `${r.sku}-<number> (${r.sku} is in use)` : r.sku);
        })
        .catch(() => { if (alive) setSkuPreview(''); });
    }, IDENTITY_DEBOUNCE_MS);
    return () => { alive = false; window.clearTimeout(t); };
    // `attributes` is read through skuTypedKey (its typed values).
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [editMode, selectedCategory, skuTypedKey]);

  const canAddProduct = hasRole(['SUPERADMIN', 'ADMIN', 'CATALOG_MANAGER']);
  // Cost price + margin are what we pay: CostCell's COST_ROLES only (owner
  // ruling 2026-10-12) -- the catalogue manager's form has no cost box (the
  // cost comes at acceptance, owner 09-28).
  const canSeeCost = hasRole(COST_ROLES);

  const currentValues = useCallback(
    (): ProductFormValues => ({
      category: selectedCategory,
      attributes,
      description,
      hsnCode,
      gstRate,
      weight,
      mrp,
      offerPrice,
      costPrice,
      discountCategory,
      images,
      // Review-mode extras (ignored by buildProductPayload / create doors).
      name: displayName,
      tags: reviewTags,
    }),
    [
      selectedCategory, attributes, description, hsnCode, gstRate, weight, mrp,
      offerPrice, costPrice, discountCategory,
      images, displayName, reviewTags,
    ]
  );

  // Reset the form. `keepIdentity` (used by Save + New) keeps category, brand
  // and the reorder level so the next variant of the same product is fast to
  // enter (F68).
  const resetForm = useCallback(
    (keepIdentity: boolean) => {
      const keptBrand = attributes.brand_name;
      setAttributes(keepIdentity && keptBrand ? { brand_name: keptBrand } : {});
      if (!keepIdentity) setSelectedCategory('');
      setDescription('');
      setWeight('');
      setMrp('');
      setOfferPrice('');
      setCostPrice('');
      setDiscountCategory('');
      // Save + New keeps the level just typed (F68); a full reset clears it.
      if (!keepIdentity) setReorderLevel('');
      setReorderBadInput(false);
      setEditLevels(null);
      setImages([]);
      setErrors({});
      setDisplayName('');
      setReviewTags([]);
      setHsnPicked(false);
      clearDifferent();
      discardPending();
      setCreateBaseline(null);
    },
    [attributes.brand_name, clearDifferent, discardPending]
  );

  // Apply a ProductFormValues blob to every form field. The inverse of
  // currentValues(); used by "clone product" and the other prefills. Does
  // NOT touch the SKU/barcode/qty
  // (inventory) fields — a loaded shape is a starting point, not a real SKU.
  const applyFormValues = useCallback((v: ProductFormValues) => {
    // Preserve the loaded HSN/GST: skip the next category-driven autofill so a
    // saved 6-digit / overridden HSN survives. If the blob has no HSN, let the
    // autofill run so the category default still fills in.
    if (v.hsnCode) skipHsnAutofillRef.current = true;
    setSelectedCategory(v.category || '');
    setAttributes(v.attributes || {});
    setDescription(v.description || '');
    setHsnCode(v.hsnCode || '');
    setGstRate(v.gstRate || '18');
    setHsnPicked(false);
    setWeight(v.weight || '');
    setMrp(v.mrp || '');
    setOfferPrice(v.offerPrice || '');
    setCostPrice(v.costPrice || '');
    setDiscountCategory(v.discountCategory || '');
    setImages(Array.isArray(v.images) ? v.images : []);
    // Review extras — blank for every non-review prefill (template/clone/
    // variant all leave them undefined).
    setDisplayName(v.name || '');
    setReviewTags(Array.isArray(v.tags) ? v.tags : []);
    setErrors({});
    setCreateBaseline(null);
    // Reveal Inventory too when a prefill carries images so they're visible.
    setOpenSections((s) => ({
      ...s,
      identity: true,
      pricing: true,
      ...(Array.isArray(v.images) && v.images.length > 0 ? { inventory: true } : {}),
    }));
  }, []);

  // ---- Variant mode (Phase 1) ----------------------------------------------
  // Focus a specific attribute input by field name (each input carries
  // id="qa-field-<name>"). Used to land the cursor on the first CLEARED
  // variant field when entering variant mode / starting the next streak item.
  const focusAttrField = useCallback((name: string | null) => {
    if (!name) return;
    window.setTimeout(() => {
      document.getElementById(`qa-field-${name}`)?.focus();
    }, 120);
  }, []);

  // "Still missing" chip / section count -> the field itself. Opens the
  // accordion (and the Advanced row for the HSN) first, because a closed
  // section is unmounted and there would be nothing to scroll to.
  const jumpToField = useCallback((name: string) => {
    setOpenSections((s) => ({ ...s, [sectionOfError(name)]: true }));
    if (name === 'hsn_code') setShowAdvanced(true);
    window.setTimeout(() => {
      const el = document.getElementById(`qa-field-${name}`);
      if (!el) return;
      el.scrollIntoView({ behavior: 'smooth', block: 'center' });
      el.focus({ preventScroll: true });
    }, 120);
  }, []);

  // Drop a field's amber "confirm" flag once the operator touches it.
  const clearFlag = useCallback((name: string) => {
    setFlaggedFields((prev) => {
      if (!prev.has(name)) return prev;
      const next = new Set(prev);
      next.delete(name);
      return next;
    });
  }, []);

  // Flip the form into VARIANT MODE seeded from an existing product. Shared by
  // the duplicate-rescue popup's default action and the ?variant=<id> deep
  // link (the "+ Variant" button in the product list emits that URL).
  // `keep` (the same-model chip, F69): what the operator already typed wins
  // over the sibling's copy -- the typed colour is never wiped -- except the
  // locked identity (brand, model): that is the sibling's own spelling, so a
  // typed '0RB4165' never mints a SKU outside the model's SG-RAYBAN-RB4165-*.
  const enterVariantMode = useCallback(
    (
      product: ProductDoc,
      keep?: {
        attributes: Record<string, string>;
        weight: string;
        reorderLevel: string;
        /** Prices already typed win over the model's (the automatic join). */
        prices?: { mrp: string; offerPrice: string; costPrice: string };
      },
      family: FamilyHint | null = null,
    ) => {
      const seed = productToVariantFormValues(product);
      if (!seed.category) {
        toast.error("Couldn't resolve this product's category to start a variant.");
        return;
      }
      const typed = Object.fromEntries(
        Object.entries(keep?.attributes || {}).filter(
          ([k, v]) => !seed.locked.includes(k) && String(v ?? '').trim(),
        ),
      );
      const typedWeight = String(keep?.weight ?? '').trim();
      const typedPrices = {
        mrp: String(keep?.prices?.mrp ?? '').trim(),
        offerPrice: String(keep?.prices?.offerPrice ?? '').trim(),
        costPrice: String(keep?.prices?.costPrice ?? '').trim(),
      };
      applyFormValues({
        ...seed.values,
        attributes: { ...seed.values.attributes, ...typed },
        weight: typedWeight || seed.values.weight,
        mrp: typedPrices.mrp || seed.values.mrp,
        offerPrice: typedPrices.offerPrice || seed.values.offerPrice,
        costPrice: typedPrices.costPrice || seed.values.costPrice,
      });
      // The level copies like the rest of the model (F69): the sibling's level
      // at THIS shop (D12); typed wins. Only for a role whose save writes it --
      // anyone else's Review must say 'not set', which is what the save leaves.
      setReorderLevel(
        !canSetReorderLevel
          ? ''
          : keep?.reorderLevel ||
              levelText((product as { reorder_levels?: Record<string, unknown> }).reorder_levels?.[reorderShop]),
      );
      // Variant mode CREATES a new colour/size: it is never an edit of the
      // product that was open (?edit=A, then a sibling chip: Save used to PUT
      // B's fields onto A).
      setEditMode(null);
      discardPending();
      // ...and the address stops naming the product that was open (CAT-03:
      // the ?edit= address now stays while editing, so a refresh reopens it).
      setSearchParams(
        (prev) => {
          if (!prev.has('edit')) return prev;
          const sp = new URLSearchParams(prev);
          sp.delete('edit');
          sp.delete('from');
          return sp;
        },
        { replace: true },
      );
      setVariantCtx({
        sourceProductId: seed.sourceProductId,
        leadId: seed.leadId,
        family,
        sourceSku: seed.sourceSku,
        sourceLabel: seed.sourceLabel || seed.sourceSku || 'this model',
        locked: new Set(seed.locked),
        sourceImages: seed.sourceImages,
        firstClearedField: seed.cleared[0] || null,
        modelMrp: seed.values.mrp || '',
        dictionaryNote:
          seed.dictionaryDropped.length > 0
            ? `${seed.dictionaryDropped.length} copied value${
                seed.dictionaryDropped.length === 1 ? " isn't" : "s aren't"
              } in your dictionary — pick from the dropdown (${seed.dictionaryDropped
                .map((k) => k.replace(/_/g, ' '))
                .join(', ')}).`
            : '',
      });
      // A value the operator typed is theirs, never 'copied - confirm'.
      const typedKeys = new Set([
        ...Object.keys(typed),
        ...(typedWeight ? ['weight'] : []),
        ...(typedPrices.mrp ? ['mrp'] : []),
        ...(typedPrices.offerPrice ? ['offer_price'] : []),
        ...(typedPrices.costPrice ? ['cost_price'] : []),
      ]);
      setFlaggedFields(new Set(seed.flagged.filter((k) => !typedKeys.has(k))));
      focusAttrField(seed.cleared.find((k) => !typedKeys.has(k)) || null);
      window.scrollTo({ top: 0, behavior: 'smooth' });
    },
    [applyFormValues, focusAttrField, toast, reorderShop, canSetReorderLevel, discardPending,
      setSearchParams]
  );

  // Leave variant mode -> a fresh blank form ("New model" button / Esc).
  // Typed variant work asks first, like every other door (D51 / D89(1)).
  const exitVariantMode = useCallback(() => {
    if (!editLeaveOk.current()) return;
    setVariantCtx(null);
    setFlaggedFields(new Set());
    setOptedOutLeadId(null);
    resetForm(false);
    window.scrollTo({ top: 0, behavior: 'smooth' });
  }, [resetForm]);

  // G1 "This is a different model": KEEP what is on the form (leaving
  // variant mode if in it); the save sends family_opt_out so the server never
  // links it to that model.
  const leaveFamily = useCallback(() => {
    const leadId = variantCtx?.leadId ?? familyHint?.lead_id;
    if (leadId) setOptedOutLeadId(leadId);
    setVariantCtx(null);
    setFlaggedFields(new Set());
  }, [variantCtx, familyHint]);

  // VARIANT STREAK: after a successful save in variant mode, stay in variant
  // mode — keep the model-level (copy/flag) fields, clear the variant-defining
  // ones, re-arm the amber confirmations, focus back on the first variant
  // field. Esc / "New model" exits to a blank form.
  const startNextVariant = useCallback(() => {
    const keptAttrs: Record<string, string> = {};
    const attrFlags: string[] = [];
    Object.entries(attributes).forEach(([k, v]) => {
      if (!String(v ?? '').trim()) return;
      const rule = variantFieldRule(selectedCategory, k);
      if (rule === 'copy' || rule === 'flag') {
        keptAttrs[k] = v;
        if (rule === 'flag') attrFlags.push(k);
      }
    });
    setAttributes(keptAttrs);
    setDescription('');
    setImages([]);
    discardPending();
    setCreateBaseline(null);
    setErrors({});
    setFlaggedFields(
      new Set([...attrFlags, ...variantFlaggedFormFields(currentValues())])
    );
    focusAttrField(variantCtx?.firstClearedField ?? null);
    window.scrollTo({ top: 0, behavior: 'smooth' });
  }, [attributes, selectedCategory, currentValues, focusAttrField, variantCtx, discardPending]);

  // Rescue popup: default action — fetch the existing product and flip into
  // variant mode seeded from it. The enriched 409 payload carries product_id.
  const handleDupAddVariant = useCallback(async () => {
    if (!editLeaveOk.current()) return;
    const pid = dupInfo?.product_id;
    if (!pid) {
      setDupInfo(null);
      toast.error("Couldn't identify the existing product — search it in Inventory.");
      return;
    }
    setDupBusy(true);
    try {
      const product = (await productApi.getProduct(pid)) as ProductDoc;
      setDupInfo(null);
      // The typed identity IS the clash, so it goes; the typed weight and
      // level are this item's own and survive (a dropped weight was silent).
      enterVariantMode(product, { attributes: {}, weight, reorderLevel });
    } catch {
      toast.error('Could not load the existing product for a variant.');
    } finally {
      setDupBusy(false);
    }
  }, [dupInfo, enterVariantMode, toast, weight, reorderLevel]);

  // Rescue popup: open the existing product (existingProductPath -- an
  // ordered draft opens here to be finished, anything else the stock ledger).
  const handleDupOpenExisting = useCallback(() => {
    if (!editLeaveOk.current()) return;
    const target = existingProductPath(dupInfo);
    setDupInfo(null);
    navigate(target);
  }, [dupInfo, navigate]);

  // ---- Similar-products strip (Phase 2) -------------------------------------
  // A sibling chip prefills the form through the SAME Phase 1 variant path the
  // rescue popup uses (fetch the product -> enterVariantMode); the exact-match
  // "Open it" follows the same product-open destination as the popup.
  const handleSimilarPick = useCallback(
    async (productId: string) => {
      if (!productId || !editLeaveOk.current()) return;
      try {
        const product = (await productApi.getProduct(productId)) as ProductDoc;
        enterVariantMode(product, { attributes, weight, reorderLevel });
      } catch {
        toast.error('Could not load that product to start a variant.');
      }
    },
    [enterVariantMode, toast, attributes, weight, reorderLevel]
  );

  // G1: brand + model typed match a model that exists -> the banner says it
  // will join that model. Nothing locks while typing (RB4165 can still
  // become RB4165F): the SERVER decides the link on Save from what is typed
  // then, and gives the new item the model's shape and gender; after a
  // Save + New the form is in variant mode on that model (locked) for the
  // next colour.
  const handleFamilyFound = useCallback((family: FamilyHint | null) => {
    setFamilyHint(family);
  }, []);

  const handleSimilarOpen = useCallback(
    (existing?: SimilarProductSummary | null) => {
      if (!editLeaveOk.current()) return;
      navigate(existingProductPath(existing));
    },
    [navigate]
  );


  // ---- EDIT QUEUE (?edit= from the Catalog list) -----------------------------
  // The review queue's own stash (reviewQueue.ts), in its EDIT_QUEUE_KEY slot:
  // the Catalog list writes its products; Save & next / Skip walk them in the
  // list's filter and sort. Off the end of the stashed page, the list's own
  // query fetches what follows. Null = not opened from the list (plain Save).
  const [editQueuePos, setEditQueuePos] = useState<{ n: number; m: number } | null>(null);
  // True from the moment the walk moves on until the next product is in the
  // form: nothing can be saved meanwhile (the form still shows the last one).
  const [editBusy, setEditBusy] = useState(false);
  // CAT-03: the ?edit= product would not open -- a lasting panel (not a toast
  // over a dead form) says so. notFound = the server answered 404.
  const [editLoadError, setEditLoadError] = useState<{ id: string; notFound: boolean } | null>(null);
  const [editReload, setEditReload] = useState(0);
  const retryEditLoad = useCallback(() => setEditReload((n) => n + 1), []);
  // The form as loaded -- the unsaved-changes check for Skip.
  const [editBaseline, setEditBaseline] = useState<string | null>(null);
  const editFingerprint = useMemo(
    () =>
      JSON.stringify([
        selectedCategory, typedAttributes(attributes), description, hsnCode, gstRate, weight,
        mrp, offerPrice, costPrice, discountCategory, images,
      ]),
    [selectedCategory, attributes, description, hsnCode, gstRate, weight, mrp, offerPrice,
      costPrice, discountCategory, images],
  );
  // Captured once the loaded product has settled into the form.
  useEffect(() => {
    if (editMode?.kind === 'spine' && editBaseline === null) setEditBaseline(editFingerprint);
  }, [editMode, editBaseline, editFingerprint]);
  // The shop's level is compared with the loaded one, as the save does.
  const editDirty =
    editMode?.kind === 'spine' &&
    ((editBaseline !== null && editBaseline !== editFingerprint) ||
      typedLevel(reorderLevel) !== typedLevel(levelText(editLevels?.[reorderShop])));

  // Open the product after position `at` of the queue. Past the stashed rows,
  // the list's own query is asked for the rows after those queued, a page at
  // a time, until one is new or a page comes back empty (the end).
  // `backId` = the product the list re-opens when the walk ends; `toList` =
  // go back to the list then (after a save, or when the form holds nothing).
  const goNext = useCallback(
    async (stash: ReviewQueueStash, at: number, backId: string, toList: boolean, failedId?: string) => {
      setEditBusy(true);
      let ids = stash.ids;
      let total = stash.total;
      let listFailed = false;
      if (at + 1 >= ids.length && stash.list) {
        let skip = (stash.offset ?? 0) + ids.length;
        try {
          for (let pages = 0; pages < 50 && at + 1 >= ids.length; pages++) {
            const res = await productApi.getProducts({
              ...stash.list.params,
              skip,
              limit: stash.list.pageSize,
            });
            const rows = (res?.products || []) as Array<Record<string, unknown>>;
            if (rows.length === 0) break;
            skip += rows.length;
            const seen = ids;
            const fresh = rows
              .map((d) => String(d.product_id || d.id || d._id || ''))
              .filter((id) => id && !seen.includes(id));
            ids = [...seen, ...fresh];
            total = Number(res?.total_count ?? res?.total ?? total);
          }
        } catch {
          // A failed read is not the end of the list (STORE-B9-01).
          listFailed = true;
        }
      }
      const nextId = ids[at + 1];
      if (!nextId && listFailed) {
        // Whether a next product exists is unknown: say so, keep the place in
        // the walk (queue untouched, no navigation) so the same press asks again.
        toast.error('Could not load the rest of the list. Try again.');
        if (failedId) setEditLoadError({ id: failedId, notFound: true });
        // Just saved: reload it, so the form is the stored product (not "unsaved").
        else if (toList) retryEditLoad();
        else setEditBusy(false);
        return;
      }
      if (!nextId) {
        toast.info('That was the last product in this list.');
        if (toList) navigate(editListAddress(stash, backId));
        else setEditBusy(false);
        return;
      }
      if (nextId === failedId) {
        // The list still names the product that just 404'd: the address would
        // not change, the load would never re-run and an empty Add Product
        // would sit there (STORE-B9-01). Say so, lastingly, instead.
        setEditLoadError({ id: failedId, notFound: true });
        return;
      }
      writeReviewQueue({ ...stash, ids, total, index: at + 1 }, EDIT_QUEUE_KEY);
      setSearchParams(
        (prev) => {
          const sp = new URLSearchParams(prev);
          sp.set('edit', nextId);
          sp.set('from', 'list');
          return sp;
        },
        { replace: true },
      );
    },
    [navigate, setSearchParams, toast, retryEditLoad],
  );

  const advanceEdit = useCallback(
    async (saved: boolean) => {
      if (editMode?.kind !== 'spine') return;
      const currentId = editMode.id;
      const stash = readReviewQueue(EDIT_QUEUE_KEY);
      const at = stash ? stash.ids.indexOf(currentId) : -1;
      if (!stash || at < 0) {
        if (saved) navigate(editListAddress(stash, currentId));
        return;
      }
      await goNext(stash, at, currentId, saved);
    },
    [editMode, navigate, goNext],
  );

  // Skip: the next product without saving (unsaved changes ask first).
  const handleEditSkip = useCallback(() => {
    if (editBusy) return;
    if (editDirty && !window.confirm('You have unsaved changes on this product — move on without saving?')) return;
    void advanceEdit(false);
  }, [editDirty, advanceEdit, editBusy]);

  // Cancel (the save bar's and the edit banner's): back to the list, but
  // unsaved changes -- or a photo still uploading -- ask first (CAT-04).
  const handleEditCancel = useCallback(() => {
    if (editMode?.kind !== 'spine') return;
    if (
      (editDirty || imagesBusy) &&
      !window.confirm('You have unsaved changes on this product — leave without saving?')
    ) return;
    navigate(editListAddress(readReviewQueue(EDIT_QUEUE_KEY), editMode.id));
  }, [editMode, editDirty, imagesBusy, navigate]);

  const handleSubmit = useCallback(
    async (saveAndNew: boolean, thenNext = false) => {
      // The walk is between products: the form is not the next one's yet.
      if (editBusy) return;
      // Every save door (Save, Save + New, Save & next, Save variant, the
      // keyboard, the near-duplicate re-send) waits for the photos (L1-F45).
      if (imagesBusy) {
        toast.info(IMAGES_BUSY_MSG);
        return;
      }
      const values = currentValues();
      const newErrors = validateProductForm(values, storedAttributes);
      setErrors(newErrors);
      if (Object.keys(newErrors).length > 0) {
        // Make sure every section holding an error is open (a closed section
        // is unmounted, so its inline error would stay hidden).
        const keys = Object.keys(newErrors);
        setOpenSections((s) => ({
          ...s,
          ...(keys.some((k) => sectionOfError(k) === 'pricing') ? { pricing: true } : {}),
          ...(keys.some((k) => sectionOfError(k) === 'identity') ? { identity: true } : {}),
        }));
        if (newErrors.hsn_code) setShowAdvanced(true);
        toast.error('Please fix the highlighted fields.');
        return;
      }
      if (canSetReorderLevel && (reorderBadInput || !isLevelInputValid(reorderLevel))) {
        toast.error(LEVEL_INPUT_ERROR);
        return;
      }
      // THIS shop's level, written on its own (never inside the product).
      // Fail-soft: a failed level write must not fail the product save.
      const saveShopLevel = async (productId: string) => {
        try {
          await reorderApi.setShopLevel(productId, reorderShop, typedLevel(reorderLevel));
        } catch {
          toast.warning('Product saved, but the reorder level could not be saved.');
        }
      };

      lastSubmitRef.current = { saveAndNew, thenNext };
      // Only this form asks the server about the same model written
      // differently (CSV import, clone and PO lines never do).
      const nearCheck = {
        check_near_duplicates: true,
        ...(distinctRef.current.length ? { distinct_from: distinctRef.current } : {}),
      };
      setIsSubmitting(true);
      try {
        if (editMode?.kind === 'spine') {
          // EDIT-IN-PLACE: one validated PUT. SKU/barcode are never sent —
          // immutable through this door; nor is the category, except on an
          // ordered draft (nothing of it shelved or sold yet), where the
          // server re-derives its HSN, rate and identity. The shop's reorder level
          // follows as its own write. An edit that makes this product another
          // one's exact twin (an eye size, a CL power) is the server's 409,
          // shown as the error toast below; a same-model-written-differently
          // twin (409 NEAR_DUPLICATE) opens "Is this the same product?".
          // (Review mode never reaches handleSubmit — it has its own fork.)
          const payload = buildProductPayload(values);
          const updated = await productApi.updateProduct(editMode.id, {
            ...(editMode.orderedDraft ? { category: payload.category } : {}),
            brand: payload.brand,
            // A category with no model (Optical Lens) leaves the stored one alone.
            model: payload.model || undefined,
            attributes: payload.attributes,
            mrp: payload.mrp,
            offer_price: payload.offer_price,
            hsn_code: payload.hsn_code,
            gst_rate: payload.gst_rate,
            // Sent even when empty: a cleared description is a change, and an
            // omitted one leaves the old text stored (L1-F44 / CAT-02).
            description: values.description ?? '',
            weight: payload.weight,
            cost_price: payload.cost_price,
            images: payload.images,
            ...(payload.discount_category
              ? { discount_category: payload.discount_category }
              : {}),
            ...nearCheck,
          });
          clearDifferent();
          // Finishing a product releases the units receipts held for it.
          const released = Number((updated as { released_units?: number })?.released_units) || 0;
          // G1: a model-level edit on the model reaches its colours/sizes; any
          // that refused it are named (they keep the old value).
          const notUpdated = (updated as { family_not_updated?: string[] })?.family_not_updated || [];
          if (notUpdated.length > 0) {
            toast.warning(
              `Saved on the model, but these colours/sizes did not take the change: ${notUpdated.join(', ')}. Open each one to fix it.`,
              10000,
            );
          }
          // Only a level the user changed: an untouched one sends nothing (it
          // could clear an unset level or overwrite a newer save by someone else).
          const loadedLevel = typedLevel(levelText(editLevels?.[reorderShop]));
          if (canSetReorderLevel && typedLevel(reorderLevel) !== loadedLevel) {
            await saveShopLevel(editMode.id);
          }
          toast.success(
            (editMode.sku ? `Updated ${editMode.sku} — same SKU, no new product.` : 'Product updated.') +
              (released ? ` ${released} held unit(s) are now on the shelf.` : '')
          );
          // Save & next: the next product of the list it came from; plain
          // Save: back to that list (its filters), this product in view.
          if (thenNext) await advanceEdit(true);
          else navigate(editListAddress(readReviewQueue(EDIT_QUEUE_KEY), editMode.id));
          return;
        }
        // G1: a new colour/size names its model; 'This is a different model'
        // tells the server not to link it (only for the model it was said of).
        const created = await productApi.createProduct({
          ...buildProductPayload(values),
          ...(variantCtx
            ? { variant_of: variantCtx.leadId }
            : optedOutLeadId && familyHint?.lead_id === optedOutLeadId
              ? { family_opt_out: true }
              : {}),
          ...nearCheck,
        });
        clearDifferent();
        // A TYPED level is this shop's, written for the new product_id. The
        // SKU is auto-minted by the backend and our internal barcode is assigned
        // at Goods Receipt — neither is entered here.
        const newId = created?.product_id || created?.id;
        // 'Copy specs from last product' + its website line read this.
        setLastSaved({
          id: newId || '', sku: created?.sku || '',
          category: values.category, attributes: { ...values.attributes },
        });
        if (newId && canSetReorderLevel && typedLevel(reorderLevel) !== null) {
          await saveShopLevel(newId);
        }
        // Surface the auto-assigned SKU (and barcode, if the backend returned one)
        // so the operator sees the clean system-generated identifiers.
        const createdSku = created?.sku;
        const createdBarcode = (created as { barcode?: string } | undefined)?.barcode;
        toast.success(
          createdSku
            ? `Product created — SKU ${createdSku}${createdBarcode ? ` · barcode ${createdBarcode}` : ''}.`
            : 'Product created successfully!',
          8000,
          // One click to a new purchase order with the new product on it
          // (?product= handled by the Purchase orders page) -- for a role that
          // may raise one (owner 2026-10-08: not the catalogue manager).
          newId && hasRole(PURCHASE_ROLES)
            ? {
                label: 'Order this now',
                onClick: () => routerNavigate(`/purchase/orders?new=1&product=${encodeURIComponent(newId)}`),
              }
            : undefined
        );
        const joined = (created as { variant_of?: string } | undefined)?.variant_of;
        if (variantCtx) {
          // VARIANT STREAK: stay in variant mode for the next colour/size of
          // the same model (Esc / "New model" exits to a blank form).
          startNextVariant();
        } else if (saveAndNew && joined) {
          // G1: the server linked it to a model -- the next colour/size is
          // entered in variant mode on that model, its model fields locked.
          try {
            const lead = (await productApi.getProduct(joined)) as ProductDoc;
            enterVariantMode(lead, undefined, familyHint?.lead_id === joined ? familyHint : null);
          } catch {
            resetForm(true);
          }
        } else if (saveAndNew) {
          resetForm(true);
          // Keep focus flowing: back to the top, cursor in the model field
          // the category's form shows (F68: Model No, else Model Name, else
          // an Optical Lens's Sub Brand).
          window.scrollTo({ top: 0, behavior: 'smooth' });
          focusAttrField(modelFields(values.category)[0] ?? null);
        } else {
          // The Catalog, the new product's card open (was Inventory).
          navigate(newId ? `/catalog?focus=${encodeURIComponent(newId)}` : '/catalog');
        }
      } catch (err) {
        if (err instanceof DuplicateProductError) {
          // Duplicate hard-block (409): open the rescue popup with the
          // existing product. The form state stays FULLY intact behind it.
          // NEAR_DUPLICATE opens it in the "Is this the same product?" mode.
          setDupMaybe(err.code === 'NEAR_DUPLICATE');
          setDupInfo(err.existing || {});
          return;
        }
        if (err instanceof ApiError && err.code === 'NEAR_DUPLICATE') {
          // The edit form's PUT: the same question.
          const detail = (err.detail || {}) as { existing?: DuplicateProductInfo };
          setDupMaybe(true);
          setDupInfo(detail.existing || {});
          return;
        }
        toast.error(
          err instanceof Error && err.message
            ? err.message
            : 'Failed to create product. Please try again.'
        );
      } finally {
        setIsSubmitting(false);
      }
    },
    [
      currentValues, toast, resetForm, navigate, variantCtx, startNextVariant,
      optedOutLeadId, familyHint, enterVariantMode,
      editMode, editLevels, reorderLevel, reorderBadInput, canSetReorderLevel, reorderShop,
      focusAttrField, storedAttributes, advanceEdit, editBusy, clearDifferent, imagesBusy,
    ]
  );

  // Maybe popup: "It's a different product" -> record the answer (reason
  // required) and send the same save again.
  const handleDupDifferent = useCallback(
    (reason: string) => {
      const pid = dupInfo?.product_id;
      if (pid) markDifferent([pid], reason);
      setDupInfo(null);
      setDupMaybe(false);
      void handleSubmit(lastSubmitRef.current.saveAndNew, lastSubmitRef.current.thenNext);
    },
    [dupInfo, markDifferent, handleSubmit]
  );

  // ==========================================================================
  // REVIEW MODE (?review=<id>) — save / approve / queue navigation
  // ==========================================================================

  // Dirty = the diff-only PUT payload is non-empty (vs the loaded snapshot).
  const reviewDirty = useMemo(() => {
    if (editMode?.kind !== 'catalog' || !reviewSnapshot) return false;
    return Object.keys(formValuesToCatalogUpdate(currentValues(), reviewSnapshot.values)).length > 0;
  }, [editMode, reviewSnapshot, currentValues]);

  // A new product (or variant) with typed work: what the staff member typed
  // since the form was last blank / seeded. Category, the AUTOFILLED HSN / GST
  // and discount category are derived, not typed work; an HSN the staff member
  // picked in Advanced is (hsnPicked).
  const createFingerprint = useMemo(
    () => JSON.stringify([
      typedAttributes(attributes), description, weight, mrp, offerPrice, costPrice, images,
      typedLevel(reorderLevel), hsnPicked ? [hsnCode, gstRate] : null,
    ]),
    [attributes, description, weight, mrp, offerPrice, costPrice, images, reorderLevel,
      hsnPicked, hsnCode, gstRate],
  );
  useEffect(() => {
    if (!editMode && createBaseline === null) setCreateBaseline(createFingerprint);
  }, [editMode, createBaseline, createFingerprint]);
  const createDirty = !editMode && createBaseline !== null && createBaseline !== createFingerprint;

  // CAT-04 / D51: every real exit asks first while there is unsaved work in
  // ANY mode (edit, review, a new product) or a photo is still uploading:
  // refresh / tab close, links, menus, the command palette, Back / Forward
  // and a same-page switch to another ?edit= / ?review=.
  // Under the could-not-open panel no form is shown: the last product was
  // saved or knowingly given up, so nothing on screen is unsaved.
  const formUnsaved = !editLoadError && (editDirty || reviewDirty || createDirty || imagesBusy);
  useUnsavedGuard(formUnsaved);
  // D89(1): the form's own doors (editLeaveOk above) ask the same question on
  // the same rule -- a new product with typed work or a photo asks too.
  useEffect(() => {
    editLeaveOk.current = () =>
      !formUnsaved ||
      window.confirm('You have unsaved changes on this product — leave without saving?');
  }, [formUnsaved]);

  const runReviewDryRun = useCallback(async (id: string) => {
    setReviewDryLoading(true);
    try {
      const res = await catalogProductsApi.promoteDryRun(id);
      setReviewDry(res);
    } catch (e: unknown) {
      // A hard 409 (already approved / SKU clash) surfaces here as one row.
      setReviewDry({
        ok: false,
        gaps: [
          {
            field: null,
            message:
              e instanceof Error && e.message
                ? e.message
                : 'Could not check this product — try again.',
          },
        ],
        duplicate_warnings: [],
      });
    } finally {
      setReviewDryLoading(false);
    }
  }, []);

  // Advance = swap the ?review param in place (NO navigate/reload — the
  // loader effect below re-seeds the form for the new id).
  const openReviewItem = useCallback(
    (id: string) => {
      setSearchParams(
        (prev) => {
          const sp = new URLSearchParams(prev);
          sp.set('review', id);
          return sp;
        },
        { replace: true }
      );
    },
    [setSearchParams]
  );

  // Move to the next queue item. 'remove' drops the current id first (it was
  // approved / no longer reviewable); 'skip' keeps it and steps past it. When
  // the stash is exhausted/stale, fall back to asking the server for the next
  // waiting item; nothing left = the friendly "Review queue clear" panel.
  const advanceReview = useCallback(
    async (mode: 'remove' | 'skip') => {
      if (editMode?.kind !== 'catalog') return;
      const currentId = editMode.id;
      const stash = readReviewQueue();
      let nextId: string | undefined;
      if (stash && stash.ids.includes(currentId)) {
        const at = stash.ids.indexOf(currentId);
        if (mode === 'remove') {
          const after = removeFromReviewQueue(currentId);
          nextId = after?.ids[at]; // the item that shifted into this slot
          if (after && nextId) writeReviewQueue({ ...after, index: at });
        } else {
          nextId = stash.ids[at + 1];
          if (nextId) writeReviewQueue({ ...stash, index: at + 1 });
        }
      }
      if (nextId) {
        openReviewItem(nextId);
        return;
      }
      try {
        // limit 2: after a Skip the current item is still needs_review, so the
        // server's FIRST waiting item can be this very one (newest-first sort)
        // — fetching one row falsely declared "last item" while dozens waited.
        // Pick the first OTHER id; only call it the last item when no other id
        // exists AND the server total agrees.
        const res = await catalogProductsApi.list({
          needs_review: true,
          is_active: 'all',
          ordered_draft: false,
          // The queue's own order (the review list's Sort by), never a second one.
          sort: queueSort(readReviewQueue()),
          limit: 2,
        });
        const ids = (res.products || [])
          .map((p) => String(p.id || ''))
          .filter(Boolean);
        if (ids.length === 0) {
          setQueueClear(true);
          return;
        }
        const nid = ids.find((id) => id !== currentId) || '';
        if (!nid) {
          // The server's only item IS this one.
          toast.info(
            Number(res.total ?? 0) > 1
              ? 'Could not find the next review item — go back to the queue.'
              : 'This is the last item waiting for review.'
          );
          return;
        }
        writeReviewQueue({ ids: [nid], index: 0, total: Number(res.total ?? 1) });
        openReviewItem(nid);
      } catch {
        toast.error('Could not find the next review item.');
      }
    },
    [editMode, openReviewItem, toast]
  );

  const confirmLeaveReviewItem = useCallback((): boolean => {
    if (!reviewDirty) return true;
    return window.confirm('You have unsaved changes on this item — move on without saving?');
  }, [reviewDirty]);

  // Skip / Next: advance without saving (dirty-confirm first).
  const handleReviewSkip = useCallback(() => {
    if (!confirmLeaveReviewItem()) return;
    void advanceReview('skip');
  }, [confirmLeaveReviewItem, advanceReview]);

  const handleReviewPrev = useCallback(() => {
    if (editMode?.kind !== 'catalog' || !queuePos?.hasPrev) return;
    if (!confirmLeaveReviewItem()) return;
    const stash = readReviewQueue();
    if (!stash) return;
    const at = stash.ids.indexOf(editMode.id);
    if (at <= 0) return;
    writeReviewQueue({ ...stash, index: at - 1 });
    openReviewItem(stash.ids[at - 1]);
  }, [editMode, queuePos, confirmLeaveReviewItem, openReviewItem]);

  // "Back to queue" — the review list exactly as the reviewer left it (page,
  // Sort by, rows per page, filters) on its own address; ?focus re-opens the
  // card (reviewQueue.backToQueueAddress).
  const handleBackToQueue = useCallback(() => {
    if (editMode?.kind !== 'catalog') return;
    if (!confirmLeaveReviewItem()) return;
    navigate(backToQueueAddress(readReviewQueue(), editMode.id));
  }, [editMode, confirmLeaveReviewItem, navigate]);

  // "Add photo" from the Catalog / Missing-photos list lands here as
  // ?edit=<id>#images (or ?review=<id>#images): once the product is loaded,
  // bring the image uploader into view. The uploader itself is the ONE
  // existing upload path (uploadImageFiles above); nothing is duplicated.
  // The intent is captured at FIRST render, not read in the effect: the ?edit
  // loader clears its param with setSearchParams, and react-router's setter
  // navigates to a search-only path -- which drops the hash before the effect
  // ever runs. Fires once.
  const wantImagesRef = useRef(window.location.hash === '#images');
  useEffect(() => {
    if (!editMode || !wantImagesRef.current) return;
    wantImagesRef.current = false;
    document.getElementById('product-images')?.scrollIntoView({ block: 'start' });
  }, [editMode]);

  // Save fixes: lenient validation -> DIFF-ONLY PUT (with the optimistic-
  // concurrency stamp) -> re-seed form + snapshot from the response (so the
  // server-derived HSN/GST/title become visible) -> re-run the dry-run.
  // Returns {ok, saved} so Save & Approve can chain it silently.
  const handleReviewSave = useCallback(
    async (opts?: { silent?: boolean }): Promise<{ ok: boolean; saved: boolean }> => {
      if (editMode?.kind !== 'catalog' || !reviewSnapshot) return { ok: false, saved: false };
      // The could-not-open panel is up: the form behind it is a previous
      // item's, never something to save (STORE-B9-01).
      if (editLoadError) return { ok: false, saved: false };
      if (imagesBusy) {
        toast.info(IMAGES_BUSY_MSG);
        return { ok: false, saved: false };
      }
      const values = currentValues();
      const newErrors = validateReviewForm(values, reviewSnapshot.values);
      setErrors(newErrors);
      if (Object.keys(newErrors).length > 0) {
        setOpenSections((s) => ({ ...s, identity: true, pricing: true }));
        toast.error('Please fix the highlighted fields.');
        return { ok: false, saved: false };
      }
      const payload = formValuesToCatalogUpdate(
        values,
        reviewSnapshot.values,
        String(reviewSnapshot.doc.updated_at || '') || undefined
      );
      if (Object.keys(payload).filter((k) => k !== 'expected_updated_at').length === 0) {
        if (!opts?.silent) toast.info('Nothing changed yet.');
        return { ok: true, saved: false };
      }
      // Currency guard (per-invocation closure id): a slow response for item
      // A must never stomp item B's form/snapshot after queue navigation.
      const id = editMode.id;
      setIsSubmitting(true);
      try {
        const res = await catalogProductsApi.update(id, payload);
        if (reviewIdRef.current !== id) return { ok: true, saved: true };
        const fresh = res.product;
        const v = catalogDocToFormValues(fresh);
        applyFormValues(v);
        setReviewSnapshot({ doc: fresh, values: v });
        if (!opts?.silent) toast.success('Saved — re-checking readiness…');
        void runReviewDryRun(id);
        return { ok: true, saved: true };
      } catch (e: unknown) {
        // Stale continuation: the reviewer moved on — drop the error quietly
        // (the item keeps needs_review; it resurfaces in the queue).
        if (reviewIdRef.current !== id) return { ok: false, saved: false };
        if (e instanceof CatalogRequestError && e.status === 409) {
          // Optimistic-concurrency conflict: reload the latest doc, RE-APPLY
          // the reviewer's changed fields on top, and let them save again.
          try {
            const freshDoc = await catalogProductsApi.get(id);
            if (reviewIdRef.current !== id) return { ok: false, saved: false };
            const freshValues = catalogDocToFormValues(freshDoc);
            applyFormValues(overlayChangedFormValues(freshValues, reviewSnapshot.values, values));
            setReviewSnapshot({ doc: freshDoc, values: freshValues });
            void runReviewDryRun(id);
            toast.warning(
              'This item was changed by someone else — reloaded the latest version and kept your edits. Please review and save again.',
              9000
            );
          } catch {
            toast.error(
              'This item was changed by someone else and could not be reloaded — go back to the queue and reopen it.'
            );
          }
        } else if (e instanceof CatalogRequestError && e.status === 422) {
          // Dictionary/validation 422: point at the offending field inline
          // (the message names the allowed values) when we can identify it.
          const field = dictionaryErrorField(e.message, values.category);
          if (field) {
            setErrors((prev) => ({ ...prev, [field]: e.message }));
            setOpenSections((s) => ({ ...s, identity: true }));
            toast.error('Please fix the highlighted fields.');
          } else {
            toast.error(e.message);
          }
        } else {
          toast.error(
            e instanceof Error && e.message ? e.message : 'Could not save the fixes.'
          );
        }
        return { ok: false, saved: false };
      } finally {
        setIsSubmitting(false);
      }
    },
    [
      editMode, reviewSnapshot, currentValues, applyFormValues, runReviewDryRun, toast, imagesBusy,
      editLoadError,
    ]
  );

  // Save & Approve: sequential await PUT-if-dirty -> promote dry-run -> if ok
  // promote -> advance. Dry-run gaps render INLINE on failure. Promote 409
  // "already a billing product" = treat as approved-and-advance; other 409
  // (SKU clash / race) = toast + advance; anything else stays put.
  const handleReviewApprove = useCallback(async () => {
    if (editMode?.kind !== 'catalog' || reviewApproving || isSubmitting || editLoadError) return;
    if (imagesBusy) {
      toast.info(IMAGES_BUSY_MSG);
      return;
    }
    // Same per-invocation currency discipline as handleReviewSave: a slow
    // response must never steer state (or the queue) for a different item.
    const id = editMode.id;
    setReviewApproving(true);
    try {
      const saveRes = await handleReviewSave({ silent: true });
      if (!saveRes.ok || reviewIdRef.current !== id) return;
      let dry: PromoteDryRunResult;
      try {
        dry = await catalogProductsApi.promoteDryRun(id);
      } catch (e: unknown) {
        if (reviewIdRef.current !== id) return;
        toast.error(
          e instanceof Error && e.message ? e.message : 'Could not check readiness — try again.'
        );
        return;
      }
      if (reviewIdRef.current !== id) return;
      setReviewDry(dry);
      if (!dry.ok) {
        const mapped = promoteGapsToFormErrors(dry.gaps, currentValues().category);
        setErrors((prev) => ({ ...prev, ...mapped.errors }));
        setOpenSections((s) => ({ ...s, identity: true, pricing: true }));
        toast.error('Not ready yet — fix the highlighted gaps first.');
        return;
      }
      try {
        const res = await catalogProductsApi.promote(id);
        toast.success(`Approved for POS${res.sku ? ` — SKU ${res.sku}` : ''}.`);
        if (reviewIdRef.current !== id) {
          // Approved, but the reviewer already moved on: just drop it from
          // the stash — do NOT navigate them again.
          removeFromReviewQueue(id);
          return;
        }
        await advanceReview('remove');
      } catch (pe: unknown) {
        if (pe instanceof CatalogRequestError && pe.status === 409) {
          if (reviewIdRef.current !== id) {
            removeFromReviewQueue(id);
            return;
          }
          if (/already a billing product/i.test(pe.message)) {
            toast.success('Already approved — moving on.');
          } else {
            toast.warning(pe.message, 9000);
          }
          await advanceReview('remove');
        } else {
          if (reviewIdRef.current !== id) return;
          toast.error(
            pe instanceof Error && pe.message ? pe.message : 'Approval failed — see the checklist.'
          );
          void runReviewDryRun(id);
        }
      }
    } finally {
      setReviewApproving(false);
    }
  }, [
    editMode, reviewApproving, isSubmitting, handleReviewSave, currentValues, editLoadError,
    advanceReview, runReviewDryRun, toast, imagesBusy,
  ]);

  // Live gap chips for the ReviewQueueBar: dry-run gaps mapped onto the form's
  // vocabulary (field chips for rendered inputs, full messages for the rest).
  const reviewGapView = useMemo(() => {
    if (!reviewDry || reviewDry.ok) return { chips: [] as Array<{ key: string; label: string; title: string }>, other: [] as string[] };
    const { errors: mapped, other } = promoteGapsToFormErrors(reviewDry.gaps, selectedCategory);
    return {
      chips: Object.entries(mapped).map(([f, msg]) => ({
        key: f,
        label: fieldLabelFor(selectedCategory, f),
        title: msg,
      })),
      other,
    };
  }, [reviewDry, selectedCategory]);

  // What the validator would refuse RIGHT NOW (create / edit modes only --
  // review mode has its own lenient validator and the dry-run gap chips).
  // Feeds the "Still missing" row and the per-section "N to fix" counts, so
  // the list is the validator's own, never a second one. Inline red messages
  // stay submit-driven (`errors`) -- nobody wants 27 red lines while typing.
  // registryReady is a dependency so the set updates when the server's
  // required flags arrive.
  const liveErrors = useMemo(() => {
    void registryReady; // re-run once the server's required flags arrive
    return isReviewMode ? {} : validateProductForm(currentValues(), storedAttributes);
  }, [isReviewMode, currentValues, registryReady, storedAttributes]);
  const sectionIssues = useMemo(() => {
    const n: Record<SectionId, number> = { identity: 0, pricing: 0, inventory: 0 };
    Object.keys(liveErrors).forEach((k) => { n[sectionOfError(k)] += 1; });
    return n;
  }, [liveErrors]);

  // Keyboard-first, remapped per mode:
  //   create/spine: Ctrl+Enter = Save, Ctrl+Shift+Enter = Save + New,
  //                 Esc exits variant mode (unchanged behaviour).
  //   review:       Ctrl+Enter = Save fixes, Ctrl+Shift+Enter = Save & Approve,
  //                 Alt+ArrowLeft/Right = Prev/Next (dirty-confirm).
  // While the duplicate-rescue popup is open it OWNS the keyboard — suppressed.
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      // The could-not-open panel hides the form, so its shortcuts are off too.
      if (dupInfo || editLoadError) return;
      if (editMode?.kind === 'catalog') {
        if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
          e.preventDefault();
          if (isSubmitting || reviewApproving) return;
          if (e.shiftKey) void handleReviewApprove();
          else void handleReviewSave();
        } else if (e.altKey && e.key === 'ArrowLeft') {
          e.preventDefault();
          // Same busy gate as the ReviewQueueBar buttons (disabled={busy}):
          // navigating mid-save would let a slow response land on the next item.
          if (isSubmitting || reviewApproving) return;
          handleReviewPrev();
        } else if (e.altKey && e.key === 'ArrowRight') {
          e.preventDefault();
          if (isSubmitting || reviewApproving) return;
          handleReviewSkip();
        }
        return;
      }
      if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
        e.preventDefault();
        if (isSubmitting) return;
        // Editing from the Catalog list: Ctrl+Shift+Enter = Save & next
        // (Ctrl+Enter stays Save; an edit has no Save + New).
        if (e.shiftKey && editMode?.kind === 'spine' && editQueuePos) void handleSubmit(false, true);
        else void handleSubmit(e.shiftKey);
      } else if (e.key === 'Escape' && variantCtx) {
        e.preventDefault();
        exitVariantMode();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [
    handleSubmit, isSubmitting, dupInfo, variantCtx, exitVariantMode, editMode,
    reviewApproving, handleReviewSave, handleReviewApprove, handleReviewPrev,
    handleReviewSkip, editQueuePos, editLoadError,
  ]);

  // ---- Clone: prefill from an existing product -----------------------------
  const cloneFromProduct = useCallback(
    (product: ProductDoc) => {
      // A clone replaces the whole form — leave variant mode if active.
      setVariantCtx(null);
      setFlaggedFields(new Set());
      discardPending();
      applyFormValues(productToCloneValues(product));
      toast.success('Cloned into the form. Tweak the details and save as a NEW SKU.');
      window.scrollTo({ top: 0, behavior: 'smooth' });
    },
    [applyFormValues, toast, discardPending]
  );

  const handleCloneFromSku = useCallback(async () => {
    const sku = cloneSku.trim();
    if (!sku) {
      toast.error('Enter a SKU or barcode to clone.');
      return;
    }
    setCloning(true);
    try {
      // searchProducts hits GET /products?search= — match the exact SKU/barcode.
      const res = await productApi.searchProducts(sku);
      const list: ProductDoc[] = (res?.products || res || []) as ProductDoc[];
      const match =
        list.find(
          (p) =>
            String(p.sku || '').toLowerCase() === sku.toLowerCase() ||
            String(p.barcode || '').toLowerCase() === sku.toLowerCase()
        ) || list[0];
      if (!match) {
        toast.error(`No product found for "${sku}".`);
        return;
      }
      cloneFromProduct(match);
      setCloneSku('');
      setTemplatesOpen(false);
    } catch {
      toast.error('Could not look up that product.');
    } finally {
      setCloning(false);
    }
  }, [cloneSku, cloneFromProduct, toast]);

  // Deep-link clone: /catalog/add?clone=<productId> prefills from that product
  // (e.g. a "Clone" button on the inventory list can link straight here). Runs
  // once per id; clears the param so a manual reset isn't re-clobbered.
  const cloneId = searchParams.get('clone');
  useEffect(() => {
    // ?review wins over a crafted combined URL — clone is a create affordance
    // and is suppressed in review mode.
    if (!cloneId || searchParams.get('review')) return;
    let cancelled = false;
    (async () => {
      try {
        const product = (await productApi.getProduct(cloneId)) as ProductDoc;
        if (!cancelled && product) {
          cloneFromProduct(product);
        }
      } catch {
        if (!cancelled) toast.error('Could not load the product to clone.');
      } finally {
        if (!cancelled) {
          const next = new URLSearchParams(searchParams);
          next.delete('clone');
          setSearchParams(next, { replace: true });
        }
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [cloneId]);

  // Deep-link edit: /catalog/add?edit=<productId> loads that product into the
  // form for EDIT-IN-PLACE (verbatim shape of the ?clone= loader above —
  // getProduct -> productToFormValues -> applyFormValues) and flips the page
  // into edit mode. Runs once per id; clears the param so a manual reset
  // isn't re-clobbered.
  const editId = searchParams.get('edit');
  useEffect(() => {
    // ?review wins over a crafted combined URL.
    if (!editId || searchParams.get('review')) return;
    setEditLoadError(null);
    let cancelled = false;
    // Opened by the Catalog list (its Edit, or Save & next): its queue
    // applies. From anywhere else, the old list is dropped, so it can never
    // drive Save & next or where Save lands.
    const fromList = searchParams.get('from') === 'list';
    if (!fromList) clearReviewQueue(EDIT_QUEUE_KEY);
    let forwarded = false;
    let loadFailed = false;
    setEditBusy(true);
    (async () => {
      try {
        const product = (await productApi.getProduct(editId)) as ProductDoc;
        if (!cancelled && product) {
          // Edit replaces the whole form — leave variant mode if active.
          setVariantCtx(null);
          setFlaggedFields(new Set());
          discardPending();
          const loaded = productToFormValues(product);
          applyFormValues(loaded);
          setEditStoredAttrs(loaded.attributes || {});
          setEditMode({
            kind: 'spine',
            id: editId,
            sku: String(product.sku || ''),
            orderedDraft: Boolean((product as { ordered_draft?: boolean }).ordered_draft),
            variantOf: String((product as { variant_of?: string }).variant_of || '') || undefined,
            flags: Array.isArray((product as { flags?: unknown }).flags)
              ? (product as { flags: ProductFlag[] }).flags
              : [],
          });
          setEditBaseline(null);
          // Opened from the Catalog list: its place in that list.
          const stash = fromList ? readReviewQueue(EDIT_QUEUE_KEY) : null;
          const at = stash ? stash.ids.indexOf(editId) : -1;
          if (stash && at >= 0) {
            if (stash.index !== at) writeReviewQueue({ ...stash, index: at }, EDIT_QUEUE_KEY);
            const n = (stash.offset ?? 0) + at + 1;
            setEditQueuePos({ n, m: Math.max(n, stash.total ?? stash.ids.length) });
          } else {
            setEditQueuePos(null);
          }
          // THIS shop's level; not set here = blank (never another shop's,
          // never the old chain-wide reorder_point). See editLevels above.
          const levels = (product as { reorder_levels?: Record<string, unknown> }).reorder_levels;
          setEditLevels(levels && typeof levels === 'object' ? levels : {});
        }
      } catch (err) {
        if (!cancelled) {
          // CAT-03: the address still names this product and the form stays
          // locked (editBusy) -- a failed load never turns into Add Product.
          loadFailed = true;
          const notFound = getErrorStatus(err) === 404;
          toast.error(
            notFound
              ? `Product ${editId} does not exist any more.`
              : `Could not open product ${editId}.`,
          );
          // Walking the list: a product that is GONE (404) is dropped and the
          // walk moves on -- never leave the last product in the form as the
          // Save target. A read that merely FAILED (503, network) is not a
          // gone product: skipping it re-fetched the same list, landed on the
          // same id and left an empty Add Product with no Retry (STORE-B9-01).
          // It keeps this product and shows the lasting panel below instead.
          const stash = fromList && notFound ? readReviewQueue(EDIT_QUEUE_KEY) : null;
          const at = stash ? stash.ids.indexOf(editId) : -1;
          const after = stash && at >= 0 ? removeFromReviewQueue(editId, EDIT_QUEUE_KEY) : null;
          if (stash && after) {
            forwarded = true;
            await goNext(after, at - 1, stash.ids[at - 1] ?? editId, true, editId);
          } else {
            // Not walking: a lasting panel in place of the form (QuickAddPage).
            setEditLoadError({ id: editId, notFound });
          }
        }
      } finally {
        // CAT-03: ?edit= (and ?from=) STAY in the address, so a refresh, a
        // copied link or a duplicated tab reopens this same product.
        if (!cancelled && !forwarded && !loadFailed) setEditBusy(false);
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [editId, editReload]);

  // Leaving the edit address (the sidebar's "Add product" on /catalog/add?edit=)
  // drops back to a fresh create form: the product is never edited under an
  // address that does not name it (CAT-03, as review mode does below).
  useEffect(() => {
    if (editId) return;
    setEditLoadError(null);
    // CAT-04: unsaved edits were asked about before the address changed (the
    // shared unsaved-work guard, D51), so reaching here means leave.
    setEditBusy(false);
    if (editMode?.kind !== 'spine') return;
    setEditMode(null);
    setEditQueuePos(null);
    setEditBaseline(null);
    setEditLevels(null);
    resetForm(false);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [editId]);

  // ---- FULL-PAGE REVIEW loader: /catalog/add?review=<catalogDocId> ----------
  // Mirrors the ?edit loader above but against the catalog_products PIM doc
  // (catalogProductsApi.get -> catalogDocToFormValues -> applyFormValues).
  // Unlike ?edit, the param STAYS in the URL — advancing through the queue is
  // a same-page param swap that re-runs this effect for the next id. An
  // already-approved (pos_ready) doc URL-replaces to ?edit=<id>; a vanished id
  // falls forward to the item now at the same queue index (else the server
  // fallback / the "queue clear" panel).
  const reviewId = searchParams.get('review');
  useEffect(() => {
    // Synchronous currency stamp: in-flight save/approve continuations for a
    // PREVIOUS id compare against this and drop themselves.
    reviewIdRef.current = reviewId;
    setEditLoadError(null);
    if (!reviewId) return;
    let cancelled = false;
    (async () => {
      try {
        const doc = await catalogProductsApi.get(reviewId);
        if (cancelled) return;
        if (doc.pos_ready || doc.spine_product_id) {
          // Approved already, or ordered on a PO before it was catalogued
          // (audit C1): either way it HAS its billing row, so it is edited --
          // and an ordered draft finished -- in the standard editor.
          removeFromReviewQueue(reviewId);
          toast.info(
            doc.ordered_draft
              ? 'This item was ordered before it was catalogued — finish it here; its held stock goes on the shelf when you save.'
              : 'This item is already approved — opening the standard editor.'
          );
          const next = new URLSearchParams(searchParams);
          next.delete('review');
          next.set('edit', String(doc.spine_product_id || reviewId));
          setSearchParams(next, { replace: true });
          return;
        }
        // Review replaces the whole form — leave variant mode if active.
        setVariantCtx(null);
        setFlaggedFields(new Set());
        setDupInfo(null);
        discardPending();
        const v = catalogDocToFormValues(doc);
        applyFormValues(v);
        setEditMode({ kind: 'catalog', id: reviewId, sku: String(doc.sku || '') });
        setReviewSnapshot({ doc, values: v });
        setReviewDry(null);
        setQueueClear(false);
        // Queue position from the stash (a deep link gets a one-item stash so
        // Next still works via the server fallback).
        const stash = readReviewQueue();
        if (stash && stash.ids.includes(reviewId)) {
          const at = stash.ids.indexOf(reviewId);
          if (stash.index !== at) writeReviewQueue({ ...stash, index: at });
          setQueuePos({
            n: (stash.offset ?? 0) + at + 1,
            m: stash.total ?? stash.ids.length,
            hasPrev: at > 0,
          });
        } else {
          writeReviewQueue({ ids: [reviewId], index: 0 });
          setQueuePos(null);
        }
        void runReviewDryRun(reviewId);
        window.scrollTo({ top: 0 });
      } catch (err: unknown) {
        if (cancelled) return;
        // Only a REAL 404 means the item vanished (approved elsewhere /
        // removed). Any other failure — network blip, 5xx, timeout — is
        // transient: the item is still reviewable, so leave the stash intact
        // and let the reviewer retry instead of silently ejecting it.
        if (!(err instanceof CatalogRequestError && err.status === 404)) {
          toast.error(
            'Could not load this review item — check your connection and try again.'
          );
          // The same lasting panel as ?edit, with Try again: never a blank
          // create form with Save enabled at the ?review address (STORE-B9-01).
          setEditLoadError({ id: reviewId, notFound: false });
          return;
        }
        // Vanished: fall FORWARD to the item now at the same stash index,
        // else ask the server for the next one.
        const stash = readReviewQueue();
        const at = stash ? stash.ids.indexOf(reviewId) : -1;
        const after = removeFromReviewQueue(reviewId);
        const nextId = after && at >= 0 ? after.ids[at] : undefined;
        if (nextId) {
          toast.info('That item is no longer in the queue — moved to the next one.');
          if (after) writeReviewQueue({ ...after, index: at });
          const next = new URLSearchParams(searchParams);
          next.set('review', nextId);
          setSearchParams(next, { replace: true });
          return;
        }
        try {
          // limit 2: the server's first waiting item can BE this id (stale
          // list); pick the first OTHER id instead of wrongly declaring the
          // queue clear.
          const res = await catalogProductsApi.list({
            needs_review: true,
            is_active: 'all',
            ordered_draft: false,
            sort: queueSort(readReviewQueue()),
            limit: 2,
          });
          const ids = (res.products || [])
            .map((p) => String(p.id || ''))
            .filter(Boolean);
          const nid = ids.find((id) => id !== reviewId) || '';
          if (nid) {
            writeReviewQueue({ ids: [nid], index: 0, total: Number(res.total ?? 1) });
            const next = new URLSearchParams(searchParams);
            next.set('review', nid);
            setSearchParams(next, { replace: true });
          } else {
            setQueueClear(true);
          }
        } catch {
          toast.error('Could not load that review item.');
          // Gone, and what follows is unknown: not a blank create form.
          setEditLoadError({ id: reviewId, notFound: true });
        }
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [reviewId, editReload]);

  // Leaving review mode via the URL (e.g. the sidebar's "Add product" while
  // reviewing removes ?review=): drop back to a fresh create form so review
  // state never leaks into a create.
  useEffect(() => {
    if (reviewId || editMode?.kind !== 'catalog') return;
    setEditMode(null);
    setReviewSnapshot(null);
    setReviewDry(null);
    setQueuePos(null);
    setQueueClear(false);
    resetForm(false);
  }, [reviewId, editMode, resetForm]);

  // Deep-link variant: /catalog/add?variant=<productId> enters VARIANT MODE
  // seeded from that product — the same code path the duplicate-rescue popup's
  // "Add a new colour/size" uses. The "+ Variant" button in the product list
  // emits exactly this URL. Runs once per id; clears the param so a manual
  // reset isn't re-clobbered.
  const variantId = searchParams.get('variant');
  useEffect(() => {
    // ?review wins over a crafted combined URL — variant is a create
    // affordance and is suppressed in review mode.
    if (!variantId || searchParams.get('review')) return;
    let cancelled = false;
    (async () => {
      try {
        const product = (await productApi.getProduct(variantId)) as ProductDoc;
        if (!cancelled && product) {
          enterVariantMode(product);
        }
      } catch {
        if (!cancelled) toast.error('Could not load the product to add a variant of.');
      } finally {
        if (!cancelled) {
          const next = new URLSearchParams(searchParams);
          next.delete('variant');
          setSearchParams(next, { replace: true });
        }
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [variantId]);


  // 'Copy specs from last product': a NEW model only (variant mode already
  // copies the model's), same category, blanks only; amber until touched.
  const copyFromLastFields = useMemo(
    () => (editMode || variantCtx ? {} : copyableSpecs(selectedCategory, lastSaved, attributes)),
    [editMode, variantCtx, selectedCategory, lastSaved, attributes],
  );
  const copyFromLast = useCallback(() => {
    const fills = copyFromLastFields;
    if (Object.keys(fills).length === 0) return;
    setAttributes((prev) => ({ ...prev, ...fills }));
    setFlaggedFields((prev) => new Set([...prev, ...Object.keys(fills)]));
  }, [copyFromLastFields]);

  // "The model number repeats the brand": the SERVER's answer (GET
  // /products/similar brand_in_model, the duplicate key's own fold), never a
  // rule of its own here. The similar-products strip reports it where it is
  // mounted; import review has no strip, so the form asks for it itself.
  const [hintBrandInModel, setHintBrandInModel] = useState(false);
  const reviewSimilar = useSimilarProducts({ category: selectedCategory, attributes }, isReviewMode);
  const brandInModel = isReviewMode ? Boolean(reviewSimilar?.data?.brand_in_model) : hintBrandInModel;

  // Soft warnings: shown amber, NEVER a block (the validator alone blocks).
  // Review mode (an imported product) shows the field hints too -- a brand
  // typed in the model number came in this way -- but not the photo hint.
  const softWarnings = useMemo(
    () =>
      buildSoftWarnings({
        attributes, mrp, modelMrp: variantCtx?.modelMrp, imageCount: images.length,
        showPhotoHint: !isReviewMode && Boolean(selectedCategory),
        brandInModel,
      }),
    [isReviewMode, attributes, mrp, variantCtx, images.length, selectedCategory, brandInModel],
  );

  const setAttr = (name: string, value: string) => {
    setAttributes((prev) => ({ ...prev, [name]: value }));
    // Variant mode: touching a copied field confirms it — drop the amber flag.
    clearFlag(name);
  };

  const toggleSection = (id: SectionId) =>
    setOpenSections((s) => ({ ...s, [id]: !s[id] }));

  // One object, handed to every block. Flat on purpose: the blocks destructure
  // exactly the names the JSX used when it all lived in one component, so the
  // moved markup is byte-for-byte what it was.
  return {
    // identity / who
    user, canAddProduct, canSeeCost, registryReady,
    // routing (staff exits: the unsaved-work guard asks)
    navigate: routerNavigate, setSearchParams: routerSetSearchParams,
    // form values
    selectedCategory, setSelectedCategory,
    attributes, setAttributes, setAttr,
    description, setDescription,
    hsnCode, setHsnCode: pickHsnCode, gstRate, setGstRate, hsnMatchesCategory,
    weight, setWeight, storedAttributes,
    mrp, setMrp, offerPrice, setOfferPrice, costPrice, setCostPrice,
    discountCategory,
    reorderLevel, setReorderLevel, setReorderBadInput, canSetReorderLevel, reorderShop,
    images, setImages,
    displayName, setDisplayName, reviewTags, setReviewTags,
    // options fed from the server
    subbrandsByBrand, brandTiers, websiteVerdict, websiteNeeds, skuPreview,
    // fill helpers (never block a save)
    copyFromLastFields, copyFromLast, lastSaved, softWarnings,
    // accordion + validation surface
    errors, showAdvanced, setShowAdvanced,
    openSections, toggleSection, liveErrors, sectionIssues, jumpToField,
    firstFieldRef,
    // modes
    editMode, isReviewMode, variantCtx, exitVariantMode, leaveFamily, familyHint, optedOutLeadId,
    flaggedFields, clearFlag,
    // clone popover
    templatesOpen, setTemplatesOpen,
    cloneSku, setCloneSku, cloning, handleCloneFromSku,
    // duplicate rescue
    dupInfo, setDupInfo, dupBusy, handleDupAddVariant, handleDupOpenExisting,
    dupMaybe, handleDupDifferent,
    // same model written differently: "It's a different product" answers
    markDifferent, answeredIds,
    // similar products
    handleSimilarPick, handleSimilarOpen, handleFamilyFound, setHintBrandInModel,
    // submit
    isSubmitting, handleSubmit,
    // edit queue (?edit= from the Catalog list)
    editQueuePos, editDirty, handleEditSkip, handleEditCancel, editBusy, imagesBusy,
    editLoadError, retryEditLoad,
    editListPath: editMode?.kind === 'spine'
      ? editListAddress(readReviewQueue(EDIT_QUEUE_KEY), editMode.id)
      : '/catalog',
    // review mode
    queueClear, setQueueClear, queuePos, reviewSnapshot, reviewDirty, createDirty,
    reviewApproving, reviewDry, reviewDryLoading, reviewGapView,
    handleReviewSave, handleReviewApprove, handleReviewSkip, handleReviewPrev,
    handleBackToQueue,
    // product images
    ...imageCtl,
  };
}

/** The whole form, as handed to each block. */
export type QuickAddForm = ReturnType<typeof useQuickAddForm>;
