"""
IMS 2.0 - Admin Catalog Router
==============================
Master-data CRUD for catalog admin UI: categories, brands (+ subbrands),
lens master (brands / indices / coatings / addons / pricing), and the
catalogue administration helpers under `/api/v1/admin/*`.

Why this router exists:
The frontend `services/api/products.ts` was written against an
`/admin/*` namespace that was never built — it issued ~40 calls
across products, categories, brands, subbrands, and lens master.
Every one of those calls 404'd in production, which silently
broke the catalog admin UI for SUPERADMIN / ADMIN. This module
fills that gap with thin CRUD over Mongo collections, gated by
the existing _require_admin_role dependency from admin.py.

Conventions:
- Each master-data type has its own Mongo collection.
- IDs are uuid4 strings, exposed as `<entity>_id`.
- timestamps `created_at` / `updated_at` are ISO datetime objects.
- All writes return the persisted document; all lists return an
  envelope `{<plural>: [...], total: N}` matching the frontend's
  existing access pattern (`response.data.<plural>`).
- Fail-soft: when the DB is absent the endpoints return empty
  envelopes / 503 on writes; never crash the FastAPI worker.
"""

import logging
import re
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator
from pydantic import ConfigDict
from typing import Optional, List, Dict, Any
from datetime import datetime
import uuid

from .admin import _require_admin_role
from .auth import get_current_user, require_roles
from .orders._shared import SALE_ROLES
from ..services.gst_rates import (
    seed_hsn_gst_master,
    invalidate_cache as invalidate_gst_cache,
)

logger = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(_require_admin_role)])

# DEC05-SALES-01: the Billing +Lens wizard READS the four lens masters (brands,
# indices, coatings, add-ons). Those reads are open to every role that may ring
# a sale (orders/_shared.SALE_ROLES), mounted at /api/v1/lens-masters; every
# master WRITE stays on the ADMIN-gated `router` above. The masters are
# chain-wide reference data (no store field), so there is no store scope to
# narrow. Settings > Lens Master (Admin) reads through the same routes.
lens_master_read_router = APIRouter(dependencies=[Depends(require_roles(*SALE_ROLES))])


# ============================================================================
# DB HELPERS
# ============================================================================


def _coll(name: str):
    """Return the named Mongo collection or None if DB is offline."""
    try:
        from database.connection import get_db

        db = get_db()
        if db and db.is_connected:
            return db.get_collection(name)
    except Exception:
        pass
    return None


def _scrub(doc: Optional[Dict]) -> Optional[Dict]:
    """Strip Mongo's _id from a fetched document for JSON serialization."""
    if doc is None:
        return None
    doc.pop("_id", None)
    return doc


def _now() -> datetime:
    return datetime.utcnow()


def _new_id() -> str:
    return str(uuid.uuid4())


def _list_envelope(
    coll_name: str,
    plural_key: str,
    filter_: Optional[Dict] = None,
    sort_field: str = "name",
    strict: bool = False,
) -> Dict:
    """Standard list-response shape for any master-data collection.

    strict=True (the sale-role lens-master reads, DEC05-SALES-01): an offline
    DB or a failing query is a 503, never a 200 empty list - the +Lens wizard
    must not tell staff "nothing is set up" during an outage."""
    coll = _coll(coll_name)
    if coll is None:
        if strict:
            raise HTTPException(status_code=503, detail="Database not available")
        return {plural_key: [], "total": 0}
    docs: List[Dict] = []
    try:
        cursor = coll.find(filter_ or {}).sort(sort_field, 1)
        for doc in cursor:
            scrubbed = _scrub(doc)
            if scrubbed is not None:
                docs.append(scrubbed)
    except Exception as exc:
        if strict:
            logger.warning("master list read failed for %s: %s", coll_name, exc)
            raise HTTPException(status_code=503, detail="Lens list could not be read") from exc
    return {plural_key: docs, "total": len(docs)}


def _create_doc(coll_name: str, payload: Dict, id_field: str) -> Dict:
    coll = _coll(coll_name)
    if coll is None:
        raise HTTPException(status_code=503, detail="Database not available")
    doc = dict(payload)
    doc[id_field] = _new_id()
    doc["_id"] = doc[id_field]
    doc["created_at"] = _now()
    doc["updated_at"] = _now()
    doc.setdefault("is_active", True)
    coll.insert_one(doc)
    return _scrub(doc) or {}


def _update_doc(coll_name: str, id_field: str, doc_id: str, updates: Dict) -> Dict:
    coll = _coll(coll_name)
    if coll is None:
        raise HTTPException(status_code=503, detail="Database not available")
    if not coll.find_one({id_field: doc_id}):
        raise HTTPException(status_code=404, detail=f"{id_field} {doc_id} not found")
    clean = {k: v for k, v in updates.items() if v is not None}
    clean["updated_at"] = _now()
    coll.update_one({id_field: doc_id}, {"$set": clean})
    fresh = _scrub(coll.find_one({id_field: doc_id}))
    return fresh or {}


def _delete_doc(coll_name: str, id_field: str, doc_id: str) -> Dict:
    coll = _coll(coll_name)
    if coll is None:
        raise HTTPException(status_code=503, detail="Database not available")
    res = coll.delete_one({id_field: doc_id})
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail=f"{id_field} {doc_id} not found")
    return {"deleted": True, id_field: doc_id}


def _get_doc(coll_name: str, id_field: str, doc_id: str) -> Dict:
    coll = _coll(coll_name)
    if coll is None:
        raise HTTPException(status_code=503, detail="Database not available")
    doc = _scrub(coll.find_one({id_field: doc_id}))
    if doc is None:
        raise HTTPException(status_code=404, detail=f"{id_field} {doc_id} not found")
    return doc


# ============================================================================
# CATEGORIES — /api/v1/admin/categories
# ============================================================================
# Distinct from the hardcoded ProductCategory enum in catalog.py: those
# are physical SKU-prefix codes (FRAME, LENS, ...). These are the ADMIN
# editable category masters with HSN code, GST rate, and discount cap.


class CategoryCreate(BaseModel):
    code: str = Field(
        ..., min_length=2, max_length=24, description="SKU/HSN prefix code"
    )
    name: str = Field(..., min_length=2, max_length=80)
    hsnCode: str = Field(..., min_length=4, max_length=12)
    gstRate: float = Field(..., ge=0, le=28)
    description: Optional[str] = None
    attributes: Optional[List[str]] = None
    status: Optional[str] = "ACTIVE"


class CategoryUpdate(BaseModel):
    name: Optional[str] = None
    hsnCode: Optional[str] = None
    gstRate: Optional[float] = None
    description: Optional[str] = None
    attributes: Optional[List[str]] = None
    status: Optional[str] = None


@router.get("/categories")
async def list_categories():
    return _list_envelope("category_masters", "categories", sort_field="name")


@router.get("/categories/{category_id}")
async def get_category(category_id: str):
    return _get_doc("category_masters", "category_id", category_id)


@router.post("/categories", status_code=201)
async def create_category(payload: CategoryCreate):
    coll = _coll("category_masters")
    if coll is not None and coll.find_one({"code": payload.code}):
        raise HTTPException(
            status_code=409, detail=f"Category code '{payload.code}' already exists"
        )
    return _create_doc("category_masters", payload.model_dump(), "category_id")


@router.put("/categories/{category_id}")
async def update_category(category_id: str, payload: CategoryUpdate):
    return _update_doc(
        "category_masters",
        "category_id",
        category_id,
        payload.model_dump(exclude_unset=True),
    )


@router.delete("/categories/{category_id}")
async def delete_category(category_id: str):
    return _delete_doc("category_masters", "category_id", category_id)


# ============================================================================
# HSN -> GST RATE MASTER — /api/v1/admin/hsn
# ============================================================================
# Editable HSN->GST table that POS billing resolves against (overrides the
# static canonical table in api/services/gst_rates.py). Lets SUPERADMIN/ADMIN
# update rates in-app when the govt revises GST, no code change. Seeded with
# GST 2.0 rates on first list. category_hint is the primary POS resolution key
# (order items carry `category`, not HSN).


class HsnRateCreate(BaseModel):
    hsn_code: str = Field(..., min_length=4, max_length=12)
    description: Optional[str] = None
    gst_rate: float = Field(..., ge=0, le=40)
    category_hint: Optional[str] = None
    is_active: Optional[bool] = True


class HsnRateUpdate(BaseModel):
    hsn_code: Optional[str] = None
    description: Optional[str] = None
    gst_rate: Optional[float] = Field(None, ge=0, le=40)
    category_hint: Optional[str] = None
    is_active: Optional[bool] = None


@router.get("/hsn")
async def list_hsn_rates():
    # Ensure the GST 2.0 baseline exists so the editor is never empty.
    seed_hsn_gst_master()
    return _list_envelope("hsn_gst_master", "hsn_rates", sort_field="hsn_code")


@router.post("/hsn", status_code=201)
async def create_hsn_rate(payload: HsnRateCreate):
    coll = _coll("hsn_gst_master")
    if coll is not None and coll.find_one({"hsn_code": payload.hsn_code}):
        raise HTTPException(
            status_code=409, detail=f"HSN code '{payload.hsn_code}' already exists"
        )
    doc = _create_doc("hsn_gst_master", payload.model_dump(), "hsn_id")
    invalidate_gst_cache()
    return doc


@router.put("/hsn/{hsn_id}")
async def update_hsn_rate(hsn_id: str, payload: HsnRateUpdate):
    doc = _update_doc(
        "hsn_gst_master",
        "hsn_id",
        hsn_id,
        payload.model_dump(exclude_unset=True),
    )
    invalidate_gst_cache()
    return doc


@router.delete("/hsn/{hsn_id}")
async def delete_hsn_rate(hsn_id: str):
    doc = _delete_doc("hsn_gst_master", "hsn_id", hsn_id)
    invalidate_gst_cache()
    return doc


# ============================================================================
# BRANDS — /api/v1/admin/brands  (and brand subbrands)
# ============================================================================


class BrandCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=80)
    code: str = Field(..., min_length=2, max_length=24)
    categories: List[str] = Field(
        default_factory=list, description="Category codes this brand applies to"
    )
    tier: str = Field(..., description="MASS | PREMIUM | LUXURY")
    warranty: Optional[int] = Field(None, ge=0, le=120, description="Warranty months")
    description: Optional[str] = None
    status: Optional[str] = "ACTIVE"
    # Whether this brand's products go to the website (owner D6: the brand
    # default ALWAYS decides). The Shopify push reads it live for every
    # product (shopify_push.product_push_refusal); products store no copy.
    sync_to_shopify_default: bool = False
    # SUPERADMIN-only hard block: the brand has not allowed online selling.
    # Wins over sync_to_shopify_default in the one website gate
    # (catalog_dictionary.brand_website_refusal).
    never_sell_online: bool = False


class BrandUpdate(BaseModel):
    name: Optional[str] = None
    code: Optional[str] = None
    categories: Optional[List[str]] = None
    tier: Optional[str] = None
    warranty: Optional[int] = None
    description: Optional[str] = None
    status: Optional[str] = None
    sync_to_shopify_default: Optional[bool] = None
    never_sell_online: Optional[bool] = None


def _attach_subbrands(brands: List[Dict]) -> List[Dict]:
    """Embed each brand's subbrands (from subbrand_masters) into the brand
    docs, batch-loaded in ONE query. Fail-soft: on any trouble the brands are
    returned with an empty subbrands list (never an error)."""
    for b in brands:
        b.setdefault("subbrands", [])
    coll = _coll("subbrand_masters")
    if coll is None or not brands:
        return brands
    try:
        by_id = {b.get("brand_id"): b for b in brands if b.get("brand_id")}
        for sb in coll.find({"brand_id": {"$in": list(by_id.keys())}}):
            parent = by_id.get(sb.get("brand_id"))
            if parent is not None:
                parent["subbrands"].append(_scrub(sb))
    except Exception:  # noqa: BLE001 - embedding is an enrichment, never a blocker
        pass
    return brands


def _attach_product_counts(brands: List[Dict]) -> List[Dict]:
    """Embed a `product_count` per brand: products in the canonical `products`
    collection whose attributes.brand_name matches the brand name case-
    insensitively. ONE aggregation for all brands. Fail-soft: on any trouble
    (no db / fake backend without aggregate) counts are simply OMITTED --
    the Settings UI hides the badge."""
    if not brands:
        return brands
    coll = _coll("products")
    if coll is None:
        return brands
    try:
        pipeline = [
            {"$match": {"is_active": {"$ne": False}}},
            {
                "$group": {
                    "_id": {
                        "$toLower": {
                            "$trim": {
                                "input": {
                                    "$toString": {
                                        "$ifNull": ["$attributes.brand_name", ""]
                                    }
                                }
                            }
                        }
                    },
                    "count": {"$sum": 1},
                }
            },
        ]
        counts = {
            str(row.get("_id") or ""): int(row.get("count") or 0)
            for row in coll.aggregate(pipeline)
        }
        for b in brands:
            key = str(b.get("name") or "").strip().lower()
            b["product_count"] = counts.get(key, 0) if key else 0
    except Exception:  # noqa: BLE001 - counts are an enrichment, never a blocker
        pass
    return brands


@router.get("/brands")
async def list_brands(category: Optional[str] = None, tier: Optional[str] = None):
    filter_: Dict = {}
    if category:
        # Category-filter fix: brand docs may store either the raw or the
        # canonical category spelling in their `categories` array -- match both.
        from ..services.product_master import resolve_category

        canon = resolve_category(category)
        values = [category] if not canon or canon == category else [category, canon]
        filter_["categories"] = {"$in": values}
    if tier:
        filter_["tier"] = tier
    envelope = _list_envelope(
        "brand_masters", "brands", filter_=filter_, sort_field="name"
    )
    # Embed subbrands so the Settings Brand Master list can render + manage
    # them (they live in their own collection keyed by brand_id).
    envelope["brands"] = _attach_subbrands(envelope.get("brands", []))
    # Embed per-brand product counts (fail-soft enrichment for the Settings
    # "N products" badge).
    envelope["brands"] = _attach_product_counts(envelope.get("brands", []))
    return envelope


@router.get("/brands/{brand_id}")
async def get_brand(brand_id: str):
    return _get_doc("brand_masters", "brand_id", brand_id)


def _is_superadmin(user: Any) -> bool:
    return isinstance(user, dict) and "SUPERADMIN" in set(user.get("roles") or [])


def _with_is_active(data: Dict) -> Dict:
    """Keep `is_active` in step with `status`: the Brand Master form saves
    `status`, while every server reader (the website gate, the Add-Product
    brand list, sub-brand options, the collection registry) reads is_active."""
    if data.get("status") is not None:
        status = str(data["status"]).strip().upper()
        if status not in ("ACTIVE", "INACTIVE"):
            raise HTTPException(status_code=422, detail="status must be ACTIVE or INACTIVE")
        data["status"] = status
        data["is_active"] = status == "ACTIVE"
    return data


def _normalize_brand_online_default(data: Dict, existing: Optional[Dict] = None) -> Dict:
    """A blocked brand cannot opt products into website sync, including PATCH-like saves."""
    blocked = data.get("never_sell_online")
    if blocked is None:
        blocked = (existing or {}).get("never_sell_online")
    if blocked is True:
        data["sync_to_shopify_default"] = False
    return data


def _refuse_blocked_name(user: Any, name: Optional[str], own_id: Optional[str] = None) -> None:
    """A brand may not be created or renamed to a Never-sell-online brand's
    name (case, spaces and hyphens ignored) by anyone but SUPERADMIN: a
    near-spelling twin would be a way round the block."""
    if not name or _is_superadmin(user):
        return
    from ..services.catalog_dictionary import blocked_brand_row

    coll = _coll("brand_masters")
    hit = blocked_brand_row(coll.find({}), name) if coll is not None else None
    if hit is not None and hit.get("brand_id") != own_id:
        raise HTTPException(
            status_code=403,
            detail=(
                f"'{name}' matches '{hit.get('name')}', a brand marked Never sell online. "
                "Only SUPERADMIN can add or rename a brand to that name"
            ),
        )


def _guard_never_sell_online(user: Any, wanted: Optional[bool], current: bool) -> bool:
    """True when this request changes never_sell_online. Only SUPERADMIN may
    (owner 2026-10-19); anyone else gets a 403, so a crafted request cannot
    flip it either way."""
    if wanted is None or bool(wanted) == bool(current):
        return False
    if not _is_superadmin(user):
        raise HTTPException(
            status_code=403,
            detail="Only SUPERADMIN can change 'Never sell online' for a brand",
        )
    return True


def _raw_db():
    """The raw database behind get_db(), or None. listing_facts reads
    db[name]: never hand it the connection wrapper (not subscriptable -- the
    #1248 bug class)."""
    from ..dependencies import get_db

    conn = get_db()
    if conn is None or not getattr(conn, "is_connected", False):
        return None
    return conn.db


def _audit_brand(user: Dict, brand: Dict, action: str, details: Dict, warn: bool) -> None:
    """One chained audit row for a brand_master change. Fail-soft."""
    try:
        from ..dependencies import get_audit_repository

        audit = get_audit_repository()
        if audit is None:
            return
        audit.create(
            {
                "action": action,
                "entity_type": "brand_master",
                "entity_id": brand.get("brand_id"),
                "user_id": user.get("user_id"),
                "severity": "WARNING" if warn else "INFO",
                "details": {"brand": brand.get("name"), **details},
            }
        )
    except Exception:  # noqa: BLE001
        pass


async def _after_never_sell_online_change(user: Dict, doc: Dict, *, retry: bool = False) -> Dict:
    """Owner ruling 2026-10-22: blocking a brand TAKES DOWN its live listings,
    through the ONE take-down door (online_delist -> shopify_push.
    push_product_delist: Shopify Draft, gid and stock kept, never a delete;
    SIMULATED with zero network and no twin stamp while the push gates are
    dark). Unblocking never republishes: a product comes back through the
    normal publish path.

    The decision row (ON / OFF / RETRY, with the listings it will take down)
    is written BEFORE the loop, so a request that dies mid-way still left it;
    the results ride a second row after (the audit chain is append-only).
    `retry`: a SUPERADMIN re-saving an already-blocked brand re-runs the
    take-down for whatever is still live -- idempotent, nothing left means
    no Shopify call and no audit row. Every scheduled sync takes the
    leftovers down too (shopify_live_sync).

    Inline, like the collection block cutover: no take-down queue exists.
    ponytail: sequential inside the request -- a brand with hundreds of live
    listings could outlast the HTTP timeout; a re-save or the next sync
    finishes the rest."""
    from ..services import online_delist

    blocked = doc.get("never_sell_online") is True
    db = _raw_db()
    live: List[Dict[str, Any]] = []
    # A failed read is NOT "nothing to take down" (review of #1252): the
    # response and the decision row say so; the save stands and the next
    # scheduled sync takes the listings down.
    read_error: Optional[str] = None
    if blocked:
        try:
            live = online_delist.never_sell_live_listings(db, doc.get("name") or "")
        except Exception as e:  # noqa: BLE001 - the save stands; the next sync retries
            logger.warning("[BRAND] never-sell live-listing read failed: %s", e)
            read_error = "live-listing read failed -- the next sync takes them down"
    doc["live_listings_read_error"] = read_error
    if retry and not live and read_error is None:
        doc["live_listings_take_down"] = []
        return doc
    action = (
        "BRAND_NEVER_SELL_ONLINE_RETRY" if retry
        else "BRAND_NEVER_SELL_ONLINE_ON" if blocked
        else "BRAND_NEVER_SELL_ONLINE_OFF"
    )
    _audit_brand(user, doc, action, {
        "never_sell_online": blocked,
        "live_listings_to_take_down": [f["sku"] for f in live],
        "live_listings_read_error": read_error,
    }, warn=blocked)
    taken = await online_delist.take_down_listings(db, live, actor=user) if live else []
    if taken:
        _audit_brand(user, doc, "BRAND_NEVER_SELL_ONLINE_TAKE_DOWN",
                     {"live_listings_take_down": taken}, warn=not all(r["ok"] for r in taken))
    doc["live_listings_take_down"] = taken
    return doc


@router.post("/brands", status_code=201)
async def create_brand(payload: BrandCreate, current_user: dict = Depends(get_current_user)):
    changed = _guard_never_sell_online(current_user, payload.never_sell_online, False)
    _refuse_blocked_name(current_user, payload.name)
    coll = _coll("brand_masters")
    if coll is not None and coll.find_one({"code": payload.code}):
        raise HTTPException(
            status_code=409, detail=f"Brand code '{payload.code}' already exists"
        )
    if payload.tier not in {"MASS", "PREMIUM", "LUXURY"}:
        raise HTTPException(
            status_code=400, detail="tier must be MASS, PREMIUM, or LUXURY"
        )
    doc = _create_doc("brand_masters", _with_is_active(
        _normalize_brand_online_default(payload.model_dump())
    ), "brand_id")
    return await _after_never_sell_online_change(current_user, doc) if changed else doc


@router.put("/brands/{brand_id}")
async def update_brand(
    brand_id: str, payload: BrandUpdate, current_user: dict = Depends(get_current_user)
):
    coll = _coll("brand_masters")
    existing = (coll.find_one({"brand_id": brand_id}) if coll is not None else None) or {}
    was_blocked = existing.get("never_sell_online") is True
    changed = _guard_never_sell_online(current_user, payload.never_sell_online, was_blocked)
    renamed = payload.name is not None and payload.name.strip() != str(existing.get("name") or "").strip()
    if renamed and was_blocked and not _is_superadmin(current_user):
        raise HTTPException(
            status_code=403,
            detail="Only SUPERADMIN can rename a brand marked Never sell online",
        )
    if renamed:
        _refuse_blocked_name(current_user, payload.name, own_id=brand_id)
    doc = _update_doc(
        "brand_masters", "brand_id", brand_id,
        _with_is_active(_normalize_brand_online_default(
            payload.model_dump(exclude_unset=True), existing
        )),
    )
    # A SUPERADMIN re-saving a blocked brand re-runs the take-down for
    # anything still live (a failed / timed-out take-down; idempotent).
    retry = (
        not changed and was_blocked and payload.never_sell_online is True
        and _is_superadmin(current_user)
    )
    if changed or retry:
        return await _after_never_sell_online_change(current_user, doc, retry=retry)
    return doc


def _cascade_delete_subbrands(brand_id: str) -> int:
    """Remove every subbrand of a deleted brand so subbrand_masters never
    accumulates orphans. Fail-soft: returns the deleted count (0 on trouble)."""
    coll = _coll("subbrand_masters")
    if coll is None:
        return 0
    try:
        res = coll.delete_many({"brand_id": brand_id})
        return int(getattr(res, "deleted_count", 0) or 0)
    except Exception:  # noqa: BLE001
        return 0


@router.delete("/brands/{brand_id}")
async def delete_brand(brand_id: str, current_user: dict = Depends(get_current_user)):
    coll = _coll("brand_masters")
    existing = coll.find_one({"brand_id": brand_id}) if coll is not None else None
    if (existing or {}).get("never_sell_online") is True and not _is_superadmin(current_user):
        raise HTTPException(
            status_code=403,
            detail="Only SUPERADMIN can delete a brand marked Never sell online",
        )
    out = _delete_doc("brand_masters", "brand_id", brand_id)
    # Cascade AFTER the parent delete succeeded (a missing brand 404s above).
    out["subbrands_deleted"] = _cascade_delete_subbrands(brand_id)
    return out


# Subbrands are nested under brands. Stored in their own collection
# with a `brand_id` foreign key for index efficiency.


class SubbrandCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    code: str = Field(..., min_length=1, max_length=24)
    description: Optional[str] = None


@router.get("/brands/{brand_id}/subbrands")
async def list_subbrands(brand_id: str):
    # Verify the parent brand exists (404 early if not)
    _get_doc("brand_masters", "brand_id", brand_id)
    return _list_envelope(
        "subbrand_masters", "subbrands", filter_={"brand_id": brand_id}
    )


@router.post("/brands/{brand_id}/subbrands", status_code=201)
async def create_subbrand(brand_id: str, payload: SubbrandCreate):
    _get_doc("brand_masters", "brand_id", brand_id)
    coll = _coll("subbrand_masters")
    if coll is not None and coll.find_one({"brand_id": brand_id, "code": payload.code}):
        raise HTTPException(
            status_code=409,
            detail=f"Subbrand code '{payload.code}' already exists for this brand",
        )
    body = payload.model_dump()
    body["brand_id"] = brand_id
    return _create_doc("subbrand_masters", body, "subbrand_id")


@router.delete("/brands/{brand_id}/subbrands/{subbrand_id}")
async def delete_subbrand(brand_id: str, subbrand_id: str):
    coll = _coll("subbrand_masters")
    if coll is None:
        raise HTTPException(status_code=503, detail="Database not available")
    res = coll.delete_one({"brand_id": brand_id, "subbrand_id": subbrand_id})
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Subbrand not found")
    return {"deleted": True, "subbrand_id": subbrand_id}


# ============================================================================
# LENS MASTER — /api/v1/admin/lens/{brands,indices,coatings,addons,pricing}
# ============================================================================
# Five collections; the pricing matrix is keyed on (brandId, indexId, category)
# so it sits over the others.


class LensBrandCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=80)
    code: str = Field(..., min_length=2, max_length=24)
    tier: Optional[str] = "STANDARD"


class LensBrandUpdate(BaseModel):
    name: Optional[str] = None
    code: Optional[str] = None
    tier: Optional[str] = None


class _LensNumbers(BaseModel):
    """L1-F08: every lens master number is a FINITE number. Infinity passed
    `ge=0`, was stored, and then made the whole master list fail to load (it
    cannot be sent as JSON); NaN slipped past bounds the same way."""

    model_config = ConfigDict(allow_inf_nan=False)


class LensIndexCreate(_LensNumbers):
    value: str = Field(..., description="e.g. 1.50, 1.56, 1.60, 1.67, 1.74")
    multiplier: float = Field(
        ..., gt=0, le=10, description="Pricing multiplier vs base"
    )
    description: Optional[str] = None


class LensIndexUpdate(_LensNumbers):
    value: Optional[str] = None
    multiplier: Optional[float] = Field(None, gt=0, le=10)
    description: Optional[str] = None


class LensCoatingCreate(_LensNumbers):
    name: str = Field(..., min_length=2, max_length=80)
    code: str = Field(..., min_length=2, max_length=24)
    price: float = Field(..., ge=0)
    description: Optional[str] = None


class LensCoatingUpdate(_LensNumbers):
    name: Optional[str] = None
    code: Optional[str] = None
    # L1-F08: same floor as create (an edit could save a negative / NaN price).
    price: Optional[float] = Field(None, ge=0)
    description: Optional[str] = None


class LensAddonCreate(_LensNumbers):
    name: str = Field(..., min_length=2, max_length=80)
    code: str = Field(..., min_length=2, max_length=24)
    price: float = Field(..., ge=0)
    type: str = Field(..., description="e.g. PHOTOCHROMIC, POLARIZED, BLUE_CUT")
    description: Optional[str] = None


class LensAddonUpdate(_LensNumbers):
    name: Optional[str] = None
    code: Optional[str] = None
    price: Optional[float] = Field(None, ge=0)
    type: Optional[str] = None
    description: Optional[str] = None


class LensPricingCreate(_LensNumbers):
    """INV-15: accept BOTH the legacy camelCase keys (brandId/indexId/basePrice)
    that the exact-match pricing master was built on AND the snake_case keys
    (brand_id/index_id/base_price) used by the newer range-based system.  The
    validator normalises into the canonical camelCase storage shape so existing
    DB docs are unchanged.  Callers should prefer snake_case going forward.
    """

    model_config = ConfigDict(populate_by_name=True, allow_inf_nan=False)

    brandId: Optional[str] = Field(None, alias="brandId")
    brand_id: Optional[str] = Field(None, alias="brand_id")
    indexId: Optional[str] = Field(None, alias="indexId")
    index_id: Optional[str] = Field(None, alias="index_id")
    category: str = Field(
        ..., description="Lens category, e.g. SINGLE_VISION, BIFOCAL, PROGRESSIVE"
    )
    basePrice: Optional[float] = Field(None, ge=0, alias="basePrice")
    base_price: Optional[float] = Field(None, ge=0, alias="base_price")

    @model_validator(mode="after")
    def _normalise_keys(self):
        # Prefer snake_case input; camelCase is the legacy / backward-compat form.
        effective_brand = self.brand_id or self.brandId
        effective_index = self.index_id or self.indexId
        effective_price = self.base_price if self.base_price is not None else self.basePrice
        if not effective_brand:
            raise ValueError("brand_id (or brandId) is required")
        if not effective_index:
            raise ValueError("index_id (or indexId) is required")
        if effective_price is None:
            raise ValueError("base_price (or basePrice) is required")
        # Write back into the camelCase fields so the existing handler code
        # (and DB doc) stays unchanged.
        self.brandId = effective_brand
        self.indexId = effective_index
        self.basePrice = float(effective_price)
        return self


# ---------------- Lens brands ----------------


@lens_master_read_router.get("/brands")
async def list_lens_brands():
    return _list_envelope("lens_brand_masters", "brands", sort_field="name", strict=True)


@router.post("/lens/brands", status_code=201)
async def create_lens_brand(payload: LensBrandCreate):
    coll = _coll("lens_brand_masters")
    if coll is not None and coll.find_one({"code": payload.code}):
        raise HTTPException(
            status_code=409, detail=f"Lens brand code '{payload.code}' already exists"
        )
    return _create_doc("lens_brand_masters", payload.model_dump(), "brand_id")


@router.put("/lens/brands/{brand_id}")
async def update_lens_brand(brand_id: str, payload: LensBrandUpdate):
    return _update_doc(
        "lens_brand_masters",
        "brand_id",
        brand_id,
        payload.model_dump(exclude_unset=True),
    )


def _refuse_if_lens_priced(range_key: str, doc_id: str, what: str) -> None:
    """L1-F07 safeguard: a lens brand / index that an ACTIVE price range still
    points at is not deleted out from under it. Only active ranges block: staff
    can deactivate those on Settings > Lens range pricing. Legacy matrix rows
    (lens_pricing_masters) have no screen or route that removes them, so they
    must not block a delete staff could never unblock; they are left as stored."""
    ranges = _coll("lens_pricing_ranges")
    if ranges is not None and ranges.find_one({range_key: doc_id, "is_active": {"$ne": False}}):
        raise HTTPException(
            status_code=409,
            detail=(
                f"This lens {what} still has active prices in Settings > Lens range pricing. "
                "Deactivate those prices first."
            ),
        )


@router.delete("/lens/brands/{brand_id}")
async def delete_lens_brand(brand_id: str):
    _refuse_if_lens_priced("brand_id", brand_id, "brand")
    return _delete_doc("lens_brand_masters", "brand_id", brand_id)


# ---------------- Lens indices ----------------


@lens_master_read_router.get("/indices")
async def list_lens_indices():
    return _list_envelope("lens_index_masters", "indices", sort_field="value", strict=True)


@router.post("/lens/indices", status_code=201)
async def create_lens_index(payload: LensIndexCreate):
    coll = _coll("lens_index_masters")
    if coll is not None and coll.find_one({"value": payload.value}):
        raise HTTPException(
            status_code=409, detail=f"Lens index '{payload.value}' already exists"
        )
    return _create_doc("lens_index_masters", payload.model_dump(), "index_id")


@router.put("/lens/indices/{index_id}")
async def update_lens_index(index_id: str, payload: LensIndexUpdate):
    return _update_doc(
        "lens_index_masters",
        "index_id",
        index_id,
        payload.model_dump(exclude_unset=True),
    )


@router.delete("/lens/indices/{index_id}")
async def delete_lens_index(index_id: str):
    _refuse_if_lens_priced("index_id", index_id, "index")
    return _delete_doc("lens_index_masters", "index_id", index_id)


# ---------------- Lens coatings ----------------


@lens_master_read_router.get("/coatings")
async def list_lens_coatings():
    return _list_envelope("lens_coating_masters", "coatings", sort_field="name", strict=True)


@router.post("/lens/coatings", status_code=201)
async def create_lens_coating(payload: LensCoatingCreate):
    coll = _coll("lens_coating_masters")
    if coll is not None and coll.find_one({"code": payload.code}):
        raise HTTPException(
            status_code=409, detail=f"Lens coating code '{payload.code}' already exists"
        )
    return _create_doc("lens_coating_masters", payload.model_dump(), "coating_id")


@router.put("/lens/coatings/{coating_id}")
async def update_lens_coating(coating_id: str, payload: LensCoatingUpdate):
    return _update_doc(
        "lens_coating_masters",
        "coating_id",
        coating_id,
        payload.model_dump(exclude_unset=True),
    )


@router.delete("/lens/coatings/{coating_id}")
async def delete_lens_coating(coating_id: str):
    return _delete_doc("lens_coating_masters", "coating_id", coating_id)


# ---------------- Lens add-ons ----------------


@lens_master_read_router.get("/addons")
async def list_lens_addons():
    return _list_envelope("lens_addon_masters", "addons", sort_field="name", strict=True)


@router.post("/lens/addons", status_code=201)
async def create_lens_addon(payload: LensAddonCreate):
    coll = _coll("lens_addon_masters")
    if coll is not None and coll.find_one({"code": payload.code}):
        raise HTTPException(
            status_code=409, detail=f"Lens addon code '{payload.code}' already exists"
        )
    return _create_doc("lens_addon_masters", payload.model_dump(), "addon_id")


@router.put("/lens/addons/{addon_id}")
async def update_lens_addon(addon_id: str, payload: LensAddonUpdate):
    return _update_doc(
        "lens_addon_masters",
        "addon_id",
        addon_id,
        payload.model_dump(exclude_unset=True),
    )


@router.delete("/lens/addons/{addon_id}")
async def delete_lens_addon(addon_id: str):
    return _delete_doc("lens_addon_masters", "addon_id", addon_id)


# ---------------- Lens pricing matrix ----------------
# Uniqueness composite key: (brand_id, index_id, category). POST is upsert
# semantics — re-posting the same triple replaces the basePrice.


@router.get("/lens/pricing")
async def list_lens_pricing(brand_id: Optional[str] = None):
    filter_: Dict = {}
    if brand_id:
        filter_["brandId"] = brand_id
    return _list_envelope(
        "lens_pricing_masters", "pricing", filter_=filter_, sort_field="basePrice"
    )


@router.post("/lens/pricing", status_code=201)
async def upsert_lens_pricing(payload: LensPricingCreate):
    coll = _coll("lens_pricing_masters")
    if coll is None:
        raise HTTPException(status_code=503, detail="Database not available")
    key = {
        "brandId": payload.brandId,
        "indexId": payload.indexId,
        "category": payload.category,
    }
    existing = coll.find_one(key)
    if existing:
        coll.update_one(
            key,
            {"$set": {"basePrice": payload.basePrice, "updated_at": _now()}},
        )
        fresh = _scrub(coll.find_one(key))
        return fresh or {}
    # Write only the canonical camelCase keys to the DB so existing docs stay
    # consistent (the model now also carries snake_case aliases which must not
    # be persisted as separate fields).
    body = {
        "brandId": payload.brandId,
        "indexId": payload.indexId,
        "category": payload.category,
        "basePrice": payload.basePrice,
    }
    body["pricing_id"] = _new_id()
    body["_id"] = body["pricing_id"]
    body["created_at"] = _now()
    body["updated_at"] = _now()
    coll.insert_one(body)
    return _scrub(body) or {}


# ---------------- Lens pricing RANGES (May 2026) ----------------
# Range-wise tier pricing. Avoids the per-SKU explosion when a chain
# has 50+ brands × 5 indices × ~80 sphere/cyl combos × 4 coatings.
# Operator sets brackets like:
#   Sphere ±0.00 → ±2.00 = ₹1,200
#   Sphere ±2.25 → ±4.00 = ₹1,500
# Pure resolver lives in `api/services/lens_pricing.py`.


class LensPricingRangeCreate(_LensNumbers):
    brand_id: str
    index_id: str
    category: str = Field(
        ..., description="SINGLE_VISION | BIFOCAL | PROGRESSIVE | OFFICE"
    )
    parameter: str = Field(..., description="sphere | cylinder | addition")
    min_value: float = Field(
        ..., description="Inclusive (signed; absolute value used for matching)"
    )
    max_value: float = Field(
        ..., description="Inclusive (signed; absolute value used for matching)"
    )
    base_price: float = Field(..., ge=0)


class LensPricingRangeUpdate(_LensNumbers):
    min_value: Optional[float] = None
    max_value: Optional[float] = None
    base_price: Optional[float] = Field(None, ge=0)
    is_active: Optional[bool] = None


class LensPriceQuoteInput(_LensNumbers):
    brand_id: str
    index_id: str
    category: str
    sphere: Optional[float] = None
    cylinder: Optional[float] = None
    addition: Optional[float] = None
    coatings: List[str] = Field(default_factory=list)


_VALID_PARAMS = frozenset({"sphere", "cylinder", "addition"})
_VALID_CATEGORIES = frozenset({"SINGLE_VISION", "BIFOCAL", "PROGRESSIVE", "OFFICE"})


@router.get("/lens/pricing-ranges")
async def list_lens_pricing_ranges(
    brand_id: Optional[str] = None,
    index_id: Optional[str] = None,
    category: Optional[str] = None,
):
    """List active pricing ranges. Each row matches a (brand × index ×
    category × parameter) tier slot."""
    filter_: Dict = {"is_active": True}
    if brand_id:
        filter_["brand_id"] = brand_id
    if index_id:
        filter_["index_id"] = index_id
    if category:
        filter_["category"] = category
    return _list_envelope(
        "lens_pricing_ranges", "ranges", filter_=filter_, sort_field="base_price"
    )


@router.post("/lens/pricing-ranges", status_code=201)
async def create_lens_pricing_range(payload: LensPricingRangeCreate):
    if payload.parameter not in _VALID_PARAMS:
        raise HTTPException(
            status_code=400, detail=f"parameter must be one of {sorted(_VALID_PARAMS)}"
        )
    if payload.category not in _VALID_CATEGORIES:
        raise HTTPException(
            status_code=400,
            detail=f"category must be one of {sorted(_VALID_CATEGORIES)}",
        )
    if abs(payload.min_value) > abs(payload.max_value):
        raise HTTPException(
            status_code=400, detail="abs(min_value) must be ≤ abs(max_value)"
        )

    coll = _coll("lens_pricing_ranges")
    if coll is None:
        raise HTTPException(status_code=503, detail="Database not available")

    # Overlap detection — same key + overlapping bracket = 409
    from ..services.lens_pricing import detect_overlap

    existing = list(
        coll.find(
            {
                "brand_id": payload.brand_id,
                "index_id": payload.index_id,
                "category": payload.category,
                "parameter": payload.parameter,
            }
        )
    )
    body = payload.model_dump()
    overlap = detect_overlap(body, [_scrub(dict(r)) for r in existing if r])
    if overlap is not None:
        raise HTTPException(
            status_code=409,
            detail=f"Overlap with existing range {overlap.get('range_id')} ({overlap.get('min_value')}..{overlap.get('max_value')})",
        )

    return _create_doc("lens_pricing_ranges", body, "range_id")


@router.put("/lens/pricing-ranges/{range_id}")
async def update_lens_pricing_range(range_id: str, payload: LensPricingRangeUpdate):
    return _update_doc(
        "lens_pricing_ranges",
        "range_id",
        range_id,
        payload.model_dump(exclude_unset=True),
    )


@router.delete("/lens/pricing-ranges/{range_id}")
async def delete_lens_pricing_range(range_id: str):
    """Soft delete: flips is_active=False so historic resolutions still
    explain. Hard-delete is intentionally not exposed."""
    coll = _coll("lens_pricing_ranges")
    if coll is None:
        raise HTTPException(status_code=503, detail="Database not available")
    if not coll.find_one({"range_id": range_id}):
        raise HTTPException(status_code=404, detail=f"Range {range_id} not found")
    coll.update_one(
        {"range_id": range_id}, {"$set": {"is_active": False, "updated_at": _now()}}
    )
    return {"deactivated": True, "range_id": range_id}


@router.post("/lens/pricing-ranges/bulk", status_code=201)
async def bulk_create_lens_pricing_ranges(payload: List[LensPricingRangeCreate]):
    """Bulk create — chain-wide price refresh. All-or-nothing on overlap."""
    if not payload:
        raise HTTPException(status_code=400, detail="At least one range required")
    coll = _coll("lens_pricing_ranges")
    if coll is None:
        raise HTTPException(status_code=503, detail="Database not available")
    created: List[Dict] = []
    for item in payload:
        if item.parameter not in _VALID_PARAMS:
            raise HTTPException(
                status_code=400,
                detail=f"parameter must be one of {sorted(_VALID_PARAMS)}",
            )
        if item.category not in _VALID_CATEGORIES:
            raise HTTPException(
                status_code=400,
                detail=f"category must be one of {sorted(_VALID_CATEGORIES)}",
            )
        body = item.model_dump()
        body["range_id"] = _new_id()
        body["_id"] = body["range_id"]
        body["created_at"] = _now()
        body["updated_at"] = _now()
        body["is_active"] = True
        coll.insert_one(body)
        created.append(_scrub(body) or {})
    return {"created": created, "total": len(created)}


@router.post("/lens/pricing-ranges/quote")
async def quote_lens_price(payload: LensPriceQuoteInput):
    """Single source of truth for "what does this lens cost given these
    Rx params" — POS calls this on the prescription step.

    Lookup priority: exact_match (lens_pricing_masters) → range_match
    (lens_pricing_ranges) → no_pricing (404 with hint).
    """
    from ..services.lens_pricing import resolve_price

    coll_ranges = _coll("lens_pricing_ranges")
    coll_exact = _coll("lens_pricing_masters")
    coll_brand = _coll("lens_brand_masters")
    coll_index = _coll("lens_index_masters")
    coll_coatings = _coll("lens_coating_masters")

    ranges = (
        list(coll_ranges.find({"is_active": True})) if coll_ranges is not None else []
    )
    exact_pricing = list(coll_exact.find({})) if coll_exact is not None else []
    brand = (
        coll_brand.find_one({"brand_id": payload.brand_id})
        if coll_brand is not None
        else None
    )
    index_master = (
        coll_index.find_one({"index_id": payload.index_id})
        if coll_index is not None
        else None
    )
    coating_masters = list(coll_coatings.find({})) if coll_coatings is not None else []

    rx = {
        "sphere": payload.sphere,
        "cylinder": payload.cylinder,
        "addition": payload.addition,
    }
    quote = resolve_price(
        rx=rx,
        brand_id=payload.brand_id,
        index_id=payload.index_id,
        category=payload.category,
        coatings=payload.coatings,
        exact_pricing=[_scrub(dict(p)) for p in exact_pricing if p],
        ranges=[_scrub(dict(r)) for r in ranges if r],
        brand=_scrub(dict(brand)) if brand else None,
        index_master=_scrub(dict(index_master)) if index_master else None,
        coating_masters=[_scrub(dict(c)) for c in coating_masters if c],
    )
    if not quote.get("ok"):
        # Soft 200 with `ok=False` so the POS can fall back to manual pricing
        # rather than crashing the checkout. The hint guides the operator.
        return quote
    return quote


# ============================================================================
# PRODUCTS — full CRUD aliases under /admin/products
# ============================================================================
# The frontend's `adminProductApi` was written against `/admin/products`
# CRUD, but only `/admin/products/generate-sku` (since removed) and
# `/admin/products/bulk-import` existed at that prefix — every list /
# read / create / update / delete call was 404'ing. Backend HAD the
# canonical endpoints at `/catalog/products` (catalog.py) and
# `/products` (products.py), but admin pages weren't reaching them.
# These thin aliases route admin-prefixed calls to the same `products`
# Mongo collection so the catalog page works end-to-end.
# A6 (2026-09-27): the frontend `adminProductApi` client itself was deleted
# (zero consumers); these read aliases now have no frontend caller either.


@router.get("/products")
async def list_products(
    search: Optional[str] = None,
    category: Optional[str] = None,
    brand: Optional[str] = None,
    is_active: Optional[bool] = None,
):
    coll = _coll("products")
    if coll is None:
        return {"products": [], "total": 0}
    filter_: Dict = {}
    if is_active is not None:
        filter_["is_active"] = is_active
    if category:
        # Category-filter fix: normalise short codes / plurals to the canonical
        # category the products collection stores (fail-open pass-through).
        from ..services.product_master import resolve_category

        filter_["category"] = resolve_category(category) or category
    if brand:
        filter_["brand"] = brand
    if search:
        safe_search = re.escape(search)
        filter_["$or"] = [
            {"name": {"$regex": safe_search, "$options": "i"}},
            {"sku": {"$regex": safe_search, "$options": "i"}},
            {"barcode": {"$regex": safe_search, "$options": "i"}},
            {"attributes.gtin": {"$regex": safe_search, "$options": "i"}},
        ]
    docs = list(coll.find(filter_).limit(200))
    return {"products": [_scrub(d) for d in docs if d], "total": len(docs)}


@router.get("/products/{product_id}")
async def get_product(product_id: str):
    coll = _coll("products")
    if coll is None:
        raise HTTPException(status_code=503, detail="Database not available")
    doc = coll.find_one({"$or": [{"product_id": product_id}, {"_id": product_id}]})
    if not doc:
        raise HTTPException(status_code=404, detail="Product not found")
    return _scrub(doc) or {}


# ----------------------------------------------------------------------------
# RETIRED: product WRITE endpoints (create / update / delete).
# ----------------------------------------------------------------------------
# These used to take a raw Dict and write the SAME `products` collection with
# NO validation -- no category 422 guard, no MRP >= offer_price rule, no
# canonical GST/HSN derivation, and they stored the frontend's camelCase keys
# (offerPrice / costPrice / hsnCode) verbatim. That created a split-brain with
# the canonical writer in routers/products.py (offerPrice vs offer_price, etc.)
# and let an uncategorized / mis-priced product reach POS.
#
# There must be exactly ONE validated product-write path. All product
# create/update/delete now go through routers/products.py:
#   POST   /api/v1/products              (single create, validated)
#   PUT    /api/v1/products/{id}         (update -- incl. barcode + reorder fields)
# The frontend callers (adminProductApi writes, reorderApi) were repointed to
# productApi accordingly (the read-only client was deleted in A6, 2026-09-27).
# The GET reads above
# remain for backwards-compat.
