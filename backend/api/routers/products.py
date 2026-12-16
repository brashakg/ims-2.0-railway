"""
IMS 2.0 - Products Router
==========================
Product catalog management endpoints
"""

from api.utils.event_time import utc_now_iso, utc_now_naive

import io
from fastapi import APIRouter, HTTPException, Depends, Query, Request, UploadFile, File
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from typing import Any, Dict, List, Literal, Optional, Tuple, Union
from datetime import datetime, timedelta
from api.utils.event_time import utc_now_naive
import logging
import hashlib
import json
import random
import uuid
from .auth import get_current_user, require_roles
from ..dependencies import get_product_repository
from ..services.cost_mask import can_see_cost, mask_cost, mask_cost_list, refuse_cost_write
from ..services.file_store import (
    get_file_store,
    ALLOWED_MIME_TYPES,
    MAX_FILE_SIZE_BYTES,
)

# Product-image editor (Photoroom background-removal + catalog-standard resize).
# Imported at module level so the edit endpoint below (and its test) resolve the
# editor through THIS module -- tests monkeypatch `get_image_editor` here.
from ..services.image_editor import get_image_editor, EditSpec
from ..services.image_content import image_mime_of
from ..services import catalog_list as _catalog_list
from ..services.catalog_flags import FLAG_TYPES as _FLAG_TYPES

router = APIRouter()

# The Catalog page's Flags filter: any open flag, open flags on MY entries,
# one flag type, or the archived (deleted) products -- admins only.
_FLAG_ONE = "(any|mine|archived|" + "|".join(_FLAG_TYPES) + ")"
# Flags is a tick-box multi-select too (owner 2026-11-01): 'any,price_check'.
_FLAG_FILTER_PATTERN = f"^{_FLAG_ONE}(,{_FLAG_ONE})*$"
_ARCHIVE_VIEW_ROLES = {"ADMIN", "SUPERADMIN"}

logger = logging.getLogger("ims.products")

# Roles permitted to mutate the product catalog. Mirrors the frontend
# `catalog/add` route guard. SUPERADMIN auto-passes via require_roles.
_CATALOG_ROLES = ("ADMIN", "CATALOG_MANAGER")

# How many spine rows a photo-filtered listing (`?photo=has|missing`) scans
# before paging in Python -- the photo predicate is the push's own Python
# rule, evaluated once per row, never a Mongo filter (see list_products).
_PHOTO_SCAN_CAP = 2000

# Roles permitted to run BULK price / offer operations. Bulk pricing is
# revenue-sensitive, so it is restricted to the catalog-mutation roles
# (ADMIN, CATALOG_MANAGER); SUPERADMIN auto-passes via require_roles.
_BULK_PRICING_ROLES = ("ADMIN", "CATALOG_MANAGER")

# Valid discount cap tiers (BVI-10). Mirrors pricing_caps.CATEGORY_DISCOUNT_CAPS.
# Validated on create/update so an unknown tier is rejected loudly instead of
# silently defaulting to MASS (15%) at POS -- which would over-permit LUXURY.
_VALID_DISCOUNT_CATEGORIES = frozenset(
    {"MASS", "PREMIUM", "LUXURY", "SERVICE", "NON_DISCOUNTABLE"}
)


# ============================================================================
# DATABASE HELPER FUNCTIONS
# ============================================================================


def _get_categories_from_db() -> List[str]:
    """Fetch product categories from database"""
    try:
        from database.connection import get_db

        db = get_db()
        if db and db.is_connected:
            # Get categories collection or distinct from products.
            # NOTE: PyMongo Collection.__bool__ raises NotImplementedError, so
            # a bare `if categories_collection:` raises -- it was swallowed by
            # the surrounding try/except and silently returned [] every time,
            # so DB-backed categories never loaded. Use `is not None`.
            categories_collection = db.db.get_collection("product_categories")
            if categories_collection is not None:
                cats = list(categories_collection.find({}, {"name": 1}))
                if cats:
                    return [c.get("name") for c in cats if c.get("name")]

            # Fallback: get distinct categories from products collection
            products_collection = db.db.get_collection("products")
            if products_collection is not None:
                categories = products_collection.distinct("category")
                if categories:
                    return categories
    except Exception:
        pass
    return []


# ============================================================================
# SCHEMAS
# ============================================================================


# Contact-lens product categories. CL identity fields only apply to these.
# Kept in sync with schemas.py PRODUCT_SCHEMA category enum.
CL_CATEGORIES = ("CONTACT_LENS", "COLORED_CONTACT_LENS", "CL")
# HSN/GST defaults for EVERY category (contact lenses included: 900130 at 5%
# under GST 2.0) come from the canonical table in api/services/gst_rates.py,
# which the POS billing engine (orders.py) also reads, so the product master
# rate always equals what POS bills. No per-category default constants here:
# the old CL_HSN_DEFAULT carried an 8-digit spelling of the HSN that the door
# never stored, and two spellings of one product's HSN split it across two
# rows of the invoice HSN-wise summary and of GSTR-1.
from ..services.gst_rates import (
    gst_rate_for_category,
    hsn_for_category,
    resolve_gst_rate_strict as _gst_strict,
    GST_CATEGORY_TABLE,
)

CL_MODALITIES = ("DAILY", "FORTNIGHTLY", "MONTHLY", "QUARTERLY", "YEARLY", "COLOR")

# Unification step-8: the canonical product-category taxonomy lives in ONE
# place -- the product_master registry. This guard reads its canonical list from
# there instead of hand-maintaining a duplicate.
from ..services.product_master import canonical_categories as _pm_canonical_categories

# Accepted-category superset for the create/update guard. Behaviour-preserving:
# kept as the GST/HSN table keys (the canonical 13 registry categories PLUS the
# legacy aliases + 2-letter UI codes + order-only item_types that older data and
# other call sites still use). The registry's canonical list is a subset of this
# set, so every category the registry knows is accepted, and nothing that was
# accepted before is now rejected. A category MUST normalize (upper/trim) to one
# of these keys; anything blank/null/missing or unrecognized is rejected.
_VALID_CATEGORY_KEYS = frozenset(GST_CATEGORY_TABLE.keys())
# Human-friendly list surfaced in the 422 message: the canonical product
# categories, sourced from the registry (the single source of truth) rather than
# a copy. Same 13 categories as before -- only the source moved.
_VALID_CATEGORY_DISPLAY = tuple(_pm_canonical_categories())


def _pm_error_detail(err):
    """Map a ProductMasterError to the HTTPException `detail`. A duplicate 409
    carries a `conflict` payload, which we surface as a structured body so the FE
    can link to the existing row ('add stock / a variant'); everything else keeps
    the plain string message it always returned (behaviour-preserving)."""
    conflict = getattr(err, "conflict", None)
    if conflict:
        return {
            "message": err.message,
            "code": getattr(err, "code", None) or "DUPLICATE_PRODUCT",
            "existing": conflict,
        }
    return err.message


def _validate_category_or_422(category) -> str:
    """Reject a blank / null / missing / unrecognized product category.

    QA found an uncategorized product billed at the wrong GST rate. The
    AddProductPage already forces category selection at Step 1; this is the
    server-side guard so a direct API call cannot persist a category-less
    product (which would then fall back to a default GST rate at POS).

    Returns the trimmed category string on success; raises HTTP 422 otherwise.
    """
    norm = str(category).strip() if category is not None else ""
    if not norm:
        raise HTTPException(
            status_code=422,
            detail=(
                "Product category is required and cannot be blank. "
                f"Valid categories: {', '.join(_VALID_CATEGORY_DISPLAY)}."
            ),
        )
    if norm.upper() not in _VALID_CATEGORY_KEYS:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Unknown product category '{norm}'. "
                f"Valid categories: {', '.join(_VALID_CATEGORY_DISPLAY)}."
            ),
        )
    return norm


def _resolve_hsn_or_400(category: str, hsn_code) -> str:
    """Guarantee a product is never persisted with a blank HSN.

    STATUTORY GAP (P3): a product created without an hsn_code still resolved a
    gst_rate via the category fallback, but persisted a blank HSN -- so the
    invoice and the GSTR-1 HSN summary (and the Tally export) showed no HSN for
    that line. The GST law requires an HSN on every taxable line.

    Behaviour:
      - an explicit non-blank hsn_code always wins (returned trimmed),
      - otherwise AUTO-MINT the canonical HSN from the category via the single
        source of truth (services/gst_rates.py::hsn_for_category), which is the
        same table POS billing reads, so master == billing,
      - if the category has NO canonical HSN, reject with a clear 400 asking for
        an explicit hsn_code (never silently save a blank one).

    Assumes `category` has already been normalized by _validate_category_or_422.
    Returns the resolved HSN string.
    """
    explicit = str(hsn_code).strip() if hsn_code is not None else ""
    if explicit:
        return explicit
    minted = hsn_for_category(category)
    if minted:
        return str(minted)
    raise HTTPException(
        status_code=400,
        detail=(
            f"HSN code is required: category '{category}' has no canonical HSN "
            "to auto-fill. Please provide an explicit hsn_code so the invoice "
            "and GSTR-1 export carry a valid HSN."
        ),
    )


def _assert_mrp_ge_offer(
    mrp, offer_price, discount_category=None, brand=None, judge_cap=True
) -> None:
    """Refuse an offer above MRP, or deeper than the item's category / luxury-
    brand cap (400), via THE offer-write check (services/pricing_caps.
    offer_write_problem) every offer door and the bulk tools share.

    The cap is enforced here too now (money review 2026-10-19): the till sells
    an HQ offer as-is without counting it against anyone's limit, so a 30%
    offer on a 2%-cap Cartier frame saved here would sell at 30% off. Skips
    silently when either price is missing (partial update with no price
    merge); INVALID_MRP stays pydantic's (create) / legacy-tolerant (update).
    """
    from ..services.pricing_caps import offer_write_problem

    problem = offer_write_problem(mrp, offer_price, discount_category, brand, judge_cap)
    if problem:
        raise HTTPException(status_code=400, detail=problem)


def _validate_product_barcode_or_400(barcode, repo, this_product_id: str):
    """Validate the product's barcode -- the MANUFACTURER's UPC/EAN -- loudly.

    Owner ruling 2026-09-28: IMS keeps its own stock through the per-unit IMS
    barcodes (services/barcode.mint_unit_barcode); the product-level barcode
    holds only the manufacturer's GTIN. (What goes to Shopify/Google is the
    `gtin` ATTRIBUTE -- mirrored to the catalog twin -- which Inventory >
    Manage Barcode and the Add Product form edit; this field is not mirrored.)
    So:
      - Format: it must be a publishable GTIN (services/gtin.py -- 8, 12, 13 or
        14 digits, valid check digit, NOT our own GS1 20-29 in-store range).
        Anything else is rejected with HTTP 400 rather than saved.
      - Uniqueness: a barcode already on a DIFFERENT product is rejected with
        HTTP 409 (the DB also enforces this via the unique sparse index; this
        check gives a clear message before the write).

    Returns the GTIN with spaces/hyphens dropped (store that, so one GTIN is one
    value), or None for a blank / null barcode ("no change / clear it").
    """
    if barcode is None:
        return None
    code = str(barcode).strip()
    if not code:
        # Explicit clear -- nothing to validate.
        return None

    from ..services.gtin import classify_gtin, sanitise_gtin

    reason = classify_gtin(code)
    if reason:
        raise HTTPException(
            status_code=400,
            detail=(
                f"'{code[:40]}' is not a manufacturer barcode ({reason}). Enter the "
                "UPC / EAN printed on the maker's box: 8, 12, 13 or 14 digits with "
                "a valid check digit. IMS barcodes (and codes starting 20-29) "
                "belong on units, not here."
            ),
        )
    code = sanitise_gtin(code)
    _refuse_barcode_held_by_another_product(code, repo, this_product_id)
    return code


def _refuse_barcode_held_by_another_product(code: str, repo, this_product_id: str):
    """HTTP 409 when another product already holds this manufacturer barcode
    (the one rule: product_master.assert_gtin_free)."""
    try:
        _pm.assert_gtin_free(code, repo, this_product_id)
    except _pm.ProductMasterError as err:
        raise HTTPException(status_code=err.status, detail=err.message) from err


# Fields persisted top-level on the product doc only when provided (additive).
# Shared by the single + bulk create paths so neither drifts.
_OPTIONAL_PRODUCT_FIELDS = (
    # BVI-10: discount_category is optional but must be persisted when provided
    # so POS pricing-cap logic can read the right tier (MASS/PREMIUM/LUXURY/…)
    # rather than falling back to MASS 15% on every product.
    "discount_category",
    "cl_series",
    "modality",
    "base_curve",
    "diameter",
    "cl_power",
    "cl_cyl",
    "cl_axis",
    "cl_add",
    "pack_size",
    "sph",
    "cyl",
    "axis",
    "add",
    # Product images: self-hosted /products/image URLs (or vetted absolute
    # URLs) the Add-Product form uploads BEFORE create. This field was
    # collected by the FE but never modelled here, so pydantic silently
    # DROPPED it and every product saved without its images (masked until
    # the GridFS store fix made uploads work at all).
    "images",
    # SAME CLASS OF BUG as `images` above: the Add-Product form has always sent
    # `description` (typed, or written by the "Auto-fill with AI" button), and
    # ProductCreate never modelled it -- so pydantic dropped it and the product
    # saved with no description. shopify_push.build_product_input reads exactly
    # this field for the storefront body, which is why an IMS-catalogued product
    # reached Shopify with an EMPTY description and every listing had to be
    # hand-written. Modelled + persisted now (see ProductCreate.description).
    "description",
)


def _clean_image_urls(v):
    """Shared ProductCreate/ProductUpdate images validator: trim, drop blanks,
    cap 12 entries, each a plausible URL (http(s) absolute or app-relative).
    Returns None for None (field absent) so exclude_unset semantics hold."""
    if v is None:
        return None
    if not isinstance(v, list):
        raise ValueError("images must be a list of URLs")
    out = []
    for item in v:
        s = str(item or "").strip()
        if not s:
            continue
        if len(s) > 600:
            raise ValueError("image URL too long (max 600 chars)")
        if not (
            s.startswith("http://") or s.startswith("https://") or s.startswith("/")
        ):
            raise ValueError(f"image URL must be absolute or app-relative: '{s[:60]}'")
        out.append(s)
        if len(out) > 12:
            raise ValueError("at most 12 images per product")
    return out


# Unification step-9: the ONE canonical product-create door. The FORM
# (POST /products) and BULK (/products/bulk-create) paths build their canonical
# payload here and delegate to product_master.create_via_door so the registry is
# the rulebook at this door too (strict required-field validation), while the
# persisted {product_id, sku} response shape + the additive FORM-only identity
# columns (CL/spectacle power, variant, discount_category) are preserved.
from ..services import product_master as _pm
from ..services.gtin import MANUFACTURER_BARCODE_ATTRIBUTES

# FORM/BULK-only optional top-level columns the canonical core doesn't model but
# this door has always persisted (POS power-grid reads cl_power/sph/base_curve
# top-level; discount_category drives the POS cap tier). Passed to the core as
# `extra_fields` so they round-trip onto the spine without re-deriving anything.
_FORM_EXTRA_FIELDS = ("variant",) + _OPTIONAL_PRODUCT_FIELDS


def _canonical_door_payload(
    product: "ProductCreate", *, as_draft: bool = False
) -> dict:
    """Map a validated flat ProductCreate into the canonical create payload the
    product_master door expects (category + attributes + pricing + identity).

    `as_draft` (Hub Phase 0) flows through to the canonical door so an incomplete
    row persists as catalog_status=DRAFT instead of 422'ing -- still gated by the
    brand+model+category draft floor inside product_master."""
    return {
        "category": product.category,
        "attributes": dict(product.attributes or {}),
        "mrp": product.mrp,
        "offer_price": product.offer_price,
        "sku": product.sku,
        "cost_price": product.cost_price,
        "as_draft": bool(as_draft),
        "discount_category": product.discount_category,
        "hsn_code": product.hsn_code,
        "gst_rate": product.gst_rate,
        "tags": product.tags,
        "weight": product.weight,
        # Flat identity columns -- normalise_door_payload folds these into the
        # registry's attribute keys (brand->brand_name, model->the model field
        # the category's form shows, color->colour_code) so the required-field
        # gate sees them.
        "brand": product.brand,
        "model": product.model,
        "color": product.color,
        "size": product.size,
        "variant_of": getattr(product, "variant_of", None) or None,
        "family_opt_out": bool(getattr(product, "family_opt_out", False)),
    }


def _form_extra_fields(product: "ProductCreate") -> dict:
    """The additive FORM-only top-level columns to persist on the spine
    (variant + the CL/spectacle identity + discount_category). None values are
    dropped by the core; canonical keys are never overridden."""
    out: dict = {}
    for f in _FORM_EXTRA_FIELDS:
        v = getattr(product, f, None)
        if v is not None:
            out[f] = v
    return out


def _create_via_canonical_door(
    product: "ProductCreate",
    current_user: dict,
    *,
    source: str,
    as_draft: bool = False,
    distinct_from: Optional[list] = None,
    import_fields: Optional[dict] = None,
) -> dict:
    """Delegate a FORM/BULK create to the ONE canonical product_master door.

    Maps ProductMasterError -> the same HTTP codes this router already used
    (422 validation / 400 MRP-or-SKU). Returns the created canonical spine doc
    (with product_id + sku). Assumes the repo is available (caller checked).

    `as_draft` (Hub Phase 0) lets an incomplete product persist as a DRAFT.
    `import_fields` (the IMPORT door only) are the import's own columns --
    where it came from, its reviewer notes, who imported it; with them the
    product is born DRAFT and held for approval (import_pending)."""
    from ..dependencies import (
        get_audit_repository as _get_audit_repository,
        get_db as _get_db_dep,
    )

    db = _get_db_dep()
    variant_repo = None
    try:
        if db is not None and getattr(db, "is_connected", False):
            from database.repositories.catalog_variant_repository import (
                CatalogVariantRepository,
            )

            variant_repo = CatalogVariantRepository(
                db.get_collection("catalog_variants")
            )
    except Exception:  # noqa: BLE001 - mirror is fail-soft; never block a create
        variant_repo = None

    # Additive door columns. (No website flag: the brand default decides it
    # live at push time -- owner D6.)
    extra = _form_extra_fields(product)
    if distinct_from:
        extra["distinct_from"] = distinct_from
    payload = _canonical_door_payload(product, as_draft=as_draft)
    if import_fields:
        extra.update(import_fields)
        payload["import_pending"] = True

    try:
        return _pm.create_via_door(
            payload,
            source=source,
            actor=current_user.get("user_id"),
            # Cataloguer attribution: the JWT already carries the username, so
            # the display name is stamped without a users lookup.
            actor_name=current_user.get("username"),
            extra_fields=extra,
            product_repo=get_product_repository(),
            variant_repo=variant_repo,
            audit_repo=_get_audit_repository(),
            # An import is born DRAFT whatever it carries: a person approves it.
            force_draft=bool(import_fields),
            db=db,
        )
    except _pm.ProductMasterError as err:
        if source == "FORM":
            _revive_typed_discarded_draft(err, product, current_user, db)
        raise HTTPException(
            status_code=err.status, detail=_pm_error_detail(err)
        ) from err


def _revive_typed_discarded_draft(err, product: "ProductCreate", current_user: dict, db) -> None:
    """Add product meets the SAME answer the PO door gives (R1-64): an item
    typed again as the same kind of product as a draft an admin discarded
    gets that draft back (product_master.revive_discarded_draft) -- in Needs
    review, provisional, at the MRP typed now -- and the 409 names it as the
    ordered draft it is, so the popup leads to finishing it in the editor
    instead of an "Inactive (archived)" dead end. Fail-soft: the 409 stands
    as it was when the revive cannot run."""
    conflict = getattr(err, "conflict", None) or {}
    if err.status != 409 or not conflict.get("product_id"):
        return
    try:
        from ..dependencies import get_audit_repository as _get_audit_repository

        repo = get_product_repository()
        found = repo.find_by_id(conflict["product_id"]) if repo is not None else None
        if not _pm.revivable_discarded_draft(
            found, category=_pm.resolve_category(product.category)
        ):
            return
        if _pm.revive_discarded_draft(
            conflict["product_id"],
            repo,
            db=db,
            actor=current_user.get("user_id"),
            mrp=product.mrp,
            audit_repo=_get_audit_repository(),
        ):
            err.conflict = _pm.existing_product_summary(repo.find_by_id(conflict["product_id"]))
    except Exception:  # noqa: BLE001 - the duplicate answer stands
        logger.warning("[PRODUCTS] revive on Add product failed", exc_info=True)


def _build_product_data(product: "ProductCreate", created_by, created_by_name=None) -> dict:
    """Map a validated ProductCreate into the persisted product doc.

    Single source of truth for the create payload shape, shared by the single
    create_product path so callers can
    never drift. Assumes the caller has ALREADY run _validate_category_or_422
    (so product.category is normalized) and _assert_mrp_ge_offer.

    HSN / GST: an explicit value wins; otherwise fall back to the canonical
    category->(hsn, rate) table so the master rate a product is created with
    equals what POS bills it (see api/services/gst_rates.py).
    """
    hsn_code = product.hsn_code or hsn_for_category(product.category)
    if product.gst_rate is not None:
        gst_rate = product.gst_rate
    else:
        gst_rate = gst_rate_for_category(product.category)

    product_data = {
        "sku": product.sku,
        "category": product.category,
        "brand": product.brand,
        "model": product.model,
        "variant": product.variant,
        "color": product.color,
        "size": product.size,
        "mrp": product.mrp,
        "offer_price": product.offer_price,
        "hsn_code": hsn_code,
        "gst_rate": gst_rate,
        "attributes": product.attributes or {},
        "is_active": True,
        "created_by": created_by,
    }
    # Cataloguer attribution (additive): display name alongside the id, matching
    # the canonical door's normalise_payload stamp.
    if created_by_name:
        product_data["created_by_name"] = created_by_name

    # Persist optional identity fields top-level only when provided (additive).
    for _f in _OPTIONAL_PRODUCT_FIELDS:
        _v = getattr(product, _f, None)
        if _v is not None:
            product_data[_f] = _v

    return product_data


class DistinctFromAnswer(BaseModel):
    """'It's a different product' (owner 2026-11-01): the product it is not,
    and why. Who and when are stamped by the server."""

    product_id: str = Field(..., min_length=1, max_length=120)
    reason: str = Field(..., min_length=1, max_length=300)


class ProductCreate(BaseModel):
    # SKU is AUTO-MINTED by the canonical door (product_master.mint_unique_sku)
    # when not supplied, so it is OPTIONAL. A supplied (legacy/imported) SKU is
    # still accepted as-is and never re-minted. The FE no longer fabricates a
    # client-side SKU; it omits this field so the clean semantic SKU is minted.
    sku: Optional[str] = None
    category: str
    brand: str
    model: str
    variant: Optional[str] = None
    # Model families (G1, owner 2026-10-18): the model's lead product_id when
    # this is a new colour/size of it (Add Product's same-model banner), and
    # 'This is a different model' (no automatic link).
    variant_of: Optional[str] = Field(None, max_length=120)
    family_opt_out: bool = False
    # "Same model, written differently" (owner 2026-11-01): ONLY the Add
    # Product form and its edit form send it -- CSV import, clone and PO
    # lines never do. A same colour + size twin under another spelling
    # (RB4340 / 4340) not answered in distinct_from -> 409 NEAR_DUPLICATE.
    check_near_duplicates: bool = False
    distinct_from: Optional[List[DistinctFromAnswer]] = Field(None, max_length=20)
    color: Optional[str] = None
    size: Optional[str] = None
    mrp: float = Field(..., gt=0)
    offer_price: float = Field(..., gt=0)
    # Hub Phase 0: the per-unit COST that purchase needs. Required for a product
    # to reach catalog "done" (catalog_status ACTIVE) and be purchasable; it is
    # NOT a create-blocker -- a create without it succeeds and lands DRAFT with
    # cost_price named in done_gaps (cost is often only known later, at GRN).
    cost_price: Optional[float] = Field(default=None, ge=0)
    hsn_code: Optional[str] = None
    # Persisted as `gst_rate` — the key seed data, reports and billing all
    # read. Was previously `tax_rate`, which no reader looked at.
    gst_rate: Optional[float] = None
    attributes: Optional[dict] = None
    # The storefront body copy the Add-Product form collects (typed, or drafted
    # by the "Auto-fill with AI" button). Was NEVER modelled here, so pydantic
    # silently dropped it on every create and no IMS-born product ever carried a
    # description to Shopify. Optional + additive.
    description: Optional[str] = None
    # Grams -- the same `weight` key PUT /products/{id} writes and the form
    # reads back. Was never modelled here, so pydantic dropped it on every
    # create and the same-model chip had no weight to copy (audit F69).
    weight: Optional[float] = Field(default=None, ge=0)
    # Governed product tags (step-12). Accepts a list or a comma-separated
    # string; normalised (lowercase/trim/dedupe) server-side via the canonical
    # door so FORM/BULK/CATALOG all yield an identical `tags` array. Tags back
    # the Shopify-shape smart-collection tag rules (step-13).
    tags: Optional[Union[List[str], str]] = None
    # BVI-10 fix: discount_category drives the pricing-cap tier (MASS/PREMIUM/
    # LUXURY/NON_DISCOUNTABLE). Was silently dropped on create so POS always
    # fell back to MASS 15% even for LUXURY products. Optional + additive;
    # None means the POS fallback reads the product's `category` field instead.
    discount_category: Optional[str] = None

    @field_validator("discount_category", mode="before")
    @classmethod
    def _validate_discount_category(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        normed = str(v).strip().upper()
        if normed not in _VALID_DISCOUNT_CATEGORIES:
            raise ValueError(
                f"Invalid discount_category '{v}'. "
                f"Allowed: {sorted(_VALID_DISCOUNT_CATEGORIES)}"
            )
        return normed

    # ---- Contact-lens (CL) identity fields. All optional + additive. ----
    cl_series: Optional[str] = None
    modality: Optional[str] = None
    base_curve: Optional[float] = None
    diameter: Optional[float] = None
    cl_power: Optional[float] = None
    cl_cyl: Optional[float] = None
    cl_axis: Optional[int] = Field(default=None, ge=0, le=180)
    cl_add: Optional[float] = None
    pack_size: Optional[int] = Field(default=None, ge=1)
    # ---- Spectacle-lens power identity (drives the stock power grid). Additive. ----
    sph: Optional[float] = None
    cyl: Optional[float] = None
    axis: Optional[int] = Field(default=None, ge=0, le=180)
    add: Optional[float] = None
    # ---- Product images (self-hosted /products/image URLs uploaded before
    # create; the door persists them onto the spine via extra_fields). ----
    images: Optional[List[str]] = None

    @field_validator("images", mode="before")
    @classmethod
    def _validate_images(cls, v):
        return _clean_image_urls(v)
    # No `sync_to_shopify` here: the brand default always decides (owner
    # 2026-09-29, D6); a stale client that still sends one is ignored.


class ReviewNote(BaseModel):
    """One thing an import tool noticed about a product, for the person who
    reviews it (e.g. 'brand spelled BRUBERRY in TechCherry'). Stored on the
    product row only -- never on the catalogue copy, never sent to Shopify."""

    code: str = Field(..., min_length=1, max_length=60)
    message: str = Field(..., min_length=1, max_length=500)
    severity: Literal["info", "warning", "problem"] = "warning"
    # The product field the note is about, and what the tool suggests for it.
    field: Optional[str] = Field(None, max_length=60)
    suggestion: Optional[str] = Field(None, max_length=200)


class ImportSource(BaseModel):
    """Where an imported product came from. `system` + `key` name the legacy
    item for good: the same pair imported again is refused (409
    ALREADY_IMPORTED), so a migration run can be repeated safely."""

    system: str = Field(..., min_length=1, max_length=40, pattern=r"^[A-Za-z0-9_-]+$")
    key: str = Field(..., min_length=1, max_length=300)
    # The legacy item as it was written there, its group, its old barcodes,
    # the pages the details came from, and the run that brought it in.
    label: Optional[str] = Field(None, max_length=300)
    group: Optional[str] = Field(None, max_length=200)
    barcodes: Optional[List[str]] = Field(None, max_length=50)
    urls: Optional[List[str]] = Field(None, max_length=10)
    batch: Optional[str] = Field(None, max_length=80)


class ProductImport(ProductCreate):
    """POST /products/import: a product plus where it came from and what the
    import tool wants a person to look at."""

    import_source: ImportSource
    review_notes: List[ReviewNote] = Field(default_factory=list, max_length=50)


class ProductUpdate(BaseModel):
    # An explicit rename. The display name is minted at create and never
    # re-derived on edit; this is the one door that moves it, and the mirror
    # (product_master.mirror_update_to_catalog_twin) carries it to the twin's
    # title -> Shopify (sync audit gap #3).
    name: Optional[str] = None
    category: Optional[str] = None
    brand: Optional[str] = None
    model: Optional[str] = None
    color: Optional[str] = None
    # The Add Product edit form's "same model, written differently" check
    # (ProductCreate); never stored as sent.
    check_near_duplicates: bool = False
    distinct_from: Optional[List[DistinctFromAnswer]] = Field(None, max_length=20)
    # Hub Phase 0: a partial attributes patch. This is the ONLY spine-restamp
    # door, and several categories carry their catalog-done required fields IN
    # attributes, not in the flat brand/model/color columns the overlay covers --
    # CONTACT_LENS/COLORED_CONTACT_LENS need power + expiry_date, OPTICAL_LENS
    # needs index + coating. Without an attributes channel a DRAFT missing only
    # one of those could NEVER be completed/promoted here. Deep-merged onto the
    # existing attributes before the restamp so the done-rule sees the filled gap.
    attributes: Optional[dict] = None
    mrp: Optional[float] = Field(None, gt=0)
    offer_price: Optional[float] = Field(None, gt=0)
    # Hub Phase 0: editing cost_price can complete a DRAFT (auto-flip ACTIVE) or,
    # if cleared on a live row, trip the never-demote guard.
    cost_price: Optional[float] = Field(None, ge=0)
    hsn_code: Optional[str] = None
    gst_rate: Optional[float] = None
    is_active: Optional[bool] = None
    # Governed product tags (step-12). Same normalisation as create; an explicit
    # empty list clears all tags.
    tags: Optional[Union[List[str], str]] = None
    # BVI-10 fix: allow updating the discount cap tier on existing products.
    discount_category: Optional[str] = None

    @field_validator("discount_category", mode="before")
    @classmethod
    def _validate_discount_category(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        normed = str(v).strip().upper()
        if normed not in _VALID_DISCOUNT_CATEGORIES:
            raise ValueError(
                f"Invalid discount_category '{v}'. "
                f"Allowed: {sorted(_VALID_DISCOUNT_CATEGORIES)}"
            )
        return normed

    # Scan-to-sell barcode persisted on the product master. Moved here from the
    # retired (unvalidated) /admin/products PUT so the Inventory "Save barcode"
    # action writes through the SAME validated update path as every other field.
    barcode: Optional[str] = None
    # Catalog Manager edit-in-place: the two QuickAdd-captured fields the update
    # schema lacked. `description` mirrors onto the catalog_products twin below
    # (same fail-soft block as price/gst); `weight` is grams, matching the
    # create form's top-level field.
    description: Optional[str] = None
    weight: Optional[float] = Field(None, ge=0)
    # The import tool's notes on an imported product (ProductImport): the
    # reviewer dismisses them by saving the list without them ([] = all).
    review_notes: Optional[List[ReviewNote]] = Field(None, max_length=50)
    # Product images (replaces the whole array; same validation as create).
    images: Optional[List[str]] = None

    @field_validator("images", mode="before")
    @classmethod
    def _validate_images(cls, v):
        return _clean_image_urls(v)

    # ---- Per-product reorder configuration. Moved here from the retired
    # /admin/products PUT (the Reorder dashboard's only writer) so reorder
    # settings persist through the validated path. All optional + additive.
    # The reorder LEVEL is not here: it is per shop (owner ruling D12),
    # written by PUT /inventory/reorder-levels/{product_id}. ----
    # ge=-1: -1 is the owner's "no auto-reorder" sentinel (reorder_policy.py),
    # so the Reorder dashboard can explicitly disable a product again.
    reorder_quantity: Optional[int] = Field(None, ge=-1)
    max_stock: Optional[int] = Field(None, ge=0)
    lead_time_days: Optional[int] = Field(None, ge=0)
    # ---- Contact-lens (CL) identity fields. All optional + additive. ----
    cl_series: Optional[str] = None
    modality: Optional[str] = None
    base_curve: Optional[float] = None
    diameter: Optional[float] = None
    cl_power: Optional[float] = None
    cl_cyl: Optional[float] = None
    cl_axis: Optional[int] = Field(None, ge=0, le=180)
    cl_add: Optional[float] = None
    pack_size: Optional[int] = Field(None, ge=1)
    # ---- Spectacle-lens power identity (drives the stock power grid). Additive. ----
    sph: Optional[float] = None
    cyl: Optional[float] = None
    axis: Optional[int] = Field(None, ge=0, le=180)
    add: Optional[float] = None


# ----------------------------------------------------------------------------
# Bulk pricing / offer schemas
# ----------------------------------------------------------------------------
# Both bulk operations share the same scope filter (category / brand / store)
# and a dry-run-first contract: `apply` defaults to False so the caller always
# previews the per-row before/after + cap classification before any write.


class BulkScopeFilter(BaseModel):
    """Optional filters narrowing the set of products a bulk op touches.
    All combine with AND. `store_id` restricts to products that have stock at
    that store (price itself is a global product-master field, not per-store)."""

    category: Optional[str] = None
    brand: Optional[str] = None
    store_id: Optional[str] = None
    # Hard ceiling on the rows a single op can touch -- a guard against an empty
    # filter sweeping the whole catalog by accident.
    limit: int = Field(default=5000, ge=1, le=20000)
    # L1-F47: apply=True must name EVERY row the operator reviewed in the
    # preview, with the prices that preview showed (see _reviewed_states).
    expected: Optional[List["BulkReviewedRow"]] = Field(default=None, max_length=20000)


class BulkReviewedRow(BaseModel):
    """One previewed row as the operator saw it: its id, the MRP / offer
    price BEFORE the change and the row's version."""

    product_id: str = Field(..., min_length=1)
    mrp: float = Field(..., allow_inf_nan=False)
    offer_price: float = Field(..., allow_inf_nan=False)
    # D94: the row's version in that preview (the preview row's `version`).
    version: str = Field(..., max_length=64)


class BulkPriceRequest(BulkScopeFilter):
    """Apply a percentage or flat-amount delta to the offer (selling) price,
    the MRP, or both, across the filtered set.

      mode      = "PERCENT" | "FLAT"
      target    = "OFFER" | "MRP" | "BOTH"
      amount    = signed delta. PERCENT: +5 raises 5%, -5 cuts 5%.
                  FLAT: +100 adds Rs 100, -100 subtracts Rs 100.

    Dry-run by default; pass apply=True to commit the rows that pass validation.
    """

    mode: str = Field(default="PERCENT")
    target: str = Field(default="OFFER")
    amount: float = Field(...)
    apply: bool = False
    reason: Optional[str] = None

    @field_validator("amount")
    @classmethod
    def _amount_finite(cls, v: float) -> float:
        # BUG-108 residual: amount was unbounded, so NaN/Infinity slipped through
        # (the handler's `new_offer <= 0` guard can't catch NaN -> mrp/offer_price
        # written as NaN). Reject non-finite up front. Left otherwise unbounded so
        # a legitimate large flat delta still applies.
        import math

        if v is None or not math.isfinite(v):
            raise ValueError("amount must be a finite number")
        return v


class BulkOfferRequest(BulkScopeFilter):
    """Create or clear an offer across the filtered set.

      action = "SET"   -> set offer_price. Either:
                            - discount_percent (e.g. 10 -> offer = MRP * 0.90), or
                            - offer_price (an explicit flat price)
               "CLEAR" -> reset offer_price back up to MRP (removes the offer).

    Dry-run by default; pass apply=True to commit the rows that pass validation.
    """

    action: str = Field(default="SET")
    discount_percent: Optional[float] = Field(default=None, ge=0, le=100)
    offer_price: Optional[float] = Field(default=None, gt=0)
    apply: bool = False
    reason: Optional[str] = None


BulkScopeFilter.model_rebuild()
BulkPriceRequest.model_rebuild()
BulkOfferRequest.model_rebuild()


# ============================================================================
# ENDPOINTS
# ============================================================================


@router.get("")
async def list_products(
    category: Optional[str] = Query(None),
    brand: Optional[str] = Query(None),
    # 100 characters: far past any name or code typed or scanned at the
    # till or the counter, and no pasted wall of text builds a huge regex.
    search: Optional[str] = Query(None, max_length=100),
    match: Optional[str] = Query(
        None,
        pattern="^anywhere$",
        description=(
            "'anywhere' = the purchase-order product box's wide search: the "
            "model number anywhere in the model, brands spelt with or without "
            "spaces/hyphens, colour words, the GTIN (audit F21). Absent = the "
            "till's rule: every word STARTS a word of brand / model / name / "
            "model name / subbrand, or the start of SKU / variant / barcode, "
            "or the search is the maker's complete GTIN, exactly, in any "
            "spelling of the one code (POS, goods receipt and every other "
            "search box)."
        ),
    ),
    tag: Optional[str] = Query(
        None, description="Filter to products carrying this normalised tag"
    ),
    created_by: Optional[str] = Query(
        None,
        description=(
            "Cataloguer attribution filter: only products created by this "
            "user_id (the value stamped in each product's created_by)."
        ),
    ),
    store_id: Optional[str] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    is_active: Optional[str] = Query(
        None,
        pattern="^(true|false|all)$",
        description=(
            "Tri-state active filter. Absent = legacy per-path behaviour "
            "(default path returns inactive too; search/brand/category paths "
            "are active-only). 'true'/'false' filter explicitly; 'all' returns "
            "everything (Catalog Manager 'include inactive')."
        ),
    ),
    photo: Optional[str] = Query(
        None,
        pattern="^(has|missing)$",
        description=(
            "Photo filter. 'has' = a usable photo by the Shopify push's own "
            "predicate (an absolute http(s) URL on the product's catalog "
            "twin, the doc the push reads), 'missing' = none -- the "
            "Missing-photos work list. Every row also carries has_photo + "
            "online (LIVE / QUEUED / OFF / BLOCKED), computed here."
        ),
    ),
    # ---- The Catalog page's sort + filters (owner 2026-10-12). ALL optional:
    # a caller sending none of them gets exactly the legacy list below. Any
    # one of them routes through services/catalog_list (one query for the
    # page AND its count, sorted on the server across the whole result).
    sort: Optional[str] = Query(None, pattern=_catalog_list.SORT_PATTERN),
    frame_color: Optional[str] = Query(None, max_length=_catalog_list.LIST_MAX),
    lens_colour: Optional[str] = Query(None, max_length=_catalog_list.LIST_MAX),
    gender: Optional[str] = Query(None, max_length=_catalog_list.LIST_MAX),
    shape: Optional[str] = Query(None, max_length=_catalog_list.LIST_MAX),
    frame_type: Optional[str] = Query(None, max_length=_catalog_list.LIST_MAX),
    frame_material: Optional[str] = Query(None, max_length=_catalog_list.LIST_MAX),
    updated_by: Optional[str] = Query(
        None,
        max_length=_catalog_list.LIST_MAX,
        description="Last edited by any of these user_ids (comma-separated); 'none' = never edited.",
    ),
    date_on: Optional[str] = Query(None, pattern="^(added|edited)$"),
    date_from: Optional[str] = Query(
        None, pattern=_catalog_list.DATE_PATTERN, description="India day, included."
    ),
    date_to: Optional[str] = Query(
        None, pattern=_catalog_list.DATE_PATTERN, description="India day, included."
    ),
    flag: Optional[str] = Query(None, pattern=_FLAG_FILTER_PATTERN),
    group: Optional[str] = Query(
        None,
        pattern="^model$",
        description="'model' = one row per model (its colours and sizes folded in, G1).",
    ),
    current_user: dict = Depends(get_current_user),
):
    """List active catalog products with optional search / brand / category
    filters. `store_id` is accepted (kept for backwards-compat) but does NOT
    filter the result set - the canonical Stock Ledger at /inventory/stock
    is the per-store on-hand view. POS search uses this endpoint so a SKU
    that's in the catalog can always be looked up at any store the user has
    access to."""
    from ..services.cache import cache
    from ..services.online_catalog import stamp_online_state
    from ..services.product_master import is_import_pending, is_ordered_draft, resolve_category

    # Direct-call safety: several unit suites invoke this handler as a plain
    # function WITHOUT the newer kwargs, so `created_by` arrives as its
    # truthy FastAPI Query default object. Treat anything that is not a
    # non-blank string as "absent" (HTTP callers always deliver a str/None).
    if not isinstance(created_by, str) or not created_by.strip():
        created_by = None
    if not isinstance(photo, str):
        photo = None
    anywhere = match == "anywhere"

    # The Catalog page's sort + filters (same direct-call safety: a Query
    # default object or a blank string is "absent").
    def _opt(v):
        return v.strip() if isinstance(v, str) and v.strip() else None

    # Every option filter is a tick-box multi-select (owner 2026-11-01):
    # 'a,b' = a OR b, one value = an old single-value link; validated and
    # capped (catalog_list.choices).
    _many = _catalog_list.choices
    try:
        new = {
            "sort": _opt(sort),
            "updated_by": _many(updated_by),
            "date_on": _opt(date_on),
            "date_from": _opt(date_from),
            "date_to": _opt(date_to),
            "flag": _many(flag),
            "group": _opt(group),
            "attributes": {
                k: _many(v)
                for k, v in (
                    ("frame_color", frame_color),
                    ("lens_colour", lens_colour),
                    ("gender", gender),
                    ("shape", shape),
                    ("frame_type", frame_type),
                    ("frame_material", frame_material),
                )
                if _many(v)
            },
        }
        ticked = {
            "category": _many(category),
            "brand": _many(brand),
            "created_by": _many(created_by),
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    # One ticked value keeps the legacy path (old links, the till search);
    # two or more need the list path, which reads them as OR.
    use_catalog_list = any(new.values()) or any(len(v) > 1 for v in ticked.values())
    if "archived" in new["flag"] and not (
        set(current_user.get("roles") or []) & _ARCHIVE_VIEW_ROLES
    ):
        raise HTTPException(
            status_code=403, detail="Only an admin can see archived products"
        )
    if "archived" in new["flag"] and len(new["flag"]) > 1:
        # Archived is a view of its own: mixed with live flags the page would
        # give deleted rows live-row actions.
        raise HTTPException(
            status_code=400, detail="Archived cannot be combined with other flags"
        )
    if "mine" in new["flag"]:
        # "Flagged on my entries" depends on who asks: part of the cache key.
        new["me"] = current_user.get("user_id")
    if use_catalog_list:
        try:
            _catalog_list.ist_day_bounds(new["date_from"], new["date_to"])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    def _stamped(result: Dict[str, Any]) -> Dict[str, Any]:
        # Photo / online truth is stamped on EVERY response, cache hit or
        # miss: a push or a photo edit must show on the next load, not after
        # the 5-minute listing TTL. The stamp is idempotent; only the product
        # rows themselves are cached.
        try:
            from ..dependencies import get_db as _gdb

            conn = _gdb()
            live_db = conn if getattr(conn, "is_connected", False) else None
        except Exception:  # noqa: BLE001 - a listing must never fail on this
            live_db = None
        stamp_online_state(live_db, result.get("products") or [])
        # The catalogue's 'Ordered - finish it' reads the one rule, never the
        # raw mark (a row finished before the mark was cleared is finished).
        for p in result.get("products") or []:
            p["ordered_draft"] = is_ordered_draft(p)
            p["import_pending"] = is_import_pending(p)
        return result

    # Cataloguer-attribution posture (panel finding 4): attribution is a
    # MANAGER surface. Non-manager roles get neither the created_by filter
    # nor the attribution fields on the returned docs -- otherwise any staff
    # account could reconstruct the exact roster + per-user counts that
    # GET /products/cataloguers deliberately withholds from them.
    can_see_attribution = _sees_attribution(current_user)
    if (created_by or new["updated_by"]) and not can_see_attribution:
        raise HTTPException(
            status_code=403,
            detail="Your role does not have access to the cataloguer filter",
        )

    # Category-filter fix: products store CANONICAL categories (SUNGLASS/FRAME),
    # but callers send short codes (SG/FR) or legacy plurals. Normalise the param
    # to canonical when resolvable (fail-open pass-through otherwise) BEFORE the
    # cache key so both spellings share one cache entry.
    if category:
        category = resolve_category(category) or category

    # Build cache key from query params. NOTE: store_id is cache-key/back-compat
    # only -- list_products is a GLOBAL catalog lookup (POS must find any SKU at
    # any store the user can access), so it is intentionally NOT store-scoped and
    # must not call validate_store_access here.
    active_store = store_id or current_user.get("active_store_id", "")
    # The caller's attribution tier is part of the key: manager responses
    # carry created_by/updated_by fields that are STRIPPED for staff, and the
    # two shapes must never cross-serve from the cache.
    _tier = "mgr" if can_see_attribution else "staff"
    # Same for cost: counter roles get the rows without cost_price / landed_cost
    # (F60, owner ruling 2026-09-29), so the cost tier is part of the key too.
    _cost_tier = "cost" if can_see_cost(current_user, "product") else "nocost"
    cache_key = (
        f"products:{active_store}:{category}:{brand}:{search}:{tag}:{skip}:{limit}"
        f":{is_active}:{created_by}:{_tier}:{photo}:{anywhere}:{_cost_tier}"
    )
    if use_catalog_list:
        # EVERY catalog-list parameter is in the key (lesson of #1161 / #1170:
        # two different filters or sorts must never share a cached page) --
        # the whole dict, so a parameter added later cannot be forgotten.
        import json as _json

        cache_key += ":cl:" + _json.dumps(new, sort_keys=True)
    cached = cache.get(cache_key)
    if cached is not None:
        return _stamped(cached)

    repo = get_product_repository()

    # The photo filter is the push predicate (Python, one place) over the
    # product's catalog twin -- it cannot be a Mongo filter without a second
    # implementation of the rule. So a photo-filtered page scans the whole
    # filtered set, stamps, filters, then slices. ponytail: the catalog is
    # ~80 rows; move the photo flag onto the doc at write time if it ever
    # passes the scan cap.
    _scan = photo is not None
    _skip, _limit = (0, _PHOTO_SCAN_CAP) if _scan else (skip, limit)

    if repo is not None:
        # Tri-state is_active resolution. When the param is ABSENT each path
        # keeps its legacy behaviour EXACTLY: the filtered paths force
        # active-only (repo default True) and the default no-filter path
        # returns inactive products too (no filter). An explicit value applies
        # uniformly: true -> active only, false -> inactive only, all -> no
        # filter.
        if is_active is None:
            filtered_active: Optional[bool] = True
            default_active: Optional[bool] = None
        elif is_active == "all":
            filtered_active = None
            default_active = None
        else:
            filtered_active = is_active == "true"
            default_active = filtered_active

        if use_catalog_list:
            # ONE query for the page and its count. The search box keeps the
            # till's own word rule (or the wide one with match=anywhere) --
            # reused, never changed.
            query = _catalog_list.list_query(
                category=[resolve_category(c) or c for c in ticked["category"]],
                brand=ticked["brand"],
                is_active=filtered_active,
                created_by=ticked["created_by"],
                updated_by=new["updated_by"],
                attributes=new["attributes"],
                date_on=new["date_on"],
                date_from=new["date_from"],
                date_to=new["date_to"],
                flag=new["flag"],
                me=current_user.get("user_id"),
            )
            if search:
                query = (
                    repo._product_search_query(search, query)
                    if anywhere
                    else repo._search_query(search, list(repo.SEARCH_FIELDS), query)
                )
            if new["group"]:
                products, total_count = _catalog_list.group_page(
                    repo.collection, query, new["sort"] or "edited", _skip, _limit,
                    archived=new["flag"] == ["archived"],
                )
            else:
                products = _catalog_list.page(
                    repo.collection, query, new["sort"] or "edited", _skip, _limit
                )
                total_count = repo.count(query)
            if can_see_attribution:
                from ..dependencies import get_db as _people_db

                _catalog_list.stamp_people(_people_db(), products)
        else:
            # R16: a failed products read -- search, brand, category chip or
            # the plain list -- is a 503 (the global search and the counter
            # show "Could not ... Retry"), never a 200 "no products", and never
            # a cached empty page that outlives the outage.
            try:
                products, total_count = _read_product_page(
                    repo, search=search, brand=brand, category=category,
                    filtered_active=filtered_active, default_active=default_active,
                    created_by=created_by, anywhere=anywhere, skip=_skip, limit=_limit,
                )
            except Exception as exc:
                raise HTTPException(
                    status_code=503,
                    detail="Products could not be read right now. Try again.",
                ) from exc

        # Tag filter (step-12). Normalise the requested tag the SAME way tags are
        # stored, then keep products whose normalised `tags` array contains it.
        if tag:
            from ..services import product_master as _pm_tags

            wanted = _pm_tags.normalise_tags(tag)
            if wanted:
                want = wanted[0]
                products = [
                    p
                    for p in products
                    if want in _pm_tags.normalise_tags(p.get("tags"))
                ]

        # NOTE: `store_id` is INTENTIONALLY a no-op here for the product
        # search. The earlier in-place filter attempted `async for` on a
        # SYNC pymongo cursor (TypeError: 'Cursor' object is not async
        # iterable) -> the wrapping `except Exception: pass` swallowed it
        # silently, leaving the list unfiltered in prod. We now skip that
        # filter on purpose so POS search returns every catalog product
        # the store CAN sell (matching /inventory/stock semantics: every
        # active product appears, on_hand may be zero). This keeps the
        # QA-reported invariant - if POS shows a SKU at a store, the
        # Stock Ledger MUST show the same SKU at the same store. Per-SKU
        # on-hand quantities are surfaced via /inventory/stock, not here.

        # Owner bug 2026-07-05 ("unable to see images of the products"): the
        # POS grid + other consumers read the SINGULAR `image_url`, but spine
        # docs carry an `images` ARRAY -- so every image silently rendered as
        # the placeholder icon even though the files load fine. Stamp the
        # alias here (single-brain fix for every consumer of this list). It is
        # PHOTO 1 (product_master.main_photo, owner 2026-10-12): a stored
        # image_url no longer outranks the photo order the product page sets.
        for p in products:
            first = _pm.main_photo(p)
            if first:
                p["image_url"] = first

        _strip_attribution(products, current_user)
        products = mask_cost_list(products, current_user, "product")

        if _scan:
            # Stamp first (the filter reads the stamped value), then keep the
            # rows the caller asked for and page THEM.
            _stamped({"products": products})
            want = photo == "has"
            products = [p for p in products if p.get("has_photo") is want]
            total_count = len(products)
            products = products[skip : skip + limit]

        # LEGACY CONTRACT: `total` stays the PAGE length (pinned by existing
        # consumers/tests). `total_count` is the additive true pre-slice count
        # of the applied repo filter, feeding the Catalog Manager pagination.
        total = len(products)
        result = {"products": products, "total": total, "total_count": total_count}
        cache.set(cache_key, result, ttl=cache.TTL_MEDIUM)
        return _stamped(result)

    # R16: no database connection is a failed read (503), never "no products".
    raise HTTPException(
        status_code=503, detail="Products could not be read right now. Try again."
    )


def _read_product_page(repo, *, search, brand, category, filtered_active, default_active,
                       created_by, anywhere, skip, limit):
    """The non-catalog-list products page and its count. Every read is strict:
    a database error raises (the caller answers 503), it never reads as an
    empty catalogue."""
    if search:
        kw = dict(is_active=filtered_active, created_by=created_by, anywhere=anywhere, strict=True)
        return (
            repo.search_products(search, category, skip=skip, limit=limit, **kw),
            repo.count_search_products(search, category, **kw),
        )
    if brand:
        kw = dict(is_active=filtered_active, created_by=created_by, strict=True)
        return (
            repo.find_by_brand(brand, category, skip=skip, limit=limit, **kw),
            repo.count_by_brand(brand, category, **kw),
        )
    if category:
        kw = dict(is_active=filtered_active, created_by=created_by, strict=True)
        return (
            repo.find_by_category(category, skip=skip, limit=limit, **kw),
            repo.count_by_category(category, **kw),
        )
    _filter = {} if default_active is None else {"is_active": default_active}
    if created_by:
        _filter["created_by"] = created_by
    return repo.find_many(_filter, skip=skip, limit=limit, strict=True), repo.count(_filter, strict=True)


def _stamped_distinct_from(answers, repo, current_user: dict, *, me: dict, stored=None) -> Optional[list]:
    """The save's 'It's a different product' answers, stamped by the server
    (product_master.stamp_distinct_from); None when there are none."""
    if not answers:
        return None
    try:
        return _pm.stamp_distinct_from(
            [a.model_dump() for a in answers],
            repo,
            actor=current_user.get("user_id"),
            actor_name=current_user.get("username"),
            stored=stored,
            me=me,
        )
    except _pm.ProductMasterError as err:
        raise HTTPException(status_code=err.status, detail=_pm_error_detail(err)) from err


def _refuse_near_duplicate(repo, spine: dict, me: Optional[dict] = None) -> None:
    """409 NEAR_DUPLICATE for an unanswered same colour + size twin of this
    model under another spelling. An exact twin is the create door's own 409,
    so it is left to the door."""
    if _pm.identity_conflict(spine, repo, self_id=(me or {}).get("product_id")) is not None:
        return
    err = _pm.near_duplicate_conflict(getattr(repo, "collection", None), spine, me=me)
    if err is not None:
        raise HTTPException(status_code=409, detail=_pm_error_detail(err))


def _checked_create_body(product: "ProductCreate", current_user: dict, *, as_draft: bool) -> dict:
    """The create doors' (POST /products, POST /products/import) checks on a
    body, before anything is read or written: cost is the accounts roles' to
    set, a real category, an HSN, offer <= MRP within the cap, a known
    modality, and the registry gate. Normalises category + HSN on `product`
    and returns the canonical probe the duplicate checks read."""
    # What we pay is the accounts roles' to SET as well as to see (FU-23).
    refuse_cost_write(current_user, product.cost_price)
    # Block save when category is blank/null/missing (server-side guard for the
    # GST-default bug: an uncategorized product would otherwise fall back to a
    # default GST rate). Normalizes the category to the validated value.
    product.category = _validate_category_or_422(product.category)

    # Statutory P3: a product must never persist a blank HSN. Auto-mint it from
    # the category when not supplied, or 400 if the category has no canonical
    # HSN. Stamp the resolved value so the canonical door + GSTR-1/Tally carry it.
    product.hsn_code = _resolve_hsn_or_400(product.category, product.hsn_code)

    # Offer <= MRP and within the item's cap: THE offer-write check.
    _assert_mrp_ge_offer(
        product.mrp, product.offer_price, product.discount_category, product.brand
    )

    if product.modality and product.modality not in CL_MODALITIES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid modality. Allowed: {', '.join(CL_MODALITIES)}",
        )

    # STRICT registry gate (step-9) -- runs at this door regardless of DB state so
    # an incomplete product (e.g. FRAME w/o colour_code) is rejected the same way
    # in stub mode as it is with a live repo. The create path below re-validates
    # via the same core; this is the early loud 422 with the offending field.
    # With as_draft the gate relaxes to the DRAFT floor (brand+model+category).
    try:
        return _pm.build_canonical_product(
            _canonical_door_payload(product, as_draft=as_draft), source="FORM"
        )
    except _pm.ProductMasterError as err:
        raise HTTPException(
            status_code=err.status, detail=_pm_error_detail(err)
        ) from err


@router.post("", status_code=201)
async def create_product(
    product: ProductCreate,
    current_user: dict = Depends(require_roles(*_CATALOG_ROLES)),
    as_draft: bool = False,
):
    """Create a new product.

    Unification step-9: delegates the validate + create CORE to the ONE
    canonical product-create door (product_master.create_via_door, source=FORM)
    so this door enforces the SAME registry rulebook as /products/bulk-create
    and /catalog/products. Category, MRP>=offer, and category->GST/HSN are still
    enforced; STRICT now adds the registry's category-conditional required-field
    gate (e.g. a FRAME without colour_code is rejected at entry). Auth/RBAC are
    unchanged; the response shape is {product_id, sku} PLUS the additive
    `sync_status` (nothing renamed) so a catalog-mirror failure -- notably
    FAILED_SKU_CONFLICT, which leaves the product unpushable online -- is
    visible to the caller instead of only to the Railway log.

    Hub Phase 0: `?as_draft=true` lets an incomplete product persist as
    catalog_status=DRAFT (still above the brand+model+category floor) instead of
    422'ing on a missing required attribute. cost_price is part of the catalog-
    done rule but NOT a create-blocker: a STRICT create without it succeeds and
    lands DRAFT (not purchasable until cost is filled). The persisted row always
    carries catalog_status + done_gaps so the Buy Desk can name what is missing.
    """
    probe = _checked_create_body(product, current_user, as_draft=as_draft)

    repo = get_product_repository()

    if repo is not None:
        distinct = _stamped_distinct_from(product.distinct_from, repo, current_user, me=probe)
        if product.check_near_duplicates:
            # The minted SKU is a guess here (no catalogue read): only a typed
            # one may name an exact twin.
            _refuse_near_duplicate(repo, {**probe, "sku": product.sku, "distinct_from": distinct})
        created = _create_via_canonical_door(
            product, current_user, source="FORM", as_draft=as_draft, distinct_from=distinct
        )
        if created:
            # A new product is shared by every shop.
            from ..services.cache import invalidate_product_lists

            invalidate_product_lists()
            return {
                "product_id": created["product_id"],
                "sku": created["sku"],
                # ADDITIVE (nothing renamed): the per-target mirror status the
                # MASTER door (routers/product_master.py) already returns.
                # WITHOUT IT a FAILED_SKU_CONFLICT -- the catalog_products
                # sku_1 collision that leaves pim_product_id pointing at a doc
                # that was never created, i.e. a product that can NEVER be
                # pushed online -- reached the cataloguer as a clean 201, with
                # one ERROR line in the Railway log as the only evidence.
                # `_catalog_sku_taken` is deliberately fail-soft, so a transient
                # catalog read blip re-opens that path even with the mint fix.
                "sync_status": created.get("sync_status"),
            }

        raise HTTPException(status_code=500, detail="Failed to create product")

    # Stub mode (no repo): mint the canonical SKU when none was supplied so the
    # response still carries a clean SKU (mirrors the canonical door's minting).
    stub_sku = product.sku
    if not stub_sku:
        try:
            stub_sku = _pm.mint_unique_sku(
                product.category, dict(product.attributes or {})
            )
        except Exception:  # noqa: BLE001 - never block the (stub) create
            stub_sku = None
    # sync_status is ALWAYS present in the response shape, even on the stub
    # path -- a consumer that reads it must not see it silently absent in
    # mock/dev mode and conclude the mirror succeeded.
    return {"product_id": str(uuid.uuid4()), "sku": stub_sku, "sync_status": None}


def _import_key(source: ImportSource) -> str:
    """The one key a legacy item is imported under (ImportSource): the same
    system + key never makes a second product."""
    return f"{source.system.upper()}:{source.key.strip()}"


@router.post("/import", status_code=201)
async def import_product(
    body: ProductImport,
    current_user: dict = Depends(require_roles(*_CATALOG_ROLES)),
):
    """The IMPORT door: a migration tool (the TechCherry catalogue import)
    brings one product in for a person to review.

    Every check POST /products runs (_checked_create_body, in draft mode), and
    the same duplicate rule (409 DUPLICATE_PRODUCT naming the product that
    already exists). On top: the legacy item is imported once only (409
    ALREADY_IMPORTED), and the product is born DRAFT, switched off and held
    for approval (product_master.is_import_pending) -- off the till, off the
    website, waiting in Needs review with the tool's notes until someone other
    than the importing login presses Approve (POST /{id}/approve-import).
    The import's source and notes stay on the product row: never on the
    catalogue copy, never sent to Shopify."""
    probe = _checked_create_body(body, current_user, as_draft=True)
    repo = get_product_repository()
    if repo is None:
        raise HTTPException(
            status_code=503, detail="The product store is unavailable; nothing was imported."
        )
    key = _import_key(body.import_source)
    coll = getattr(repo, "collection", None)
    found = coll.find_one({"import_key": key}) if coll is not None else None
    if found is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "This item was imported already.",
                "code": "ALREADY_IMPORTED",
                "existing": _pm.existing_product_summary(found),
            },
        )
    distinct = _stamped_distinct_from(body.distinct_from, repo, current_user, me=probe)
    source = body.import_source.model_dump(exclude_none=True)
    source["system"] = body.import_source.system.upper()
    created = _create_via_canonical_door(
        body,
        current_user,
        source="IMPORT",
        as_draft=True,
        distinct_from=distinct,
        import_fields={
            "import_key": key,
            "import_source": source,
            "review_notes": [n.model_dump(exclude_none=True) for n in body.review_notes],
            "imported_by": current_user.get("user_id"),
            "imported_by_name": current_user.get("username"),
            "imported_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        },
    )
    from ..services.cache import invalidate_product_lists

    invalidate_product_lists()
    return {
        "product_id": created["product_id"],
        "sku": created["sku"],
        "catalog_status": created.get("catalog_status"),
        "done_gaps": created.get("done_gaps") or [],
        "import_pending": True,
        "sync_status": created.get("sync_status"),
    }


@router.post("/{product_id}/approve-import")
async def approve_imported_product(
    product_id: str,
    current_user: dict = Depends(require_roles(*_CATALOG_ROLES)),
):
    """Needs review's Approve on an imported product: it is switched on --
    sellable, and online by the usual rules (product_master.approve_import:
    refused while a field other than the cost is missing, and refused to the
    login that imported it)."""
    from ..dependencies import get_audit_repository as _audit_repo, get_db as _get_db_dep
    from ..services.cache import invalidate_product_lists

    repo = get_product_repository()
    if repo is None:
        raise HTTPException(status_code=503, detail="The product store is unavailable.")
    try:
        updated = _pm.approve_import(
            product_id=product_id,
            actor=current_user.get("user_id"),
            actor_name=current_user.get("username"),
            product_repo=repo,
            audit_repo=_audit_repo(),
            db=_get_db_dep(),
        )
    except _pm.ProductMasterError as err:
        raise HTTPException(status_code=err.status, detail=_pm_error_detail(err)) from err
    invalidate_product_lists()
    return {
        "product_id": product_id,
        "sku": updated.get("sku"),
        "is_active": updated.get("is_active"),
        "catalog_status": updated.get("catalog_status"),
    }


# ============================================================================
# BULK PRICING / OFFERS  (revenue-sensitive; dry-run-first + cap-enforced)
# ============================================================================
# POST /products/bulk-price  -- apply a % or flat delta to a filtered set.
# POST /products/bulk-offer  -- set/clear an offer (offer_price) on a set.
#
# Contract shared by both:
#   - Dry-run by default (apply=False): returns per-row before/after plus a
#     per-row cap classification. Mutates NOTHING.
#   - apply=True: commits ONLY the rows that pass validation (cap-respecting,
#     MRP >= offer_price). Rows that would VIOLATE a cap or the MRP rule are
#     skipped and reported with a machine reason + human message -- never
#     silently clamped (a clamp would hide a mis-scoped bulk op).
#   - Every committed row is written to the immutable `audit_logs` collection
#     via the audit repository (action BULK_PRICE_UPDATE / BULK_OFFER_UPDATE).
#   - Idempotent: re-running the same op when every row already sits at the
#     target value changes nothing (rows are reported "unchanged").
#
# The cap rules live in api/services/pricing_caps.py (single source of truth,
# shared so both endpoints classify identically).


def _round_money(value: float) -> float:
    """Round a rupee amount to 2 dp. Prices are stored as floats elsewhere in
    the catalog, so we keep paise precision rather than integer-rupee."""
    return round(float(value), 2)


def _store_scoped_product_ids(store_id: str) -> Optional[set]:
    """Set of product_ids that have at least one stock unit at `store_id`.
    Returns None if the stock collection is unavailable (so the caller falls
    back to NOT store-filtering rather than returning an empty set)."""
    try:
        from database.connection import get_db

        db = get_db()
        if not (db and db.is_connected):
            return None
        coll = db.get_collection("stock_units")
        if coll is None:
            return None
        return {
            pid for pid in coll.distinct("product_id", {"store_id": store_id}) if pid
        }
    except Exception:  # noqa: BLE001
        return None


def _fetch_scoped_products(flt: BulkScopeFilter) -> List[dict]:
    """Fetch active products matching the bulk scope filter.

    category / brand filter at the DB level; store_id restricts to products
    that have stock at that store. A read that fails RAISES 503: an empty
    list or an unfiltered store scope would be a false preview (and the
    apply step would bind to it)."""
    repo = get_product_repository()
    if repo is None:
        raise HTTPException(status_code=503, detail="Product list unavailable; try again")

    query: dict = {"is_active": True}
    if flt.category:
        query["category"] = flt.category
    if flt.brand:
        query["brand"] = flt.brand

    try:
        cursor = repo.collection.find(query).sort("product_id", 1).limit(flt.limit)
        products = [repo._clean_id(doc) for doc in cursor]  # pylint: disable=protected-access
    except Exception as exc:  # noqa: BLE001
        logger.warning("[BULK-PRICING] product read failed: %s", exc)
        raise HTTPException(status_code=503, detail="Product list unavailable; try again") from exc

    if flt.store_id:
        allowed = _store_scoped_product_ids(flt.store_id)
        if allowed is None:
            raise HTTPException(status_code=503, detail="Shop stock unavailable; try again")
        products = [p for p in products if p.get("product_id") in allowed]
    return products


def _price_version(product: dict) -> str:
    """D94: the version a preview shows for a row. Every product write
    through the repository stamps updated_at, so a row written by anyone
    since the preview -- even back to its old price -- has a new version."""
    at = product.get("updated_at")
    return at.isoformat() if isinstance(at, datetime) else str(at or "")


def _bulk_apply_id(action: str, user: dict, body: BulkScopeFilter) -> str:
    """D94: one id per Apply, the same for its identical retry: the user,
    the operation and the reviewed rows WITH the versions they were
    previewed at. Stamped on every product the Apply writes (bulk_write_id),
    so a retry recognises its own landed rows; a fresh preview after a
    landed Apply sees new versions and so is a new Apply. The free-text
    reason is not part of it."""
    payload = body.model_dump(mode="json", exclude={"apply", "reason", "limit", "expected"})
    rows = sorted((e.product_id, e.mrp, e.offer_price, e.version) for e in body.expected or [])
    raw = json.dumps([action, user.get("user_id"), payload, rows], sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def _reviewed_states(body: BulkScopeFilter, products: List[dict], compute, apply_id: str) -> Dict[str, tuple]:
    """L1-F47 / D94: bind an Apply to the exact rows, prices and versions its
    preview showed.

    The scope is re-read at apply time, so a row added to or gone from the
    scope refuses the whole Apply with 409 and writes nothing (rows it
    already landed are audited first, D84). Each row is
    then "done" (this Apply -- or its identical retry -- already wrote it:
    bulk_write_id is this Apply's id and the price is the result), "pending"
    (still exactly the previewed price AND version: write it, compare-and-set
    on that version) or "changed" (written by anyone since the preview,
    including back to its old price: reported 'changed since preview' and
    left alone; never a second +10). A row this Apply wrote that was edited
    again since is "changed" too; its audit entry comes from the record its
    write left (_audit_bulk_writes), whatever its price is now.

    `compute(mrp, offer) -> (new_mrp, new_offer)` is the operation itself.
    Returns {product_id: (state, stored fence)}; sets each product's mrp /
    offer_price to the reviewed values so the rows report what was reviewed.
    """
    if body.expected is None:
        raise HTTPException(
            status_code=422, detail="Preview first: an Apply must list the rows you reviewed."
        )
    reviewed = {e.product_id: e for e in body.expected}
    if len(reviewed) != len(body.expected):
        raise HTTPException(status_code=422, detail="A reviewed row is listed twice.")
    now_ids = {p.get("product_id") for p in products}
    added, gone = now_ids - set(reviewed), set(reviewed) - now_ids
    if added or gone:
        # D84: a reviewed row that left the scope may carry this Apply's
        # landed write; it keeps its audit entry (rows still in scope were
        # audited by the endpoint's read repair).
        if gone:
            _audit_bulk_writes_where({"product_id": {"$in": sorted(gone)}})
        raise HTTPException(
            status_code=409,
            detail=(
                f"The products in this scope changed since your preview ({len(added)} added, "
                f"{len(gone)} gone). Nothing was changed: preview again."
            ),
        )
    states: Dict[str, tuple] = {}
    for p in products:
        e = reviewed[p["product_id"]]
        was = (_round_money(e.mrp), _round_money(e.offer_price))
        new = tuple(_round_money(v) for v in compute(e.mrp, e.offer_price))
        cur = (_round_money(float(p.get("mrp") or 0)), _round_money(float(p.get("offer_price") or 0)))
        # The fence for the write: the stored values just read, version included.
        stored = {"mrp": p.get("mrp"), "offer_price": p.get("offer_price"), "updated_at": p.get("updated_at")}
        if p.get("bulk_write_id") == apply_id and cur == new:
            states[p["product_id"]] = ("done", stored)
        elif cur == was and _price_version(p) == e.version:
            states[p["product_id"]] = ("pending", stored)
        else:
            states[p["product_id"]] = ("changed", stored)
        p["mrp"], p["offer_price"] = e.mrp, e.offer_price
    return states


def _stored_doc(repo, pid: str) -> dict:
    """Read one product back (raises on a database error)."""
    return repo.collection.find_one({"product_id": pid}) or {}


def _mark_changed_since_preview(row: dict) -> None:
    row["applied"] = False
    row["reason"] = "CHANGED_SINCE_PREVIEW"
    row["message"] = "Changed since preview: left alone. Preview again to change it."


def _write_reviewed_price(repo, pid: str, stored: dict, data: dict, target: dict, row: dict) -> str:
    """Compare-and-set one reviewed row on the version (and prices) its
    preview showed. `data` carries this Apply's `bulk_write_id`.

    Returns "applied" (this Apply's write is on the row -- also when the
    database raised after landing it, or the identical retry racing it
    landed the same write: the re-read finds this Apply's id at the result),
    "refused" (someone else wrote the row: changed since preview, left
    alone) or "uncertain" (a database error, and the row could not be read
    back or still shows the old price and version: the caller answers 503
    so the page holds the preview and the identical retry finishes it)."""
    raised = False
    try:
        if repo.update(pid, data, expected=stored):
            row["applied"] = True
            return "applied"
    except Exception as exc:  # noqa: BLE001 -- it may have landed (lost acknowledgement)
        logger.warning("[BULK-PRICING] write for %s raised: %s", pid, exc)
        raised = True
    row["applied"] = False
    try:
        doc = _stored_doc(repo, pid)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[BULK-PRICING] read-back for %s failed: %s", pid, exc)
        doc = None
    if (
        doc is not None
        and doc.get("bulk_write_id") == data["bulk_write_id"]
        and all(_round_money(float(doc.get(k) or 0)) == v for k, v in target.items())
    ):
        row["applied"] = True
        return "applied"
    if doc is None or raised:
        row["reason"] = "NOT_CONFIRMED"
        row["message"] = "Not confirmed saved; retry the same Apply."
        return "uncertain"
    _mark_changed_since_preview(row)
    return "refused"


def _bulk_write_record(action: str, user: dict, scope: dict, change: dict) -> dict:
    """D84 / D94: what a bulk Apply's write leaves on the product, in the SAME
    write as the price (so a landed price always carries it): the Apply's
    own record of the change. Whoever finds it unaudited -- this Apply, its
    identical retry (even one refused 409 for a changed scope, or after
    the row was edited again), or any later Preview of that row -- writes
    the Apply's audit entry from it."""
    return {"action": action, "by": user.get("user_id"), "summary": scope, "change": change}


def _audit_bulk_writes(docs, summaries: Optional[Dict[str, dict]] = None) -> None:
    """D84 / D94: one immutable audit entry per Apply PER PRODUCT, under a
    fixed id (action : Apply id : product id), written from the record the
    Apply left on each product it wrote (_bulk_write_record). Entries that
    already exist are skipped, so a retry, a racing retry or a later read
    never doubles one and never hides another. Runs at every bulk Preview
    and Apply (read repair of any landed row still unaudited) and at the end
    of an Apply before it answers (D94(2): before any 503). `summaries`
    gives the live summary for this request's own Apply. An entry that
    cannot be written RAISES 503 (press the same button again)."""
    entries = {}
    for d in docs:
        rec, wid, pid = d.get("bulk_write"), d.get("bulk_write_id"), d.get("product_id")
        # A copied product carries another product's record: never audited as its own.
        if isinstance(rec, dict) and wid and pid and (rec.get("change") or {}).get("product_id") == pid:
            entries[f"{rec.get('action')}:{wid}:{pid}"] = (wid, rec)
    if not entries:
        return
    from ..dependencies import get_audit_repository

    audit = get_audit_repository()
    try:
        if audit is None:
            raise RuntimeError("audit repository unavailable")
        have = {a.get("log_id") for a in audit.collection.find({"log_id": {"$in": list(entries)}}, {"log_id": 1})}
        for log_id, (wid, rec) in entries.items():
            if log_id in have:
                continue
            summary = (summaries or {}).get(wid) or rec.get("summary") or {}
            audit.create(
                {
                    "log_id": log_id,
                    "action": rec.get("action"),
                    "entity_type": "product_price",
                    "entity_id": rec["change"]["product_id"],
                    "store_id": summary.get("store_id"),
                    "user_id": rec.get("by"),
                    "severity": "WARNING",  # bulk price moves are notable events
                    "timestamp": datetime.utcnow(),
                    "created_at": datetime.utcnow(),
                    "details": {"apply_id": wid, "summary": summary, "changes": [rec["change"]]},
                }
            )
            # create() is fail-soft (None) and the id is the _id: a racing
            # writer may have written it -- either way it must exist.
            if not audit.collection.find_one({"log_id": log_id}, {"_id": 1}):
                raise RuntimeError(f"audit entry {log_id} not written")
    except Exception as exc:  # noqa: BLE001
        logger.warning("[BULK-PRICING] audit not written: %s", exc)
        raise HTTPException(
            status_code=503,
            detail=(
                "The prices were saved but the record of this change was not. "
                "Press the same button again: nothing is changed twice."
            ),
        ) from exc


def _audit_bulk_writes_where(query: dict, summaries: Optional[Dict[str, dict]] = None) -> None:
    """_audit_bulk_writes over the products matching `query` (read now). A
    read that fails answers 503: the rows may carry a landed write."""
    repo = get_product_repository()
    try:
        docs = list(repo.collection.find(query)) if repo is not None else []
    except Exception as exc:  # noqa: BLE001
        logger.warning("[BULK-PRICING] landed rows unreadable: %s", exc)
        raise HTTPException(
            status_code=503,
            detail="The prices may be saved but could not be checked. Press Retry the same Apply: nothing is changed twice.",
        ) from exc
    _audit_bulk_writes(docs, summaries)


def _finish_bulk_apply(body: BulkScopeFilter, summary: dict, apply_id: str, uncertain: int) -> None:
    """The end of every bulk Apply (price and offer). Every reviewed row
    that carries this Apply's write -- written now, by its earlier attempt
    or by a racing identical retry, whatever its price is now -- is audited
    FIRST (D94(2)); then a row whose write raised and could not be confirmed
    answers 503 (the identical retry finishes it and audits it)."""
    try:
        # A write that landed and then raised skipped the repository's own invalidation.
        from ..services.cache import invalidate_product_lists

        invalidate_product_lists()
    except Exception:  # noqa: BLE001
        pass
    ids = [e.product_id for e in body.expected or []]
    _audit_bulk_writes_where({"product_id": {"$in": ids}, "bulk_write_id": apply_id}, {apply_id: summary})
    if uncertain:
        raise HTTPException(
            status_code=503,
            detail=(
                f"{uncertain} price change(s) could not be confirmed as saved. "
                "Press Retry the same Apply: rows already saved are not changed again."
            ),
        )


def _recent_bulk_change_at(product: dict) -> Optional[str]:
    """When a bulk Apply last moved this product's price, if within the
    last hour (only bulk Applies stamp price_updated_at). The preview shows
    it, so an Apply whose reply was lost is visible after a reload or a
    fresh preview -- the server-side record the page's hold cannot keep."""
    at = product.get("price_updated_at")
    if isinstance(at, datetime):
        at = at.replace(tzinfo=None)
        if datetime.utcnow() - at <= timedelta(hours=1):
            return at.isoformat() + "Z"
    return None


def _price_reaches_website(row: dict, pid: str, product: dict, price_patch: dict) -> bool:
    """A committed bulk price takes THE spine -> website-twin rule a single
    product edit takes (product_master.mirror_update_to_catalog_twin): the
    twin's price moves, the twin is queued with a fresh edit revision, a size's
    row and its model's listing follow, and a moved MRP re-derives the
    discount rule's online price. Stamps row['website_synced']: False tells
    the operator the billing price saved but the website copy did not (save
    that product again). Never raises.

    ponytail: the discount engine loads the rules once PER ROW; load them once
    per bulk call if the catalogue grows past a few thousand rows."""
    try:
        from ..dependencies import get_db as _bulk_db

        ok = _pm.mirror_update_to_catalog_twin(
            product_id=pid, current=product, patch=price_patch, db=_bulk_db()
        ) is True
    except Exception as exc:  # noqa: BLE001 -- the billing price stands
        logger.warning("[BULK-PRICING] website copy failed for %s: %s", pid, exc)
        ok = False
    row["website_synced"] = ok
    return ok


class CloneVaryRequest(BaseModel):
    """Hub Phase 4 clone-and-vary: clone `source_id` across N attribute
    variations into N DRAFT variants. Each variation is a dict of attribute
    overrides, e.g. {"colour_code": "BLK", "size": "52"}."""

    source_id: str
    variations: List[dict] = Field(..., min_length=1, max_length=100)


@router.post("/clone-vary", status_code=201)
async def clone_vary_products(
    body: CloneVaryRequest,
    current_user: dict = Depends(require_roles(*_CATALOG_ROLES)),
):
    """Clone a product across colour/size/... variations into catalog_status=
    DRAFT variants (Hub Phase 4). Each variant inherits the source's catalog
    fields + attributes, applies the per-variation overrides, mints a unique SKU,
    and lands DRAFT for review -- never auto-published. The Phase-1 duplicate
    guard applies, so a variation matching an existing product is returned in
    `errors`, not created. Returns {source_id, created:[...], errors:[...]}.
    """
    repo = get_product_repository()
    if repo is None:
        raise HTTPException(status_code=503, detail="Product repository unavailable")
    from ..dependencies import get_db as _get_db_dep, get_audit_repository

    try:
        return _pm.clone_and_vary(
            source_id=body.source_id,
            variations=body.variations,
            actor=current_user.get("user_id"),
            product_repo=repo,
            audit_repo=get_audit_repository(),
            db=_get_db_dep(),
        )
    except _pm.ProductMasterError as err:
        raise HTTPException(status_code=err.status, detail=err.message) from err


def _apply_delta(original: float, mode: str, amount: float) -> float:
    """Compute a new price from an original given a PERCENT or FLAT delta."""
    if mode == "PERCENT":
        return _round_money(original * (1.0 + amount / 100.0))
    return _round_money(original + amount)


@router.post("/bulk-price")
async def bulk_price_update(
    body: BulkPriceRequest,
    current_user: dict = Depends(require_roles(*_BULK_PRICING_ROLES)),
):
    """Apply a percentage or flat delta to MRP / offer / both across a filtered
    set of products. DRY-RUN by default (apply=False) -- returns per-row
    before/after and which rows would VIOLATE a discount cap or the MRP-rule.
    Pass apply=True to commit only the valid rows (violations are skipped with
    a reason, never clamped). Every committed change is audit-logged."""
    from ..services.pricing_caps import evaluate_offer_price, effective_discount_cap

    mode = (body.mode or "PERCENT").strip().upper()
    target = (body.target or "OFFER").strip().upper()
    if mode not in ("PERCENT", "FLAT"):
        raise HTTPException(status_code=400, detail="mode must be PERCENT or FLAT")
    if target not in ("OFFER", "MRP", "BOTH"):
        raise HTTPException(
            status_code=400, detail="target must be OFFER, MRP, or BOTH"
        )

    products = _fetch_scoped_products(body)
    # D84 read repair: a landed bulk write whose audit entry is missing (its
    # Apply's reply was lost and staff pressed Preview, or its audit failed)
    # is audited now, before anything is shown or written.
    _audit_bulk_writes(products)

    def _operation(mrp: float, offer: float) -> Tuple[float, float]:
        return (
            _apply_delta(mrp, mode, body.amount) if target in ("MRP", "BOTH") else mrp,
            _apply_delta(offer, mode, body.amount) if target in ("OFFER", "BOTH") else offer,
        )

    # D94: this Apply's id (the same for its identical retry), stamped on
    # every product it writes and on its per-product audit entries.
    write_id = _bulk_apply_id("BULK_PRICE_UPDATE", current_user, body) if body.apply else ""
    states = _reviewed_states(body, products, _operation, write_id) if body.apply else {}

    rows: List[dict] = []
    committed: List[dict] = []
    uncertain = 0
    website_failed = 0
    counts = {
        "total": len(products), "valid": 0, "violations": 0, "unchanged": 0, "already_applied": 0,
        "changed_since_preview": 0,
    }

    repo = get_product_repository()
    # What this request does; each write carries it in its record (D84).
    scope = {
        "operation": "bulk_price", "mode": mode, "target": target, "amount": body.amount,
        "store_id": body.store_id, "category": body.category, "brand": body.brand,
        "reason": body.reason, "applied": body.apply,
    }

    for p in products:
        pid = p.get("product_id")
        state, stored = states.get(pid, ("pending", None))
        old_mrp = float(p.get("mrp") or 0)
        old_offer = float(p.get("offer_price") or 0)
        disc_cat = p.get("discount_category") or p.get("category")
        brand = p.get("brand")

        new_mrp = old_mrp
        new_offer = old_offer
        if target in ("MRP", "BOTH"):
            new_mrp = _apply_delta(old_mrp, mode, body.amount)
        if target in ("OFFER", "BOTH"):
            new_offer = _apply_delta(old_offer, mode, body.amount)

        # Clamp obviously-broken negatives to a sentinel so the validator can
        # reject them with a clear reason rather than producing NaNs downstream.
        if new_mrp <= 0 or new_offer <= 0:
            verdict = {
                "ok": False,
                "reason": "INVALID_MRP",
                "message": "Resulting MRP / offer price must be greater than zero.",
                "effective_cap_pct": effective_discount_cap(disc_cat, brand),
                "implied_discount_pct": 0.0,
            }
        else:
            verdict = evaluate_offer_price(new_mrp, new_offer, disc_cat, brand)

        changed = _round_money(new_mrp) != _round_money(old_mrp) or _round_money(
            new_offer
        ) != _round_money(old_offer)

        row = {
            "product_id": pid,
            "sku": p.get("sku"),
            "brand": brand,
            "model": p.get("model"),
            "category": p.get("category"),
            "discount_category": p.get("discount_category"),
            "old_mrp": _round_money(old_mrp),
            "old_offer_price": _round_money(old_offer),
            "new_mrp": _round_money(new_mrp),
            "new_offer_price": _round_money(new_offer),
            "effective_cap_pct": verdict["effective_cap_pct"],
            "implied_discount_pct": verdict["implied_discount_pct"],
            "ok": verdict["ok"],
            "reason": verdict["reason"],
            "message": verdict["message"],
            "changed": changed,
            "recent_bulk_change_at": _recent_bulk_change_at(p),
            # D94: an Apply sends this back; a row written since is left alone.
            "version": _price_version(p),
        }

        if not verdict["ok"]:
            counts["violations"] += 1
        elif not changed:
            counts["unchanged"] += 1
        else:
            counts["valid"] += 1

        # Commit path: only valid + actually-changed rows are written, and a
        # row an earlier Apply of this same preview already moved never is.
        if body.apply and state == "changed" and changed:
            _mark_changed_since_preview(row)
            counts["changed_since_preview"] += 1
        elif body.apply and state == "done" and changed:
            row["applied"] = False
            row["already_applied"] = True
            counts["already_applied"] += 1
            # Audited from the record its write left (read repair above).
            # The earlier Apply may have stopped between the billing write and
            # the website copy: carry the copy again (the same price, so it
            # is idempotent); the billing price is never written twice.
            if not _price_reaches_website(
                row, pid, p, {"mrp": _round_money(new_mrp), "offer_price": _round_money(new_offer)}
            ):
                website_failed += 1
        elif body.apply and verdict["ok"] and changed and repo is not None and pid:
            price_patch = {
                "mrp": _round_money(new_mrp),
                "offer_price": _round_money(new_offer),
            }
            change = {
                "product_id": pid,
                "sku": p.get("sku"),
                "mrp": [row["old_mrp"], row["new_mrp"]],
                "offer_price": [row["old_offer_price"], row["new_offer_price"]],
            }
            outcome = _write_reviewed_price(
                repo,
                pid,
                stored,
                {
                    **price_patch,
                    "bulk_write_id": write_id,
                    "bulk_write": _bulk_write_record("BULK_PRICE_UPDATE", current_user, scope, change),
                    "price_updated_at": datetime.utcnow(),
                    "price_updated_by": current_user.get("user_id"),
                    # A price change by a person IS a catalogue edit.
                    **_catalog_list.edit_stamp(
                        current_user.get("user_id"), current_user.get("username")
                    ),
                },
                price_patch,
                row,
            )
            if outcome == "refused":
                counts["changed_since_preview"] += 1
            elif outcome == "uncertain":
                uncertain += 1
            elif outcome == "applied":
                committed.append(change)
                if not _price_reaches_website(row, pid, p, price_patch):
                    website_failed += 1
        rows.append(row)

    summary = {
        **scope,
        "counts": counts,
        "committed": len(committed),
        # Saved for billing, but the website copy was not updated: those
        # rows carry website_synced False -- save them again one by one.
        "website_failed": website_failed,
    }

    if body.apply:
        _finish_bulk_apply(body, summary, write_id, uncertain)

    return {"dry_run": not body.apply, "summary": summary, "rows": rows}


@router.post("/bulk-offer")
async def bulk_offer_update(
    body: BulkOfferRequest,
    current_user: dict = Depends(require_roles(*_BULK_PRICING_ROLES)),
):
    """Create or clear an offer (offer_price) across a filtered set. SET takes
    either discount_percent (offer = MRP * (1 - pct/100)) or an explicit flat
    offer_price; CLEAR resets offer_price up to MRP. DRY-RUN by default; pass
    apply=True to commit only the cap-respecting rows (violations skipped with
    a reason). Every committed change is audit-logged."""
    from ..services.pricing_caps import evaluate_offer_price, effective_discount_cap

    action = (body.action or "SET").strip().upper()
    if action not in ("SET", "CLEAR"):
        raise HTTPException(status_code=400, detail="action must be SET or CLEAR")
    if action == "SET" and body.discount_percent is None and body.offer_price is None:
        raise HTTPException(
            status_code=400,
            detail="SET requires either discount_percent or offer_price",
        )

    products = _fetch_scoped_products(body)
    # D84 read repair: a landed bulk write whose audit entry is missing (its
    # Apply's reply was lost and staff pressed Preview, or its audit failed)
    # is audited now, before anything is shown or written.
    _audit_bulk_writes(products)

    def _operation(mrp: float, offer: float) -> Tuple[float, float]:
        if action == "CLEAR":
            return mrp, mrp
        if body.discount_percent is not None:
            return mrp, mrp * (1.0 - body.discount_percent / 100.0)
        return mrp, body.offer_price

    # D94: this Apply's id (the same for its identical retry), stamped on
    # every product it writes and on its per-product audit entries.
    write_id = _bulk_apply_id("BULK_OFFER_UPDATE", current_user, body) if body.apply else ""
    states = _reviewed_states(body, products, _operation, write_id) if body.apply else {}

    rows: List[dict] = []
    committed: List[dict] = []
    uncertain = 0
    website_failed = 0
    counts = {
        "total": len(products), "valid": 0, "violations": 0, "unchanged": 0, "already_applied": 0,
        "changed_since_preview": 0,
    }

    repo = get_product_repository()
    # What this request does; each write carries it in its record (D84).
    scope = {
        "operation": "bulk_offer", "action": action, "discount_percent": body.discount_percent,
        "offer_price": body.offer_price, "store_id": body.store_id, "category": body.category,
        "brand": body.brand, "reason": body.reason, "applied": body.apply,
    }

    for p in products:
        pid = p.get("product_id")
        state, stored = states.get(pid, ("pending", None))
        mrp = float(p.get("mrp") or 0)
        old_offer = float(p.get("offer_price") or 0)
        disc_cat = p.get("discount_category") or p.get("category")
        brand = p.get("brand")

        if action == "CLEAR":
            # Clearing an offer means selling at MRP -> no discount, always valid.
            new_offer = _round_money(mrp)
        elif body.discount_percent is not None:
            new_offer = _round_money(mrp * (1.0 - body.discount_percent / 100.0))
        else:
            new_offer = _round_money(body.offer_price)

        if mrp <= 0 or new_offer <= 0:
            verdict = {
                "ok": False,
                "reason": "INVALID_MRP",
                "message": "MRP and resulting offer price must be greater than zero.",
                "effective_cap_pct": effective_discount_cap(disc_cat, brand),
                "implied_discount_pct": 0.0,
            }
        else:
            verdict = evaluate_offer_price(mrp, new_offer, disc_cat, brand)

        changed = _round_money(new_offer) != _round_money(old_offer)

        row = {
            "product_id": pid,
            "sku": p.get("sku"),
            "brand": brand,
            "model": p.get("model"),
            "category": p.get("category"),
            "discount_category": p.get("discount_category"),
            "mrp": _round_money(mrp),
            "old_offer_price": _round_money(old_offer),
            "new_offer_price": _round_money(new_offer),
            "effective_cap_pct": verdict["effective_cap_pct"],
            "implied_discount_pct": verdict["implied_discount_pct"],
            "ok": verdict["ok"],
            "reason": verdict["reason"],
            "message": verdict["message"],
            "changed": changed,
            "recent_bulk_change_at": _recent_bulk_change_at(p),
            # D94: an Apply sends this back; a row written since is left alone.
            "version": _price_version(p),
        }

        if not verdict["ok"]:
            counts["violations"] += 1
        elif not changed:
            counts["unchanged"] += 1
        else:
            counts["valid"] += 1

        if body.apply and state == "changed" and changed:
            _mark_changed_since_preview(row)
            counts["changed_since_preview"] += 1
        elif body.apply and state == "done" and changed:
            row["applied"] = False
            row["already_applied"] = True
            counts["already_applied"] += 1
            # Audited from the record its write left (read repair above).
            # See bulk_price_update: re-carry the website copy only.
            if not _price_reaches_website(row, pid, p, {"offer_price": _round_money(new_offer)}):
                website_failed += 1
        elif body.apply and verdict["ok"] and changed and repo is not None and pid:
            price_patch = {"offer_price": _round_money(new_offer)}
            change = {
                "product_id": pid,
                "sku": p.get("sku"),
                "offer_price": [row["old_offer_price"], row["new_offer_price"]],
            }
            outcome = _write_reviewed_price(
                repo,
                pid,
                stored,
                {
                    **price_patch,
                    "bulk_write_id": write_id,
                    "bulk_write": _bulk_write_record("BULK_OFFER_UPDATE", current_user, scope, change),
                    "price_updated_at": datetime.utcnow(),
                    "price_updated_by": current_user.get("user_id"),
                    # A price change by a person IS a catalogue edit.
                    **_catalog_list.edit_stamp(
                        current_user.get("user_id"), current_user.get("username")
                    ),
                },
                price_patch,
                row,
            )
            if outcome == "refused":
                counts["changed_since_preview"] += 1
            elif outcome == "uncertain":
                uncertain += 1
            elif outcome == "applied":
                committed.append(change)
                if not _price_reaches_website(row, pid, p, price_patch):
                    website_failed += 1
        rows.append(row)

    summary = {
        **scope,
        "counts": counts,
        "committed": len(committed),
        # Saved for billing, but the website copy was not updated: those
        # rows carry website_synced False -- save them again one by one.
        "website_failed": website_failed,
    }

    if body.apply:
        _finish_bulk_apply(body, summary, write_id, uncertain)

    return {"dry_run": not body.apply, "summary": summary, "rows": rows}


@router.get("/gst-rates")
async def get_gst_rates(current_user: dict = Depends(get_current_user)):
    """THE canonical GST lookup -- both layers the backend itself bills from.

    Returns:
      * ``by_hsn`` / ``by_cat`` -- the SUPERADMIN-editable ``hsn_gst_master``
        (Settings -> HSN & GST Rates), which OVERRIDES the static table.
      * ``category_hint`` -- ``gst_rates._CATEGORY_HINT``: how a category
        spelling (FRAME / FRAMES / FR / ...) maps onto the ``category_hint``
        stored on a master row, so a category resolves to the SAME master row
        here and on the frontend.
      * ``hsn_by_category`` / ``rate_by_category`` -- the canonical category ->
        (HSN code, GST rate) out of ``gst_rates.GST_CATEGORY_TABLE``, served as
        two maps. ``rate_by_category`` is the SAME last step the backend itself
        takes (``gst_rate_for_category``), so the frontend can read the server's
        answer for a category instead of asserting its own. That is how an eye
        test reaches the screen at the 0% it is billed at (SAC 9993, an exempt
        health service): the frontend has no row for one at all.

    There is NO second copy of the category -> HSN rule, of the category ->
    master-row rule, or of the canonical category -> rate table on the frontend:
    all three derive from this endpoint (the same principle GET
    /products/categories states for the required-ness rule). What survives over
    there is ONE hand-written table -- an OFFLINE rate fallback in
    ``constants/gst.ts``, reached only for a category this endpoint does not
    name, or before it has answered at all.

    Read-only, available to any authenticated user (POS cashiers included) so
    the cart preview + the printed tax invoice show the same rates AND the same
    HSN codes the backend bills from. Edits live at /api/v1/admin/hsn.

    Fail-soft in two independent steps: the STATIC half is built from module
    constants and is served even when Mongo is down; only the editable-master
    half degrades to empty maps.
    """
    from ..services.gst_rates import GST_CATEGORY_TABLE, _CATEGORY_HINT

    static = {
        "category_hint": dict(_CATEGORY_HINT),
        "hsn_by_category": {
            cat: hsn for cat, (hsn, _rate) in GST_CATEGORY_TABLE.items() if hsn
        },
        "rate_by_category": {
            cat: rate for cat, (_hsn, rate) in GST_CATEGORY_TABLE.items()
        },
    }
    try:
        from ..services.gst_rates import _load_lookup, seed_hsn_gst_master

        seed_hsn_gst_master()
        lk = _load_lookup()
        return {
            "by_hsn": lk.get("by_hsn", {}),
            "by_cat": lk.get("by_cat", {}),
            **static,
        }
    except Exception:
        return {"by_hsn": {}, "by_cat": {}, **static}


# NOTE: Specific routes MUST come before /{product_id}
@router.get("/brands/list")
async def list_brands(
    category: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
):
    """List all brands, optionally filtered by category"""
    from ..services.product_master import resolve_category

    # Normalise short codes / plurals to the canonical category the docs store.
    if category:
        category = resolve_category(category) or category
    repo = get_product_repository()

    if repo is not None:
        brands = repo.get_brands(category)
        return {"brands": brands}

    return {"brands": []}


@router.get("/categories")
async def get_category_registry(current_user: dict = Depends(get_current_user)):
    """THE canonical per-category field registry -- the single source of truth.

    Returns, for every canonical product category, the field list with
    required/optional flags sourced from the backend product_master CATEGORY_SPECS
    registry (the SAME registry the create/update enforcement uses). The three
    product-entry doors (Quick Add / Guided / Rapid Grid) read this so they all
    render -- and client-side validate -- the IDENTICAL required-field set the
    server enforces at create. There is NO second copy of the required-ness rule
    on the frontend: it derives from this endpoint.

    Shape: {"categories": [{code, sku_prefix, name, required_fields,
    optional_fields, fields:[{name,label,required,options?}], forced_discount_category}]}.

    Per-field `options` (Catalog Dictionary): when the owner configured an
    allowed-value list for a field (Settings -> Catalog Dictionary) it is
    attached to that field entry, and `brand_name` ALWAYS carries the ACTIVE
    Brand Master brands applicable to the category (possibly []) -- the
    Add-Product form renders these as restricted selects, and the create/update
    doors enforce the same lists server-side. Fail-soft: db trouble -> the raw
    registry without options.

    cost_price is intentionally NOT a required field here: it is GRN-deferred
    (required to make a product ACTIVE/sellable, not to save it).

    Available to any authenticated user (read-only metadata; the create gate is
    role-protected separately).
    """
    categories = _pm.all_category_specs()
    try:
        from ..dependencies import get_db as _get_db_dep
        from ..services import catalog_dictionary as _cd

        db = _get_db_dep()
        if db is not None and getattr(db, "is_connected", False):
            # ONE raw read; per-category effective lists are merged in memory
            # (category-scoped lists override the All-categories ones).
            raw_options = _cd.load_field_options_raw(db)
            brand_cache: dict = {}
            for cat in categories:
                prefix = cat.get("sku_prefix")
                if prefix not in brand_cache:
                    brand_cache[prefix] = _cd.load_brand_options(db, prefix)
                brands = brand_cache[prefix]
                field_options = _cd.merged_field_options(raw_options, cat.get("code"))
                for fld in cat.get("fields", []):
                    name = fld.get("name")
                    if name == "brand_name":
                        # Always attach (even []) -- the Brand Master is the
                        # single source of truth for brands; None = read failed.
                        if brands is not None:
                            fld["options"] = brands
                    elif name in field_options:
                        fld["options"] = field_options[name]
    except Exception as e:  # noqa: BLE001 - options are an enrichment, never a blocker
        logger.warning("[CATALOG-DICT] registry options merge skipped: %s", e)
    return {"categories": categories}


@router.get("/brand-options")
async def get_brand_options(
    category: Optional[str] = None,
    current_user: dict = Depends(get_current_user),
):
    """Brand Master brands (+ their sub-brands) for the Add-Product form.

    The admin Brand Master CRUD lives behind SUPERADMIN/ADMIN gates; this is
    the READ-ONLY projection any authenticated catalog operator can use:
    active brands applicable to `category` (short prefix like 'FR' or a
    canonical name like 'FRAME'; omit for all), each with its sub-brand names
    so the form can restrict the Sub Brand select per selected brand.

    Shape: {"brands": [{"name": str, "subbrands": [str, ...], "tier": str|None}, ...]}.
    Whether a brand goes to the website is NOT here: that is the push gate's
    answer alone (GET /products/website-verdict, owner D6).
    Fail-soft: db trouble -> {"brands": []}.
    """
    try:
        from ..dependencies import get_db as _get_db_dep
        from ..services import catalog_dictionary as _cd

        db = _get_db_dep()
        if db is None or not getattr(db, "is_connected", False):
            return {"brands": []}
        prefix = None
        if category:
            spec = _pm.category_spec(category)
            prefix = spec.prefix if spec is not None else str(category).strip()
        names = _cd.load_brand_options(db, prefix) or []
        brands = []
        for name in names:
            subs = _cd.load_subbrand_options(db, name) or []
            # tier: shown read-only in the form's Review (the product's
            # discount band derives from it at create time).
            tier = _cd.load_brand_tier(db, name)
            brands.append({"name": name, "subbrands": subs, "tier": tier})
        return {"brands": brands}
    except Exception as e:  # noqa: BLE001 - read-only projection, never a blocker
        logger.warning("[CATALOG-DICT] brand-options read failed: %s", e)
        return {"brands": []}


@router.get("/website-verdict")
async def get_website_verdict(
    brand: str = "",
    product_id: str = "",
    current_user: dict = Depends(get_current_user),
):
    """Whether a product of this brand goes to the website, and why not: THE
    push gate's own answer (shopify_push.product_push_refusal: a push-locked
    brand, or the brand's Settings > Brand Master default, owner D6), so the
    Add/Edit form's read-only line can never disagree with the push. The form
    works nothing out itself.

    Shape: {"brand": str, "online": bool, "reason": str|None,
    "web_page_types_enabled": bool} -- the last is the SUPERADMIN switch the
    form's Website page select follows (web_page_type.pages_enabled). Fail-closed
    like the gate: no db -> online false, reason says Brand Master could not
    be read, page types off.

    With `product_id` (a SAVED product) it also says what keeps THAT product
    off the website: "needs" (the gate's reasons, a photo, a selling price)
    and "gaps" (catalogue field keys, never cost) -- _website_needs."""
    from ..dependencies import get_db as _get_db_dep
    from ..services.shopify_push import product_push_refusal
    from ..services.web_page_type import pages_enabled

    conn = _get_db_dep()
    # The gate reads collections as db[name] (listing.lead_spine), so it takes
    # the raw database, like every other caller -- never the connection
    # wrapper, which is not subscriptable.
    db = conn.db if conn is not None and getattr(conn, "is_connected", False) else None
    reason = product_push_refusal(db, {"brand": brand})
    out = {"brand": brand, "online": reason is None, "reason": reason,
           "web_page_types_enabled": db is not None and pages_enabled(db)}
    if product_id:
        out.update(_website_needs(db, product_id))
    return out


def _website_needs(db, product_id: str) -> Dict[str, Any]:
    """What keeps a SAVED product off the website, asked of the push's own
    rules (never worked out again here): product_push_refusal (lock, first-
    publish readiness, brand), then the press's own gates (press_gates: block
    status, the family plan's refusals, the photo rule and the price rule on
    the LISTING VIEW) -- the very function the sync screen's _press_verdict
    asks, one rule, never two (reviews of #1295 / #1305). A colour/size of another model
    owns no page (push_product refuses its press): it gets the sync screen's
    own sentence, plus what its model's press holds it back on
    (model_hold -- the sync screen's per-SKU reason). `gaps`
    are the catalogue fields the first-publish rule waits on
    (gaps_before_cost -- NEVER the cost price: the purchase brings it and a
    catalogue manager cannot fill it). {"needs": None} when it could not be
    read; [] / [] = nothing missing."""
    from ..services.online_content_diagnostics import PUSH_THE_MODEL, model_hold, press_gates
    from ..services.shopify_push import product_push_refusal
    from ..services.shopify_push._shared import is_variant_of

    if db is None:
        return {"needs": None, "gaps": []}
    try:
        spine = db["products"].find_one({"product_id": product_id})
        if spine is None:
            return {"needs": None, "gaps": []}
        twins = db["catalog_products"]
        twin = (twins.find_one({"id": spine["pim_product_id"]}) if spine.get("pim_product_id") else None) or (
            twins.find_one({"sku": spine.get("sku")}) if spine.get("sku") else None)
        doc = twin or spine
        needs: List[str] = []
        why = product_push_refusal(db, doc)
        if why:
            needs.append(why)
        # The press's own gates past its refusal (press_gates -- the sync
        # screen's _press_verdict asks the same function): block status, the
        # family plan's refusals, photo, price. A colour/size of another
        # model fails them as "variant_of".
        gates = [] if is_variant_of(doc) else press_gates(db, doc)[0]
        if is_variant_of(doc) or any(code == "variant_of" for code, _r, _n in gates):
            needs.append(PUSH_THE_MODEL)  # its photo and price ride its model's page
            # What its model's press holds it back on -- the sync screen's own
            # per-SKU reason. Dropped only when it repeats the colour's OWN
            # refusal (its own waiting row, its own archived row, or the same
            # words for a fact the two truly share -- the brand refusal or a
            # push-lock): the model's photo, price, clash or block is a
            # different fact and is listed now, not after the colour is
            # finished (review of #1305). A readiness refusal ("not put on the
            # website: ...", product_push_refusal's one wrap) never names its
            # product, so the same words from the model are the MODEL's own
            # draft/review/archive and stay listed.
            hold = model_hold(db, doc, spine)
            shared = why and why in (hold or "") and not why.startswith("not put on the website: ")
            if hold and why and (hold.startswith("not ready - ") or hold == "archived" or shared):
                hold = None
            if hold:
                needs.append("its model's page: " + hold)
        else:
            needs.extend(need for _c, _r, need in gates)
        first_publish = not ((doc.get("ecom") or {}).get("shopify_product_id"))
        gaps = (_pm.gaps_before_cost(spine)
                if first_publish and _pm.effective_catalog_status(spine) != "ACTIVE" else [])
        return {"needs": needs, "gaps": [g for g in gaps if g != "cost_price"]}
    except Exception as e:  # noqa: BLE001 - a read-only hint, never a blocker
        logger.warning("[WEBSITE-NEEDS] read failed for %s: %s", product_id, e)
        return {"needs": None, "gaps": []}


# NOTE: registered here (with the other literal /products/* paths like
# /brand-options and /generate-description) so it stays ABOVE the
# GET /products/{product_id} catch-all -- the literal path must win.
@router.get("/similar")
async def get_similar_products(
    request: Request,
    category: str,
    current_user: dict = Depends(get_current_user),
):
    """Live as-you-type "similar products" check for the Add-Product form
    (dup-detect council ruling, Phase 2). The form sends its category and its
    attributes as typed (every other query parameter); the server keys them
    with the create door's own identity_parts, so the client keeps no list of
    what the duplicate key reads.

    Any authenticated catalog operator may call it (mirrors GET /products).
    The matching runs through product_master.find_similar_products, which
    reuses THE same normaliser that builds the spine's identity/duplicate key
    (council rule) -- so what this reports as an exact match is exactly what
    the create door would 409.

    Shape: {"exact_match": {summary}|null, "eye_size_needed": [size, ...],
    "siblings": [summary, ...] (cap 12), "model_colour_count": N}. FAIL-SOFT: any DB trouble returns the empty
    shape with 200 -- the FE strip simply doesn't render; never a 5xx.
    """
    coll = None
    try:
        from database.connection import get_db

        db = get_db()
        if db and getattr(db, "is_connected", False):
            coll = db.db.get_collection("products")
    except Exception as e:  # noqa: BLE001 - hint endpoint, never a blocker
        logger.warning("[SIMILAR] lookup failed: %s", e)
    # One empty answer: the service's, which it gives when there is no
    # collection (a second copy here drifted once already -- eye_size_needed).
    # self_id: the product the editor has open -- never "similar" to itself,
    # nor to a product it was marked different from.
    return _pm.find_similar_products(
        coll,
        category=category,
        attributes={
            k: v for k, v in request.query_params.items() if k not in ("category", "self_id")
        },
        self_id=request.query_params.get("self_id") or None,
    )


class DescriptionGenerateRequest(BaseModel):
    """Input for the Add-Product form's "Auto-fill with AI" button."""

    category: str
    attributes: Dict[str, Any]
    max_length: int = Field(default=350, ge=80, le=1000)


@router.post("/generate-description")
async def generate_product_description(
    body: DescriptionGenerateRequest,
    current_user: dict = Depends(require_roles(*_CATALOG_ROLES)),
):
    """Draft the product description from the filled attribute fields -- the
    Add-Product form's "Auto-fill with AI" button.

    Owner 2026-07-05: the output now matches the DELIBERATE Shopify format the
    live store already uses (Product Details header + model line + ONE
    marketing paragraph + Technical Specifications table + General Information
    table + Warranty section). Shopify has no structured spec fields, so the
    description IS the spec sheet. The tables are built deterministically in
    code from the filled fields (services/product_description.py) -- Claude
    (haiku) writes ONLY the marketing paragraph, in the store's established
    voice, so the structure can never drift and no spec can be invented.

    ALWAYS returns 200 with a `status` the FE keys on -- never a 5xx -- so an
    unavailable model can never block the product-create flow:
      GENERATED         -> description holds the full HTML draft
      EMPTY_ATTRIBUTES  -> nothing usable to write from (fill brand/model first)
      FAILED_NO_KEY     -> no Anthropic key configured (Settings -> Integrations)
      FAILED_GENERATION -> model call failed/timed out (retry later)
    """
    from agents.claude_client import call_claude, is_claude_available
    from ..services.product_description import (
        STORE_PROMISE,
        build_model_line,
        build_shopify_description_html,
    )

    # Only non-empty, human-meaningful fields feed the prompt.
    filled = {
        str(k): str(v).strip()
        for k, v in (body.attributes or {}).items()
        if v is not None and str(v).strip() != ""
    }
    if not filled:
        return {"description": "", "status": "EMPTY_ATTRIBUTES"}

    if not is_claude_available():
        return {"description": "", "status": "FAILED_NO_KEY"}

    spec = _pm.category_spec(body.category)
    category_name = spec.display if spec is not None else str(body.category)
    model_line = build_model_line(category_name, filled)

    system = (
        "You are the product copywriter for Better Vision, an Indian optical "
        "retail chain. Write ONE marketing paragraph (the store's established "
        "voice) for the product described by the attributes given. It will be "
        "placed under the product's spec tables on the storefront. STYLE "
        "(match the store's existing descriptions): open with a line like "
        "'Reflect your style with {brand + model + colour + product type}', "
        "mention the colour/material/look, who it suits (gender) and the size "
        "when given, then close with the store promise sentence: '"
        + STORE_PROMISE
        + "'. Rules: 3-4 sentences, under "
        f"{body.max_length} characters, PLAIN TEXT only (no markdown, no HTML, "
        "no headings, no bullets, no emojis). Use ONLY the attributes provided "
        "-- never invent specifications, certifications or claims. SEO: "
        "naturally include the brand name, model number, product-type word, "
        "gender and colour; no keyword stuffing, each phrase at most twice; "
        "front-load brand + model + product type in the first sentence."
    )
    lines = "\n".join(f"{k}: {v}" for k, v in sorted(filled.items()))
    user_msg = f"Product category: {category_name}\nAttributes:\n{lines}"

    text = await call_claude(system, user_msg, max_tokens=300, timeout=20.0)
    if not text or not text.strip():
        return {"description": "", "status": "FAILED_GENERATION"}

    # Hard-trim the PARAGRAPH to the requested cap at a word boundary (the
    # spec tables are deterministic and not counted against the cap).
    paragraph = text.strip()
    if len(paragraph) > body.max_length:
        paragraph = (
            paragraph[: body.max_length].rsplit(" ", 1)[0].rstrip(" ,;:.") + "."
        )

    # SMART GLASSES are assembled differently, because the live store says so:
    # the 36 Ray-Ban Meta pages are a headline + a paragraph + a <ul> of spec
    # bullets, not the eyewear spec tables. TECH_SPEC_ROWS/GENERAL_INFO_ROWS
    # have no row for a single electronics field (camera, audio, assistant,
    # battery, connectivity, storage, prescription-ready), so the generic
    # builder silently DROPPED every spec the cataloguer had just typed -- and
    # since ProductCreate now models `description`, that is the storefront
    # body. Same AI paragraph either way; only the assembly differs. Falls
    # back to the generic format if there is not enough filled in to build a
    # smart-glass listing at all.
    html = ""
    if _pm.resolve_category(body.category) == "SMARTGLASSES":
        from ..services.smartglass_listing import build_description_html

        html = build_description_html(filled, paragraph)
    if not html:
        html = build_shopify_description_html(category_name, filled, paragraph)
    return {
        "description": html,
        "paragraph": paragraph,
        "model_line": model_line,
        "status": "GENERATED",
    }


class ColourSuggestRequest(BaseModel):
    """Edit screen: the saved product (`product_id`). Review screen: the
    catalog draft (`catalog_id`). Add product (nothing saved yet): the form's
    photo 1 (`image_url`, an IMS-uploaded photo). All send the form's photo
    1, so a photo changed but not yet saved is the one read."""

    product_id: Optional[str] = None
    catalog_id: Optional[str] = None
    image_url: Optional[str] = None
    # Add product only: what is typed so far (brand, model, polarization).
    category: Optional[str] = None
    attributes: Dict[str, Any] = Field(default_factory=dict)


@router.post("/suggest-colour-name")
async def suggest_colour_name(
    body: ColourSuggestRequest,
    current_user: dict = Depends(require_roles(*_CATALOG_ROLES)),
):
    """Suggest a colour name from the product's OWN photo 1 (owner
    2026-10-23). Returns the suggestion only -- never writes; Accept on the
    form saves it through the normal product save. 200 with a `status`
    (SUGGESTED / NO_PHOTO / FAILED_NO_KEY / FAILED_GENERATION) and a plain
    `message`; 404 unknown product; 429 over the per-user cap (charged only
    when the paid call is about to be made)."""
    from ..services.colour_suggest import suggest_colour_name as _suggest

    if not body.product_id and not body.catalog_id and not (body.image_url or "").strip():
        raise HTTPException(status_code=422, detail="Send the product or its photo.")
    uid = str(current_user.get("user_id") or current_user.get("username") or "unknown")
    if body.product_id:
        conn = _family_db_or_503()
        product = conn.get_collection("products").find_one({"product_id": body.product_id})
    elif body.catalog_id:
        from ..dependencies import get_db as _gdb
        from .catalog import _get_catalog_product

        conn = _gdb()
        product = _get_catalog_product(body.catalog_id)
    else:
        from ..dependencies import get_db as _gdb

        conn = _gdb()
        product = {"category": body.category, "attributes": body.attributes or {}}
    if product is None:
        raise HTTPException(status_code=404, detail="Product not found")
    out = await _suggest(product=product, image_url=body.image_url, user_id=uid, db=conn, limit_key=uid)
    if out.get("status") == "RATE_LIMITED":
        raise HTTPException(status_code=429, detail=out["message"])
    return out


@router.get("/categories/list")
async def list_categories(current_user: dict = Depends(get_current_user)):
    """List all product categories"""
    categories = _get_categories_from_db()
    return {"categories": categories}


@router.get("/tags/list")
async def list_tags(
    prefix: Optional[str] = Query(
        None, description="Typeahead prefix (case-insensitive)"
    ),
    limit: int = Query(200, ge=1, le=1000),
    current_user: dict = Depends(get_current_user),
):
    """Known product tags (step-12) for filtering + autocomplete.

    Returns the distinct normalised tags across active products, most-used
    first. `prefix` narrows for typeahead. Fail-soft: no repo -> empty list."""
    repo = get_product_repository()
    if repo is not None:
        try:
            return {"tags": repo.get_tags(prefix=prefix, limit=limit)}
        except Exception:  # noqa: BLE001 - autocomplete must never 500
            return {"tags": []}
    return {"tags": []}


# ============================================================================
# CATALOGUER ATTRIBUTION — who catalogued what
# ============================================================================
# Roles that may see the cataloguer roster + per-user counts (performance
# tracking is a manager concern; regular staff don't need the roster).
# SUPERADMIN auto-passes via require_roles.
_CATALOGUER_VIEW_ROLES = (
    "ADMIN",
    "AREA_MANAGER",
    "STORE_MANAGER",
    "CATALOG_MANAGER",
)

# What only the cataloguer ladder sees on a product (panel finding 4): who
# added, edited or archived it (the roster GET /products/cataloguers
# withholds) and its catalogue flags (notes for the cataloguers). The till
# and the other counter screens get every other field exactly as before.
_ATTRIBUTION_ONLY = (
    "created_by",
    "created_by_name",
    "updated_by",
    "updated_by_name",
    "deleted_by",
    "flags",
)


def _sees_attribution(current_user: dict) -> bool:
    return bool(
        set(current_user.get("roles") or []) & ({"SUPERADMIN"} | set(_CATALOGUER_VIEW_ROLES))
    )


def _strip_attribution(products: List[Dict[str, Any]], current_user: dict):
    """THE strip, in place, for every door that hands out a product doc
    (GET /products, /products/{id}, /products/sku/{sku}). Returns the list."""
    if not _sees_attribution(current_user):
        for p in products:
            _strip_attribution((p.get("family") or {}).get("members", []), current_user)
            for f in _ATTRIBUTION_ONLY:
                p.pop(f, None)
    return products


@router.get("/facets")
async def catalog_facets(
    is_active: Optional[str] = Query(None, pattern="^(true|all)$"),
    current_user: dict = Depends(require_roles(*_CATALOGUER_VIEW_ROLES)),
):
    """The Catalog page's filter options: each filter's distinct values with
    counts ('Black (179)'), the people who added / last edited products (full
    names from users) and the open-flag counts for the red banner, counted
    over the rows the list shows with no other filter (services/catalog_list).
    `is_active=all` = Include inactive. The archived count is admins only.
    Manager ladder, like /products/cataloguers (the roster is a manager
    surface)."""
    repo = get_product_repository()
    if repo is None:
        return {"total": 0}
    from ..dependencies import get_db as _facets_db

    return _catalog_list.facets(
        _facets_db(),
        repo.collection,
        include_inactive=is_active == "all",
        me=current_user.get("user_id") or "",
        is_admin=bool(set(current_user.get("roles") or []) & _ARCHIVE_VIEW_ROLES),
    )


@router.get("/cataloguers")
async def list_cataloguers(
    current_user: dict = Depends(require_roles(*_CATALOGUER_VIEW_ROLES)),
):
    """Distinct product cataloguers with per-user counts (attribution feature).

    One row per distinct `created_by` on the products collection:
      {user_id, name, created_count, last_created_at}
    `name` prefers the stamped created_by_name; legacy docs created before the
    name stamp existed fall back to a batched users lookup, then to the raw id.
    Drives the Inventory "Catalogued by" filter dropdown + performance counts.

    NOTE (route order): registered BEFORE the dynamic GET /products/{product_id}
    in this file, so the literal path is matched first and never shadowed.
    Fail-soft: no repo / aggregation trouble -> empty list, never a 500.
    """
    repo = get_product_repository()
    if repo is None:
        return {"cataloguers": []}

    try:
        rows = repo.cataloguer_stats()
    except Exception:  # noqa: BLE001 - roster must never 500 the page
        rows = []

    # Legacy-name backfill: docs created before created_by_name existed carry
    # only the user_id. Resolve those names in ONE batched users query
    # (fail-soft: unknown ids just render as the raw id).
    missing = [r["_id"] for r in rows if r.get("_id") and not r.get("name")]
    resolved = _resolve_user_names(missing)

    cataloguers = []
    for r in rows:
        uid = r.get("_id")
        if not uid:
            continue
        last = r.get("last_created_at")
        cataloguers.append(
            {
                "user_id": uid,
                "name": r.get("name") or resolved.get(uid) or uid,
                "created_count": int(r.get("created_count") or 0),
                "last_created_at": (
                    last.isoformat() if isinstance(last, datetime) else last
                ),
            }
        )
    return {"cataloguers": cataloguers}


# ============================================================================
# CATALOGUING SCORECARD + QC SAMPLING (attribution phase 2)
# ============================================================================
# Owner requirement: per-user cataloguing performance (volume, approvals,
# corrections received, QC error rate) + a random-sample QC review workflow.
# Manager-ladder gated (same posture as /products/cataloguers).

# Creator ids that are never a human cataloguer.
_NON_CATALOGUER_IDS = (None, "", "system", "SYSTEM")

# Patch keys that count as CATALOGUING fields when classifying a correction
# from a `product.updated` audit row's before/after. Pricing (mrp/offer_price/
# cost_price/discount_category), stock and is_active changes NEVER count.
# Any `attributes.*` dotted key also counts (checked by prefix).
_CATALOGUING_AUDIT_KEYS = frozenset(
    {
        "category",
        "brand",
        "model",
        "name",
        "title",
        "description",
        "images",
        "hsn_code",
        "gst_rate",
        "attributes",
    }
)

# QC verdict error-field vocabulary (mirrored by the FE checkboxes).
_QC_ERROR_FIELDS = (
    "category",
    "brand_model",
    "attributes",
    "pricing",
    "hsn_gst",
    "images",
    "description",
    "name",
)


def _resolve_user_names(user_ids: List[str]) -> Dict[str, str]:
    """Batched user_id -> display-name lookup on the users collection.
    Fail-soft: no db / unknown ids simply resolve to nothing (callers fall
    back to the raw id)."""
    resolved: Dict[str, str] = {}
    ids = [u for u in (user_ids or []) if u]
    if not ids:
        return resolved
    try:
        from ..dependencies import get_db as _get_db_dep

        _db = _get_db_dep()
        if _db is not None:
            users = _db.get_collection("users")
            if users is not None:
                for u in users.find(
                    {"user_id": {"$in": ids}},
                    {"_id": 0, "user_id": 1, "username": 1, "full_name": 1},
                ):
                    uid = u.get("user_id")
                    nm = u.get("username") or u.get("full_name")
                    if uid and nm:
                        resolved[uid] = nm
    except Exception:  # noqa: BLE001 - name enrichment is best-effort
        return {}
    return resolved


def _as_dt(value) -> Optional[datetime]:
    """Coerce a stored timestamp (datetime or ISO string) to a NAIVE datetime
    for windowing comparisons. None when unparseable. Mixed tz sources (audit
    domain rows are local now(), the activity middleware stamps utcnow()) skew
    by a few hours at most, which is immaterial for day-granularity windows."""
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.replace(tzinfo=None)
        except ValueError:
            return None
    return None


def _scorecard_db():
    """The shared db connection, or None (fail-soft) when unavailable."""
    try:
        from ..dependencies import get_db as _get_db_dep

        db = _get_db_dep()
    except Exception:  # noqa: BLE001
        return None
    if db is None or not getattr(db, "is_connected", True):
        return None
    return db


def _bulk_write_duplicate_indices(exc) -> Optional[set]:
    """For a pymongo BulkWriteError whose failures are ALL duplicate-key
    (code 11000), return the failing doc indices; None for anything else
    (caller then treats the exception as a real insert failure). Matched by
    class name so no hard pymongo import is needed."""
    if exc.__class__.__name__ != "BulkWriteError":
        return None
    details = getattr(exc, "details", None) or {}
    write_errors = details.get("writeErrors") or []
    if not write_errors:
        return None
    dup: set = set()
    for we in write_errors:
        if we.get("code") != 11000:
            return None
        dup.add(int(we.get("index", -1)))
    return dup


@router.get("/cataloguing-scorecard")
async def cataloguing_scorecard(
    days: int = Query(30, ge=1, le=365, description="Rolling window in days"),
    current_user: dict = Depends(require_roles(*_CATALOGUER_VIEW_ROLES)),
):
    """Per-user cataloguing performance over a rolling window (default 30d).

    One row per user who created products (or approved promotions) in the
    window: created_count + per-day rate + created_today, approvals (catalog
    promotes), corrections_received, category_coverage, and QC stats from the
    qc_samples verdicts.

    CORRECTIONS METRIC - fully field-classified
    -------------------------------------------
    corrections_received counts DISTINCT products this user created in the
    window that a DIFFERENT user edited within 30 days of creation, where the
    edit changed a CATALOGUING field. EVERY edit door now writes a
    `product.updated` audit row carrying the patch's before/after keys -- the
    product_master engine door (PUT /products/master/{id}), the spine PUT
    (PUT /products/{id}), and the catalog-side PIM door
    (PUT /catalog/products/{id}) -- so classification is complete: an edit
    counts ONLY when a cataloguing field changed (category/brand/model/name/
    title/description/images/attributes[.*]/hsn_code/gst_rate). Pricing
    (mrp/offer_price/cost_price/discount_category), stock and is_active
    changes NEVER count. corrections_classified carries the same number
    (kept alongside the headline for continuity); the field-blind
    "approximate" bucket (baseline middleware rows for catalog-door edits)
    is RETIRED.

    NOTE: catalog-door edits made BEFORE its classified row shipped left only
    field-blind baseline rows, which are no longer read -- those early edits
    are invisible to this metric (acceptable: the door was hours old).
    """
    now = utc_now_naive()
    cutoff = now - timedelta(days=days)
    db = _scorecard_db()
    if db is None:
        return {"days": days, "generated_at": now.isoformat(), "rows": []}

    per_user: Dict[str, Dict[str, Any]] = {}

    def _row(uid: str) -> Dict[str, Any]:
        return per_user.setdefault(
            uid,
            {
                "user_id": uid,
                "name": None,
                "created_count": 0,
                "created_today": 0,
                "per_day_rate": 0.0,
                "approvals": 0,
                "corrections_received": 0,
                "corrections_classified": 0,
                "category_coverage": {},
                "qc": {"sampled": 0, "errors": 0, "error_rate": 0.0},
            },
        )

    # ---- 1. Creations in window (spine products) --------------------------
    creators: Dict[str, tuple] = {}  # product_id -> (creator_id, created_at)
    # created_today is a DAY-BOUNDARY metric for IST stores: the boundary is
    # IST midnight expressed in the naive-UTC frame created_at is stored in
    # (BUG-104 helper; Railway runs UTC, business calendar is Asia/Kolkata).
    from ..utils.ist import ist_day_start_utc

    today_start = ist_day_start_utc()
    try:
        prods = list(
            db.get_collection("products").find(
                {
                    "created_at": {"$gte": cutoff},
                    "created_by": {"$nin": list(_NON_CATALOGUER_IDS)},
                },
                {
                    "_id": 0,
                    "product_id": 1,
                    "created_by": 1,
                    "created_by_name": 1,
                    "category": 1,
                    "created_at": 1,
                },
            )
        )
    except Exception:  # noqa: BLE001 - scorecard must never 500
        prods = []
    for p in prods:
        uid = p.get("created_by")
        if not uid:
            continue
        row = _row(uid)
        row["created_count"] += 1
        if not row["name"] and p.get("created_by_name"):
            row["name"] = p.get("created_by_name")
        cat = p.get("category") or "UNKNOWN"
        row["category_coverage"][cat] = row["category_coverage"].get(cat, 0) + 1
        created_at = _as_dt(p.get("created_at"))
        if created_at is not None and created_at >= today_start:
            row["created_today"] += 1
        pid = p.get("product_id")
        if pid:
            creators[pid] = (uid, created_at)

    # ---- 2. Approvals (catalog_products promote stamps; promoted_at is an
    # ISO string, so the window bound is a string compare -- same format). ----
    try:
        promos = db.get_collection("catalog_products").find(
            {"promoted_at": {"$gte": cutoff.isoformat()}},
            {"_id": 0, "promoted_by": 1},
        )
        for c in promos:
            uid = c.get("promoted_by")
            if uid and uid not in _NON_CATALOGUER_IDS:
                _row(uid)["approvals"] += 1
    except Exception:  # noqa: BLE001
        pass

    # ---- 3. Corrections (field-classified; see docstring) ------------------
    # Baseline middleware rows (action "UPDATE", no field detail) are ignored
    # entirely: every edit door writes its own classified product.updated row.
    corrected_classified: set = set()
    pids = list(creators.keys())
    if pids:
        try:
            audit = db.get_collection("audit_logs")
            for i in range(0, len(pids), 500):
                chunk = pids[i : i + 500]
                audit_rows = audit.find(
                    {
                        "entity_id": {"$in": chunk},
                        "action": "product.updated",
                        # Window bound so the (action, timestamp) / (entity_id,
                        # action) indexes can prune the append-only trail: any
                        # counted edit satisfies edited_at >= created_at >=
                        # cutoff (pre-creation edits are skipped below), and
                        # every row source stamps `timestamp`.
                        "timestamp": {"$gte": cutoff},
                    },
                    {
                        "_id": 0,
                        "entity_id": 1,
                        "actor": 1,
                        "user_id": 1,
                        "timestamp": 1,
                        "ts": 1,
                        "before": 1,
                        "after": 1,
                    },
                )
                for r in audit_rows:
                    pid = r.get("entity_id")
                    info = creators.get(pid)
                    if not info:
                        continue
                    creator_id, created_at = info
                    actor = r.get("actor") or r.get("user_id")
                    if not actor or actor == creator_id:
                        continue  # self-edits are never corrections
                    edited_at = _as_dt(r.get("timestamp")) or _as_dt(r.get("ts"))
                    if edited_at is None or created_at is None:
                        continue
                    # Recency rule: only edits within 30 days of creation count.
                    if edited_at < created_at or edited_at > created_at + timedelta(
                        days=30
                    ):
                        continue
                    keys = set((r.get("before") or {}).keys()) | set(
                        (r.get("after") or {}).keys()
                    )
                    if any(
                        k in _CATALOGUING_AUDIT_KEYS
                        or str(k).startswith("attributes.")
                        for k in keys
                    ):
                        corrected_classified.add(pid)
        except Exception as exc:  # noqa: BLE001
            # Visible (not silent): a cursor timeout here would otherwise
            # masquerade as "zero corrections".
            logger.warning("[SCORECARD] corrections scan failed: %s", exc)
    for pid in corrected_classified:
        row = _row(creators[pid][0])
        row["corrections_classified"] += 1
        row["corrections_received"] += 1

    # ---- 4. QC stats (verdicts on samples drawn in the window) ------------
    try:
        samples = db.get_collection("qc_samples").find(
            {"sampled_at": {"$gte": cutoff}},
            {"_id": 0, "cataloguer_id": 1, "cataloguer_name": 1, "verdict": 1},
        )
        for s in samples:
            uid = s.get("cataloguer_id")
            if not uid or uid in _NON_CATALOGUER_IDS:
                continue
            if not s.get("verdict"):
                continue  # pending items don't count until reviewed
            row = _row(uid)
            if not row["name"] and s.get("cataloguer_name"):
                row["name"] = s.get("cataloguer_name")
            row["qc"]["sampled"] += 1
            if s.get("verdict") == "ERROR":
                row["qc"]["errors"] += 1
    except Exception:  # noqa: BLE001
        pass

    # ---- 5. Finalise rows --------------------------------------------------
    missing_names = [u for u, r in per_user.items() if not r["name"]]
    resolved = _resolve_user_names(missing_names)
    rows = []
    for uid, row in per_user.items():
        row["name"] = row["name"] or resolved.get(uid) or uid
        row["per_day_rate"] = round(row["created_count"] / float(days), 2)
        qc = row["qc"]
        qc["error_rate"] = (
            round(qc["errors"] * 100.0 / qc["sampled"], 1) if qc["sampled"] else 0.0
        )
        rows.append(row)
    rows.sort(key=lambda r: (-r["created_count"], r["user_id"]))
    return {"days": days, "generated_at": now.isoformat(), "rows": rows}


class QcGenerateRequest(BaseModel):
    """POST /products/qc-samples/generate body."""

    days: int = Field(default=7, ge=1, le=90)
    per_user: int = Field(default=10, ge=1, le=50)


class QcVerdictRequest(BaseModel):
    """POST /products/qc-samples/{item_id}/verdict body."""

    verdict: str
    error_fields: Optional[List[str]] = None
    note: Optional[str] = None

    @field_validator("verdict", mode="before")
    @classmethod
    def _validate_verdict(cls, v):
        normed = str(v or "").strip().upper()
        if normed not in ("OK", "ERROR"):
            raise ValueError("verdict must be OK or ERROR")
        return normed

    @field_validator("error_fields")
    @classmethod
    def _validate_error_fields(cls, v):
        if v is None:
            return None
        bad = [f for f in v if f not in _QC_ERROR_FIELDS]
        if bad:
            raise ValueError(
                f"Invalid error_fields {bad}. Allowed: {list(_QC_ERROR_FIELDS)}"
            )
        return v


@router.post("/qc-samples/generate", status_code=201)
async def generate_qc_samples(
    body: QcGenerateRequest,
    current_user: dict = Depends(require_roles(*_CATALOGUER_VIEW_ROLES)),
):
    """Draw a random QC sample batch: up to `per_user` random products per
    distinct cataloguer with creations in the last `days` days.

    A (cataloguer, product) pair that has EVER been sampled -- PENDING or
    already reviewed -- is excluded, so one product yields at most one QC
    datapoint per cataloguer (re-generating never re-queues an unreviewed
    item, and a reviewed defect can never be double-counted into the
    scorecard error rate). One qc_samples doc per sampled item, sharing a
    batch_id. Random pick is server-side random.sample over the eligible
    pool. Concurrent-generate races are backstopped by the partial unique
    index on (cataloguer_id, product_id, status=PENDING): the insert runs
    ordered=False and duplicate-key losers are dropped from the reported
    counts."""
    db = _scorecard_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")

    now = utc_now_naive()
    cutoff = now - timedelta(days=body.days)
    try:
        pool_docs = list(
            db.get_collection("products").find(
                {
                    "created_at": {"$gte": cutoff},
                    "created_by": {"$nin": list(_NON_CATALOGUER_IDS)},
                },
                {
                    "_id": 0,
                    "product_id": 1,
                    "created_by": 1,
                    "created_by_name": 1,
                    "category": 1,
                    "brand": 1,
                    "model": 1,
                    "name": 1,
                    "sku": 1,
                    "images": 1,
                    "created_at": 1,
                },
            )
        )
    except Exception:  # noqa: BLE001
        pool_docs = []

    pools: Dict[str, List[Dict]] = {}
    for p in pool_docs:
        uid = p.get("created_by")
        pid = p.get("product_id")
        if uid and pid:
            pools.setdefault(uid, []).append(p)

    # Pairs already sampled for these cataloguers -- ANY status. A reviewed
    # pair must never be re-sampled (one product = at most one QC datapoint
    # per cataloguer), and a PENDING pair is still awaiting review.
    qc_coll = db.get_collection("qc_samples")
    try:
        already = {
            (r.get("cataloguer_id"), r.get("product_id"))
            for r in qc_coll.find(
                {"cataloguer_id": {"$in": list(pools.keys())}},
                {"_id": 0, "cataloguer_id": 1, "product_id": 1},
            )
        }
    except Exception:  # noqa: BLE001
        already = set()

    names = _resolve_user_names(
        [u for u, docs in pools.items() if not any(d.get("created_by_name") for d in docs)]
    )

    batch_id = str(uuid.uuid4())
    items: List[Dict[str, Any]] = []
    summary: List[Dict[str, Any]] = []
    for uid in sorted(pools.keys()):
        pool = pools[uid]
        eligible = [p for p in pool if (uid, p.get("product_id")) not in already]
        if not eligible:
            continue
        picked = random.sample(eligible, min(body.per_user, len(eligible)))
        cataloguer_name = (
            next((p.get("created_by_name") for p in pool if p.get("created_by_name")), None)
            or names.get(uid)
            or uid
        )
        for p in picked:
            brand = p.get("brand") or ""
            model = p.get("model") or ""
            pname = (
                p.get("name") or f"{brand} {model}".strip() or p.get("sku") or ""
            )
            image_url = _pm.main_photo(p)
            items.append(
                {
                    "item_id": str(uuid.uuid4()),
                    "batch_id": batch_id,
                    "product_id": p.get("product_id"),
                    "product_name": pname,
                    "sku": p.get("sku"),
                    "category": p.get("category"),
                    "image_url": image_url,
                    "cataloguer_id": uid,
                    "cataloguer_name": cataloguer_name,
                    "product_created_at": p.get("created_at"),
                    "status": "PENDING",
                    "sampled_at": now,
                    "sampled_by": current_user.get("user_id"),
                    "sampled_by_name": current_user.get("username"),
                    "window_days": body.days,
                    "per_user_cap": body.per_user,
                }
            )
        summary.append(
            {"user_id": uid, "name": cataloguer_name, "sampled": len(picked)}
        )

    if items:
        # ordered=False + the partial unique index on (cataloguer_id,
        # product_id, status=PENDING) make concurrent generates race-safe:
        # a pair another in-flight generate just inserted fails ITS row only
        # (duplicate key); every other row still lands. Losers are dropped
        # from the reported counts so total_items/summary reflect reality.
        try:
            # Copy each doc: insert_many mutates its args (adds _id), and the
            # response below must stay JSON-clean.
            qc_coll.insert_many([dict(i) for i in items], ordered=False)
        except Exception as exc:  # noqa: BLE001
            dup_indices = _bulk_write_duplicate_indices(exc)
            if dup_indices is None:
                logger.warning("[QC] sample batch insert failed: %s", exc)
                raise HTTPException(
                    status_code=500, detail="Failed to store the QC sample batch"
                ) from exc
            logger.info(
                "[QC] %d duplicate pair(s) skipped (concurrent generate)",
                len(dup_indices),
            )
            dropped = [items[i] for i in dup_indices if i < len(items)]
            items = [it for i, it in enumerate(items) if i not in dup_indices]
            dropped_by_user: Dict[str, int] = {}
            for it in dropped:
                uid = it.get("cataloguer_id")
                dropped_by_user[uid] = dropped_by_user.get(uid, 0) + 1
            for s in summary:
                s["sampled"] = max(0, s["sampled"] - dropped_by_user.get(s["user_id"], 0))
            summary = [s for s in summary if s["sampled"] > 0]

    return {
        "batch_id": batch_id,
        "days": body.days,
        "per_user": body.per_user,
        "total_items": len(items),
        "cataloguers": summary,
    }


@router.get("/qc-samples")
async def list_qc_samples(
    status: Optional[str] = Query(None, pattern="^(PENDING|REVIEWED)$"),
    batch_id: Optional[str] = Query(None),
    cataloguer: Optional[str] = Query(None, description="Filter by cataloguer user_id"),
    limit: int = Query(500, ge=1, le=2000),
    current_user: dict = Depends(require_roles(*_CATALOGUER_VIEW_ROLES)),
):
    """List QC sample items, newest batch first, plus per-batch progress
    summaries (total vs reviewed -- the batch progress is computed over the
    batch_id/cataloguer scope BEFORE the status filter narrows the items).

    Both halves run SERVER-SIDE (qc_samples grows monotonically, so a full
    client-side materialization would degrade with age): the batch progress
    is a $group aggregation over the pre-status scope, and the item fetch
    puts status into the Mongo filter with cursor sort + limit."""
    db = _scorecard_db()
    if db is None:
        return {"items": [], "total": 0, "batches": []}
    qc_coll = db.get_collection("qc_samples")

    flt: Dict[str, Any] = {}
    if batch_id:
        flt["batch_id"] = batch_id
    if cataloguer:
        flt["cataloguer_id"] = cataloguer

    # Per-batch progress: Mongo-side $group over the pre-status scope.
    batches: List[Dict[str, Any]] = []
    try:
        pipeline: List[Dict[str, Any]] = []
        if flt:
            pipeline.append({"$match": dict(flt)})
        pipeline += [
            {
                "$group": {
                    "_id": "$batch_id",
                    "total": {"$sum": 1},
                    "reviewed": {
                        "$sum": {
                            "$cond": [{"$eq": ["$status", "REVIEWED"]}, 1, 0]
                        }
                    },
                    "sampled_at": {"$max": "$sampled_at"},
                }
            },
            {"$sort": {"sampled_at": -1}},
            {"$limit": 20},
        ]
        for b in qc_coll.aggregate(pipeline):
            batches.append(
                {
                    "batch_id": b.get("_id") or "",
                    "total": int(b.get("total") or 0),
                    "reviewed": int(b.get("reviewed") or 0),
                    "sampled_at": b.get("sampled_at"),
                }
            )
    except Exception:  # noqa: BLE001 - progress strip is best-effort
        batches = []

    # Items: status pushed into the Mongo filter; sort + limit on the cursor.
    item_flt = dict(flt)
    if status:
        item_flt["status"] = status
    try:
        rows = list(
            qc_coll.find(item_flt, {"_id": 0}).sort("sampled_at", -1).limit(limit)
        )
    except Exception:  # noqa: BLE001
        rows = []
    return {"items": rows, "total": len(rows), "batches": batches}


@router.post("/qc-samples/{item_id}/verdict")
async def qc_sample_verdict(
    item_id: str,
    body: QcVerdictRequest,
    current_user: dict = Depends(require_roles(*_CATALOGUER_VIEW_ROLES)),
):
    """Record a QC verdict (OK / ERROR + error_fields + note) on a sample item.

    HARD RULES:
      * NO SELF-QC: the item's cataloguer may never verdict their own item
        (403), regardless of role -- another manager must review it.
      * IMMUTABLE: a set verdict returns 409 on re-verdict. Only ADMIN /
        SUPERADMIN may overwrite, and the overwrite stamps overwritten_by
        (+ keeps the previous verdict in previous_verdict)."""
    db = _scorecard_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    qc_coll = db.get_collection("qc_samples")
    item = qc_coll.find_one({"item_id": item_id}, {"_id": 0})
    if item is None:
        raise HTTPException(status_code=404, detail="QC sample item not found")

    if item.get("cataloguer_id") == current_user.get("user_id"):
        raise HTTPException(
            status_code=403,
            detail=(
                "You catalogued this product -- another manager must review it "
                "(no self-QC)."
            ),
        )

    update: Dict[str, Any] = {}
    is_overwrite = bool(item.get("verdict"))
    if is_overwrite:
        roles = set(current_user.get("roles") or [])
        if not (roles & {"ADMIN", "SUPERADMIN"}):
            raise HTTPException(
                status_code=409,
                detail="This item already has a verdict (verdicts are immutable).",
            )
        update["previous_verdict"] = {
            "verdict": item.get("verdict"),
            "error_fields": item.get("error_fields"),
            "note": item.get("note"),
            "reviewed_by": item.get("reviewed_by"),
            "reviewed_by_name": item.get("reviewed_by_name"),
            "reviewed_at": item.get("reviewed_at"),
        }
        update["overwritten_by"] = current_user.get("user_id")
        update["overwritten_by_name"] = current_user.get("username")
        update["overwritten_at"] = utc_now_naive()

    update.update(
        {
            "verdict": body.verdict,
            # error_fields only mean something on an ERROR verdict.
            "error_fields": (body.error_fields or []) if body.verdict == "ERROR" else [],
            "note": body.note,
            "reviewed_by": current_user.get("user_id"),
            "reviewed_by_name": current_user.get("username"),
            "reviewed_at": utc_now_naive(),
            "status": "REVIEWED",
        }
    )
    # CONDITIONAL writes: prod runs multiple uvicorn workers, so the
    # read-then-check above can race a concurrent verdict. The filter
    # re-asserts the expected prior state and matched_count==0 means someone
    # else won the race -> 409, never a silent overwrite.
    if is_overwrite:
        # Pin the previously-read reviewed_at so the previous_verdict
        # snapshot built above is guaranteed consistent with what is being
        # overwritten (a concurrent verdict changes reviewed_at -> no match).
        write_filter = {"item_id": item_id, "reviewed_at": item.get("reviewed_at")}
    else:
        # First verdict: only lands while NO verdict exists. Items are seeded
        # without the field; $in [None, ""] matches both missing and null.
        write_filter = {"item_id": item_id, "verdict": {"$in": [None, ""]}}
    try:
        result = qc_coll.update_one(write_filter, {"$set": update})
    except Exception as exc:  # noqa: BLE001
        logger.warning("[QC] verdict write failed for %s: %s", item_id, exc)
        raise HTTPException(status_code=500, detail="Failed to save verdict") from exc
    if getattr(result, "matched_count", 0) == 0:
        raise HTTPException(
            status_code=409,
            detail=(
                "This item was just verdicted by someone else (verdicts are "
                "immutable). Refresh the list."
            ),
        )
    return qc_coll.find_one({"item_id": item_id}, {"_id": 0})


# ============================================================================
# PRODUCT IMAGES — durable upload + serve (GridFS-backed file store)
# ============================================================================
# The Add Product screen (Quick Add + Guided) uploads product photos here. We
# persist the bytes durably via the shared GridFS-backed file store (same store
# GRN attachments use), so an image survives a
# Railway redeploy, and return a stable URL the create payload sends in the
# product `images` array. Mirrors the expenses upload-bill / download-bill
# pattern (size + mime validation, then store.put / store.get + StreamingResponse).

# Images only -- the shared ALLOWED_MIME_TYPES also permits application/pdf,
# which is not a product image, so gate on this narrower image-only subset.
_IMAGE_MIME_TYPES = frozenset(m for m in ALLOWED_MIME_TYPES if m.startswith("image/"))


def _product_image_mime(content: bytes, *, status: int, refusal: str) -> str:
    """The ONE content gate for every door that stores kind="product_image"
    (audit L1-F41). A Content-Type is only a label - the browser's on an
    upload, the remote server's on a re-host - so the BYTES decide: they must
    be a complete image of an accepted type (services/image_content). Returns
    the mime the bytes ARE; the caller stores and serves that, never the
    label. Anything else is refused with `status` / `refusal` and nothing is
    stored."""
    mime = image_mime_of(content)
    if mime is None or mime not in _IMAGE_MIME_TYPES:
        raise HTTPException(status_code=status, detail=refusal)
    return mime


@router.post("/image", status_code=201)
async def upload_product_image(
    file: UploadFile = File(...),
    current_user: dict = Depends(require_roles(*_CATALOG_ROLES)),
):
    """Upload one product image; persist it durably and return {file_id, url}.

    The returned `url` points at the sibling GET /products/image/{file_id} serve
    endpoint, so the create payload can carry a stable, self-hosted image URL in
    its `images` array (no external CDN needed). Validates the mime is an image
    and the size is within the shared cap before persisting anything.
    """
    if not file.filename:
        raise HTTPException(status_code=400, detail="No file provided")

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Empty file")
    if len(content) > MAX_FILE_SIZE_BYTES:
        raise HTTPException(
            status_code=400,
            detail=f"File exceeds {MAX_FILE_SIZE_BYTES // (1024 * 1024)} MB cap",
        )
    mime = (file.content_type or "").lower()
    if mime not in _IMAGE_MIME_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"File type '{mime}' not allowed. Accepted image types: {sorted(_IMAGE_MIME_TYPES)}",
        )
    mime = _product_image_mime(
        content,
        status=400,
        refusal=(
            "This file is not a valid image (it may be damaged, cut short, a "
            "JPEG larger than 50 megapixels, or not a photo at all). Please "
            "upload a JPEG, PNG, WebP, GIF, HEIC or AVIF image."
        ),
    )

    store = get_file_store()
    if store is None:
        raise HTTPException(status_code=503, detail="File storage unavailable")

    file_id = store.put(
        content=content,
        filename=file.filename,
        mime_type=mime,
        metadata={"kind": "product_image", "uploaded_by": current_user.get("user_id")},
    )
    if not file_id:
        raise HTTPException(status_code=500, detail="File store write failed")

    return {
        "file_id": file_id,
        "url": f"/api/v1/products/image/{file_id}",
        "filename": file.filename,
        "content_type": mime,
        "size": len(content),
    }


class ImageFromUrlBody(BaseModel):
    """Body for the image RE-HOST endpoint."""

    url: str


@router.post("/image/from-url", status_code=201)
def rehost_product_image_from_url(
    body: ImageFromUrlBody,
    current_user: dict = Depends(require_roles(*_CATALOG_ROLES)),
):
    """RE-HOST an external product image into OUR file store.

    Pasted/imported brand-site image URLs get hotlinked otherwise; that
    means the product photo dies whenever the brand site moves the file. This
    endpoint server-side fetches the external image ONCE and persists the
    bytes durably in the shared GridFS store (kind="product_image", exactly
    like the multipart upload above), returning the SAME response shape with a
    stable self-hosted url.

    SECURITY: the fetch goes through services.image_rehost.fetch_external_image
    - http/https only, every host (and every redirect hop, max 3) resolved and
    blocked for private/loopback/link-local/metadata ranges, response mime
    gated to the image allowlist, and the body streamed under the shared size
    cap. Role-gated to the catalog set like the upload. Sync `def` on purpose:
    FastAPI runs it on the threadpool so the blocking fetch never stalls the
    event loop.
    """
    from ..services.image_rehost import (
        ImageFetchError,
        fetch_external_image,
        filename_from_url,
    )

    url = (body.url or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="url is required")

    store = get_file_store()
    if store is None:
        raise HTTPException(status_code=503, detail="File storage unavailable")

    try:
        content, mime, final_url = fetch_external_image(
            url,
            allowed_mimes=_IMAGE_MIME_TYPES,
            max_bytes=MAX_FILE_SIZE_BYTES,
        )
    except ImageFetchError as e:
        raise HTTPException(status_code=e.status, detail=e.detail) from e
    mime = _product_image_mime(
        content,
        status=400,
        refusal="The URL did not return a valid image (not a valid image file).",
    )

    filename = filename_from_url(final_url, mime)
    file_id = store.put(
        content=content,
        filename=filename,
        mime_type=mime,
        metadata={
            "kind": "product_image",
            "uploaded_by": current_user.get("user_id"),
            # Audit: where the bytes came from (never re-fetched from here).
            "source_url": url,
        },
    )
    if not file_id:
        raise HTTPException(status_code=500, detail="File store write failed")

    return {
        "file_id": file_id,
        "url": f"/api/v1/products/image/{file_id}",
        "filename": filename,
        "content_type": mime,
        "size": len(content),
    }


@router.post("/image/{file_id}/edit", status_code=201)
async def edit_product_image(
    file_id: str,
    current_user: dict = Depends(require_roles(*_CATALOG_ROLES)),
):
    """Clean up a previously-uploaded product image: remove its background and
    resize to the catalog standard, then persist the result as a NEW image.

    This runs the DETERMINISTIC cut-out pipeline (services/image_editor.py --
    Photoroom v2/edit pinned to a static backdrop + soft synthetic shadow, so
    the product pixels are preserved; it never repaints the subject). The
    EditSpec.from_env() recipe is the catalog STANDARD (white backdrop, square
    1000x1000 tile, padding) applied identically to every image, so the output
    is consistent across the catalog.

    Additive + backward-compatible: the ORIGINAL image is left untouched; a new
    file_id/url is returned so the caller replaces the entry it just edited.
    Same catalog-write role gate as the multipart upload. Fail-soft: when no
    editor is configured (no Photoroom key), returns 400 with an operator-facing
    hint -- provider internals are never leaked.
    """
    store = get_file_store()
    if store is None:
        raise HTTPException(status_code=503, detail="File storage unavailable")

    # Scope the read to product images (the shared store also holds GRN
    # attachments / expense bills). A wrong-kind or missing id -> 404.
    got = store.get(file_id, require_kind="product_image")
    if got is None:
        raise HTTPException(status_code=404, detail="Image not found")
    raw, _filename, _mime = got

    editor = get_image_editor()
    if not editor.available():
        raise HTTPException(
            status_code=400,
            detail=(
                "Background removal isn't set up. Add a Photoroom API key in "
                "Settings -> Integrations to enable it."
            ),
        )

    try:
        edited = await editor.edit(raw, EditSpec.from_env())
    except RuntimeError as e:
        # Fail-soft: surface a short, provider-agnostic reason (no secrets).
        err = str(e)[:200]
        raise HTTPException(
            status_code=502, detail=f"Background removal failed. {err}"
        ) from e

    edited_mime = _product_image_mime(
        edited,
        status=502,
        refusal="Background removal failed. The editor did not return a valid image.",
    )
    new_id = store.put(
        content=edited,
        filename=f"bg-{file_id}.png",
        mime_type=edited_mime,
        metadata={
            "kind": "product_image",
            "edited_from": file_id,
            "edited_by": current_user.get("user_id"),
        },
    )
    if not new_id:
        raise HTTPException(status_code=503, detail="File store write failed")

    return {"file_id": new_id, "url": f"/api/v1/products/image/{new_id}"}


@router.get("/image/{file_id}")
async def get_product_image(file_id: str):
    """Stream a previously-uploaded product image by its stored file_id.

    Public (no auth): product images are non-sensitive catalog media and the
    returned URL is embedded in <img> tags that don't carry the auth header.
    Catalogued PUBLIC in rbac_policy for the same reason.
    """
    store = get_file_store()
    if store is None:
        raise HTTPException(status_code=503, detail="File storage unavailable")

    # SECURITY: this serve is PUBLIC and reads the SHARED file store (which also
    # holds GRN attachments + expense bills). Scope it to files stamped
    # kind="product_image" at upload so a GRN / expense-bill file_id can NOT be
    # fetched here. A wrong-kind id returns 404, same as a missing one.
    rec = store.get(file_id, require_kind="product_image")
    if rec is None:
        raise HTTPException(status_code=404, detail="Image not found")

    content, filename, mime = rec
    return StreamingResponse(
        io.BytesIO(content),
        media_type=mime or "application/octet-stream",
        headers={
            "Content-Disposition": f'inline; filename="{filename}"',
            # Product images are immutable (a new upload gets a new id), so let
            # the browser cache aggressively.
            "Cache-Control": "public, max-age=31536000, immutable",
        },
    )


@router.get("/sku/{sku}")
async def get_product_by_sku(sku: str, current_user: dict = Depends(get_current_user)):
    """Get product by SKU"""
    repo = get_product_repository()

    if repo is not None:
        product = repo.find_by_sku(sku)
        if product is not None:
            _strip_attribution([product], current_user)
            return mask_cost(product, current_user, "product")
        raise HTTPException(status_code=404, detail="Product not found")

    return {"sku": sku}


@router.get("/{product_id}")
async def get_product(product_id: str, current_user: dict = Depends(get_current_user)):
    """Get product by ID"""
    repo = get_product_repository()

    if repo is not None:
        product = repo.find_by_id(product_id)
        if product is not None:
            # Same image_url alias as list_products (owner bug 2026-07-05):
            # consumers read the singular field; it is photo 1.
            first = _pm.main_photo(product)
            if first:
                product["image_url"] = first
            # As list_products: the drawer's 'Ordered - finish it' reads the
            # one rule (product_master.is_ordered_draft); 'Imported - review
            # & approve' its own (product_master.is_import_pending).
            product["ordered_draft"] = _pm.is_ordered_draft(product)
            product["import_pending"] = _pm.is_import_pending(product)
            _strip_attribution([product], current_user)
            return mask_cost(product, current_user, "product")
        raise HTTPException(status_code=404, detail="Product not found")

    return {"product_id": product_id}


def _family_db_or_503():
    from ..dependencies import get_db as _gdb

    conn = _gdb()
    if conn is None or not getattr(conn, "is_connected", False):
        raise HTTPException(status_code=503, detail="The catalogue is not reachable. Try again.")
    return conn


@router.get("/{product_id}/family")
async def get_product_family(product_id: str, current_user: dict = Depends(get_current_user)):
    """The product's model: its lead, every colour/size (SKU, colour, size,
    MRP, on/off) and, for a product in no model, the lead it can join."""
    try:
        return _pm.family_summary(_family_db_or_503(), product_id)
    except _pm.ProductMasterError as err:
        raise HTTPException(status_code=err.status, detail=err.message) from err


class LinkToModelBody(BaseModel):
    # The model to join; absent = the model's lead found by brand + model number.
    lead_id: Optional[str] = Field(None, max_length=120)


@router.post("/{product_id}/link-to-model")
async def link_product_to_model(
    product_id: str,
    body: LinkToModelBody,
    current_user: dict = Depends(require_roles(*_CATALOG_ROLES)),
):
    """Catalogue review's 'Link to model' (G1): make this product a colour/size
    of its model. A lead_id naming a variant joins that variant's model."""
    from ..dependencies import get_audit_repository as _audit_repo
    from ..services.cache import invalidate_product_lists

    conn = _family_db_or_503()
    products = conn.get_collection("products")
    lead_id = body.lead_id
    if lead_id:
        target = products.find_one({"product_id": lead_id}) or {}
        lead_id = target.get("variant_of") or lead_id
    else:
        doc = products.find_one({"product_id": product_id})
        if doc is None:
            raise HTTPException(status_code=404, detail="Product not found")
        lead = _pm.find_family_lead(products, doc, exclude_id=product_id)
        if lead is None:
            raise HTTPException(status_code=422, detail="No other product has this brand and model number.")
        lead_id = lead["product_id"]
    try:
        out = _pm.link_to_family(
            conn, product_id, lead_id, actor=current_user.get("user_id"), audit_repo=_audit_repo()
        )
    except _pm.ProductMasterError as err:
        raise HTTPException(status_code=err.status, detail=err.message) from err
    invalidate_product_lists()
    return out


@router.post("/{product_id}/unlink-from-model")
async def unlink_product_from_model(
    product_id: str,
    current_user: dict = Depends(require_roles(*_CATALOG_ROLES)),
):
    """Catalogue review's 'Unlink' (G1): this is a different model."""
    from ..dependencies import get_audit_repository as _audit_repo
    from ..services.cache import invalidate_product_lists

    try:
        out = _pm.unlink_from_family(
            _family_db_or_503(), product_id, actor=current_user.get("user_id"), audit_repo=_audit_repo()
        )
    except _pm.ProductMasterError as err:
        raise HTTPException(status_code=err.status, detail=err.message) from err
    invalidate_product_lists()
    return out


@router.put("/{product_id}")
async def update_product(
    product_id: str,
    product: ProductUpdate,
    current_user: dict = Depends(require_roles(*_CATALOG_ROLES)),
):
    """Update product details"""
    refuse_cost_write(current_user, product.cost_price)  # FU-23
    # If the client explicitly sends `category`, it must be a valid non-blank
    # category -- you cannot blank-out / null-out a product's category via update
    # (same GST-default guard as create). Updates that omit `category` are
    # unaffected.
    if "category" in product.model_fields_set:
        product.category = _validate_category_or_422(product.category)

    # Statutory P3 (conservative): you may not CLEAR a product's HSN via update
    # -- an explicit blank hsn_code would leave the invoice / GSTR-1 line with no
    # HSN. Reject only an explicit blank value; omitting hsn_code (the common
    # case) is untouched, and a non-blank edit passes through unchanged. (A
    # null/omitted hsn_code is already stripped downstream, so this guards only
    # the explicit empty-string clear.)
    if (
        "hsn_code" in product.model_fields_set
        and product.hsn_code is not None
        and not str(product.hsn_code).strip()
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "HSN code cannot be cleared. Every taxable product line needs a "
                "valid HSN for the invoice and GSTR-1 export."
            ),
        )

    repo = get_product_repository()

    if repo is not None:
        existing = repo.find_by_id(product_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Product not found")
        # S4: an average is corrected only through its correction box.
        from ..services import product_cost
        from ..services.product_cost import refuse_editor_cost

        refuse_editor_cost(existing, product.cost_price)

        # S4: the cost is never in the plain write below -- it would overwrite
        # a bill landing between the check above and that write. The check
        # proved a sent figure equals the average; a first cost is seeded
        # once the save lands (written only while there is still no average).
        update_data = product.model_dump(
            exclude_unset=True, exclude=product_cost.NOT_IN_EDITOR_WRITES
        )
        _first_cost = product_cost.editor_first_cost(existing, product.cost_price)
        # The save check's own fields: never stored as sent.
        _check_near = bool(update_data.pop("check_near_duplicates", False))
        update_data.pop("distinct_from", None)

        # Hub Phase 0 hardening: drop explicit-null values before any persist.
        # ProductUpdate fields are Optional, so a client can send mrp:null /
        # offer_price:null -- which slips past Field(gt=0) (it only constrains a
        # PRESENT float) AND past _assert_mrp_ge_offer (it early-returns on None)
        # AND past the never-demote restamp, then $sets null onto a live
        # purchasable product's price. Mirrors the service-layer update_product
        # None-strip. A field is CLEARED with its empty value ("" / []), never null.
        update_data = {k: v for k, v in update_data.items() if v is not None}
        # A category change (the editor offers one on an ordered draft, which
        # nothing on the shelf or sold has used yet) re-derives what the
        # category decides at the create door (normalise_payload): the
        # canonical category, the HSN unless the edit names one -- and so the
        # rate (below) -- and the identity (rekey_on_edit, below).
        category_expected = None
        if "category" in update_data:
            # Also fence an alias-equivalent category write: an earlier draft
            # edit may change the stored category before this save lands.
            category_expected = {
                key: existing[key] if key in existing else {"$exists": False}
                for key in ("category", "catalog_status", "provisional")
            }
            update_data["category"] = (
                _pm.resolve_category(update_data["category"]) or update_data["category"]
            )
            if update_data["category"] != (
                _pm.resolve_category(existing.get("category")) or existing.get("category")
            ):
                # Match the editor: only an unfinished ordered product -- or an
                # import nobody has approved yet -- may change category (nothing
                # of either is on the shelf or sold). Check before rekey, twin or
                # audit writes.
                if not (_pm.is_ordered_draft(existing) or _pm.is_import_pending(existing)):
                    raise HTTPException(
                        status_code=409,
                        detail="Product category can only be changed on an unfinished ordered product.",
                    )
                update_data.setdefault("hsn_code", hsn_for_category(update_data["category"]))
        if _catalog_list.switches_on_archived(existing, update_data.get("is_active")):
            raise HTTPException(status_code=409, detail=_catalog_list.USE_RESTORE)
        if update_data.get("is_active") is True and _pm.is_import_pending(existing):
            # An import goes on sale through its approval only (approve_import).
            raise HTTPException(
                status_code=409,
                detail="This product is an import waiting for approval. Approve it in Needs review to switch it on.",
            )
        # Pre-write snapshot for the take-down / republish rule below: read
        # BEFORE repo.update (an in-memory repo hands back the live dict).
        _was_active = existing.get("is_active", True)

        # Hub Phase 0: deep-merge a partial attributes patch onto the existing
        # attributes so a DRAFT's in-attributes gap (CL power/expiry_date,
        # OPTICAL_LENS index/coating) can be filled and auto-promoted by the
        # restamp below. An explicit value in the patch wins; existing keys are
        # preserved. Persisted as the full merged attributes dict.
        _gtin_written = _barcode_moved = False
        if "attributes" in update_data:
            # Case ONLY the keys this submit carries, BEFORE the merge. Casing
            # the merged bag would rewrite every stored attribute on every
            # save, including ones the owner had corrected by hand.
            _patch = update_data["attributes"] or {}
            _patch = _pm.apply_field_casing(_patch, only=set(_patch.keys()))
            # The GTIN is the barcode that goes to Shopify and Google: the edit
            # door refuses junk exactly like the create door (same guard, strict)
            # in the keys this submit carries. A stored barcode key in another
            # spelling ('GTIN') folds onto the one key and leaves storage in
            # this write, so Remove removes it; a gtin the fold makes passes
            # the one-holder check like a sent one.
            try:
                _category = update_data.get("category") or existing.get("category")
                _patch = _pm._guard_gtin_attribute(
                    _patch, strict=True, category=_category
                )
                update_data["attributes"], _gtin_written = _pm.merge_attributes_edit(
                    existing.get("attributes"), _patch, repo, product_id, _category
                )
                # A gtin / upc this save sent or moved must land on the twin too.
                _stored = existing.get("attributes") or {}
                _barcode_moved = any(
                    k in _patch
                    or (update_data["attributes"].get(k) or "") != (_stored.get(k) or "")
                    for k in MANUFACTURER_BARCODE_ATTRIBUTES
                )
            except _pm.ProductMasterError as err:
                raise HTTPException(
                    status_code=err.status, detail=_pm_error_detail(err)
                ) from err
            # Catalog Dictionary: the update path must enforce the same
            # owner-configured value lists as the create door (create runs it
            # inside normalise_payload; PUT does not go through that path).
            try:
                from ..dependencies import get_db as _get_db_dep

                _dict_db = _get_db_dep()
            except Exception:  # noqa: BLE001
                _dict_db = None
            try:
                update_data["attributes"] = _pm.enforce_dictionary_values(
                    update_data.get("category") or existing.get("category"),
                    update_data["attributes"],
                    db=_dict_db,
                    # A value this product already stores stays valid.
                    stored=existing.get("attributes"),
                )
            except _pm.ProductMasterError as err:
                raise HTTPException(
                    status_code=err.status, detail=_pm_error_detail(err)
                ) from err

        # The HSN decides the rate on EDIT too, not just at create. Without
        # this, the create door derived gst_rate from hsn_code and a later PUT
        # could set either one alone -- so a product could be edited into a
        # stored rate its own HSN does not carry, which is precisely the drift
        # the door exists to stop, one screen over. Same call, same
        # owner-editable table (services/gst_rates.resolve_gst_rate_strict) as
        # the create door and as the purchase side. Only runs when this edit
        # touches HSN or rate; an HSN the table cannot settle leaves whatever
        # the editor sent alone.
        # (After the attributes merge: the clip-on HSN rule (D156) reads what
        # the product ends up with.)
        update_data.update(
            _pm.clip_hsn_on_edit(
                update_data.get("category") or existing.get("category"),
                existing.get("attributes"),
                update_data.get("attributes") or existing.get("attributes"),
                update_data.get("hsn_code"),
            )
        )
        if "hsn_code" in update_data or "gst_rate" in update_data:
            _eff_hsn = update_data.get("hsn_code") or existing.get("hsn_code")
            _rate_from_hsn, _ = _gst_strict(_eff_hsn)
            if _rate_from_hsn is not None:
                update_data["gst_rate"] = _rate_from_hsn

        # Validate modality enum if a CL modality is being set.
        if update_data.get("modality") and update_data["modality"] not in CL_MODALITIES:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid modality. Allowed: {', '.join(CL_MODALITIES)}",
            )

        # The product barcode is the manufacturer's GTIN (format + check digit +
        # uniqueness), validated the moment one is set and stored without
        # separators. Only runs when `barcode` is in the payload; a blank value
        # (clear) is allowed and left as sent.
        if "barcode" in update_data:
            _gtin = _validate_product_barcode_or_400(
                update_data["barcode"], repo, product_id
            )
            if _gtin:
                update_data["barcode"] = _gtin

        # Validate MRP >= Offer Price using the EFFECTIVE post-update values.
        # The old check only fired when BOTH fields were in the payload, so a
        # single-field edit -- lowering mrp below the existing offer_price, OR
        # raising offer_price above the existing mrp -- slipped a product into
        # an MRP < offer state. We merge the incoming change onto the existing
        # doc and validate regardless of which field(s) are present, mirroring
        # the create-path guard. Both share services/pricing_caps via the
        # _assert_mrp_ge_offer helper so the MRP-rule lives in one place.
        # A price, tier or brand change can make the standing offer too deep:
        # judge the EFFECTIVE offer against the effective cap whenever one
        # moves; otherwise only the MRP rule (a legacy offer never blocks an
        # unrelated edit the form re-sends unchanged prices with).
        # THE check on the product the edit RESULTS in -- its brand included
        # when only attributes.brand_name moves (product_master.
        # offer_problem_after_edit, shared with update_product).
        _offer_problem = _pm.offer_problem_after_edit(existing, update_data)
        if _offer_problem:
            raise HTTPException(status_code=400, detail=_offer_problem)

        # Step-12: normalise tags on edit so the stored shape is identical to the
        # canonical create (lowercase/trim/dedupe). An explicit [] clears tags.
        if "tags" in update_data:
            update_data["tags"] = _pm.normalise_tags(update_data["tags"])

        # Model families (G1): a variant's model-level fields are edited on
        # its model; the model's edit reaches every variant (after the save).
        _model_changes: Dict[str, Any] = {}
        try:
            _pm.assert_variant_model_fields(
                existing,
                update_data.get("attributes"),
                brand=update_data.get("brand"),
                model=update_data.get("model"),
                category=update_data.get("category"),
            )
        except _pm.ProductMasterError as err:
            raise HTTPException(
                status_code=err.status, detail=_pm_error_detail(err)
            ) from err
        if "attributes" in update_data:
            _model_changes = _pm.model_field_changes(
                existing.get("attributes") or {}, update_data["attributes"]
            )
        # The model edit reaches every variant after the save: refuse it whole,
        # before anything is written, if a variant's offer would break the cap.
        if _model_changes and not existing.get("variant_of"):
            _family = _pm.family_offer_problem(existing, _model_changes, repo)
            if _family:
                raise HTTPException(status_code=400, detail=_family)

        # An identity edit (eye size, CL power...) re-keys the product by the
        # create rule; a clash with another product is the create door's 409.
        try:
            _pm.rekey_on_edit(existing, update_data, product_repo=repo)
        except _pm.ProductMasterError as err:
            raise HTTPException(
                status_code=err.status, detail=_pm_error_detail(err)
            ) from err

        # 'It's a different product' answers join the stored ones; the
        # same-model check runs only when this edit moved the identity (a
        # price edit on the older twin never asks).
        _distinct = _stamped_distinct_from(
            product.distinct_from, repo, current_user, stored=existing.get("distinct_from"),
            me={**existing, **update_data},
        )
        if _distinct is not None:
            update_data["distinct_from"] = _distinct
        if _check_near and update_data.get("identity_key") not in (None, existing.get("identity_key")):
            _merged = {**existing, **update_data}
            _refuse_near_duplicate(repo, {**_pm.identity_spine(_merged), "attributes": _pm._identity_attributes(_merged)}, me=_merged)

        # Cataloguer attribution: THE edit stamp (catalog_list.edit_stamp) --
        # who (id + display name, the JWT's username, falling back to the raw
        # id so a stale previous editor's name can never survive next to a
        # new editor's id) and when (edited_at). Creation attribution is
        # immutable: ProductUpdate has no created_by* fields and the
        # None-strip above cannot introduce them, so created_by /
        # created_by_name are never rewritten here.
        update_data.update(
            _catalog_list.edit_stamp(
                current_user.get("user_id"), current_user.get("username")
            )
        )

        # A size with no website row can never take the barcode on every copy:
        # refused BEFORE the spine write (the same check as the review editor).
        if _barcode_moved and existing.get("variant_of"):
            try:
                from ..dependencies import get_db as _gdb_row

                _pm.assert_size_row(existing.get("sku"), _gdb_row())
            except _pm.ProductMasterError as err:
                raise HTTPException(
                    status_code=err.status, detail=_pm_error_detail(err)
                ) from err

        if category_expected is not None:
            saved = repo.update(product_id, update_data, expected=category_expected)
            if not saved:
                raise HTTPException(
                    status_code=409,
                    detail="Product category or catalogue status changed. Reload before saving.",
                )
        else:
            saved = repo.update(product_id, update_data)
        if saved:
            _restamp_base = existing
            if _first_cost is not None:
                from ..dependencies import get_db as _gdb_cost

                _seeded = product_cost.seed_editor_cost(
                    _gdb_cost(), product_id, _first_cost, current_user.get("user_id")
                )
                if _seeded:  # the restamp below reads the product with its cost
                    _restamp_base = {**existing, "cost_price": _seeded["new_cost"],
                                     "cost_price_is_catalogue_only": False}
            if _gtin_written and "barcode" not in update_data:
                _pm.drop_legacy_spine_barcode(repo, product_id)
            # Compact field-classified audit row (scorecard corrections): the
            # spine PUT is the primary FE edit door, and without this row an
            # other-user pricing-only edit would be (over-)counted as a
            # correction. before/after carry the patch's changed top-level
            # KEYS with light values only (heavy payloads elided) -- the
            # corrections classifier reads keys, not values. Twin: the catalog
            # PIM door (catalog.update_catalog_product) writes the same row
            # shape -- keep the two in sync. Fail-soft: an audit hiccup never
            # blocks the product save.
            try:
                # identity_key is derived from the edited fields (rekey_on_edit),
                # a stamp like updated_by, never a field someone corrected.
                _changed_keys = [
                    k
                    for k in update_data.keys()
                    if k
                    not in (
                        "updated_by",
                        "updated_by_name",
                        "edited_at",
                        "identity_key",
                    )
                ]
                if _changed_keys:
                    from ..dependencies import (
                        get_audit_repository as _get_audit_repo,
                    )

                    _audit_repo = _get_audit_repo()
                    if _audit_repo is not None:
                        _HEAVY = ("attributes", "images", "description")
                        _before: Dict[str, Any] = {}
                        _after: Dict[str, Any] = {}
                        for _k in _changed_keys:
                            if _k in _HEAVY:
                                _before[_k] = "[changed]"
                                _after[_k] = "[changed]"
                            else:
                                _before[_k] = existing.get(_k)
                                _after[_k] = update_data.get(_k)
                        _audit_repo.create(
                            {
                                "action": "product.updated",
                                "actor": current_user.get("user_id"),
                                "user_id": current_user.get("user_id"),
                                "entity_type": "product",
                                "entity_id": product_id,
                                "timestamp": utc_now_naive(),
                                "ts": utc_now_iso(),
                                "source": "spine_put",
                                "before": _before,
                                "after": _after,
                            }
                        )
            except Exception:  # noqa: BLE001
                logger.warning(
                    "[PRODUCTS] update audit row skipped for %s",
                    product_id,
                    exc_info=True,
                )
            # Hub Phase 0 + products convergence + audit C1, through THE path
            # every door that writes a product takes
            # (grn_accept.catalogue_write_done): the catalog-done restamp as a
            # GUARDED single-doc write -- NOT folded into the blind $set above;
            # auto-promotes a DRAFT the edit just completed, never demotes,
            # forward-only (DECISION A) -- then the ONE mirror onto the
            # catalog_products twin (do not re-inline it here; a finished
            # provisional draft turns active on its twin too and leaves Needs
            # review), the asks for cataloguing that wait on nothing any more
            # close, and an edit that leaves the product catalogue-complete
            # puts the units receipts were holding for it on the shelf (the
            # same accept path "Add to stock" runs). Fail-soft: the save stands.
            from .vendors.grn_accept import catalogue_write_done

            mirror_outcome = {}
            status_fields, released = catalogue_write_done(
                product_id, _restamp_base, update_data, product_repo=repo,
                mirror_outcome=mirror_outcome,
            )
            # Sync audit gap #2 (owner, 2026-09-06): is_active off -> take the
            # twin OFF Shopify; back on -> queue it for the next live sync.
            # The ONE rule lives in services/online_delist (same call as the
            # catalog drawer and the /products/master door). Fail-soft: the
            # product save stands even if Shopify says no.
            if "is_active" in update_data:
                from ..dependencies import get_db as _gdb_delist
                from ..services import online_delist as _delist

                await _delist.on_active_flip(
                    _gdb_delist(),
                    existing,
                    was_active=_was_active,
                    now_active=update_data["is_active"],
                    actor=current_user,
                )
            # Manage Barcode: spine and twin hold ONE code (the twin's is the
            # one the push sends). A twin that kept the old one is a failed
            # save, never a success -- LAST, so the take-down above still ran.
            if _barcode_moved and not mirror_outcome.get("saved"):
                raise HTTPException(
                    status_code=503,
                    detail="Saved on the product but not on its catalogue copy "
                    "- press Save again.",
                )
            family_not_updated: List[str] = []
            if _model_changes and not existing.get("variant_of"):
                from ..dependencies import get_audit_repository as _family_audit_repo
                from ..dependencies import get_db as _family_db

                family_not_updated = _pm.propagate_model_fields(
                    lead={**existing, **update_data},
                    changes=_model_changes,
                    actor=current_user.get("user_id"),
                    actor_name=current_user.get("username"),
                    product_repo=repo,
                    audit_repo=_family_audit_repo(),
                    db=_family_db(),
                )
            return {
                "message": "Product updated",
                "product_id": product_id,
                "released_units": released,
                "family_not_updated": family_not_updated,
            }

        raise HTTPException(status_code=500, detail="Failed to update product")

    return {"message": "Product updated"}
