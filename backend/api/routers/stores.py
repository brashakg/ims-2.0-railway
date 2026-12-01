"""
IMS 2.0 - Stores Router
========================
Store management endpoints
"""

from api.utils.event_time import utc_now_iso

import logging
import re

from fastapi import APIRouter, HTTPException, Depends, Query
from pydantic import BaseModel, Field
from typing import Dict, List, Optional

from agents.nexus_providers import _as_shopify_gid

from .auth import get_current_user, require_roles

# The ONE definition of the staff-picker projection lives in the users router;
# this router's roster reuses it rather than maintaining a second field list
# (see the P0 note at get_store_users).
from .users import picker_user
from ..services.policy_registry import resolve_emi_annual_rate
from ..dependencies import (
    get_store_repository,
    get_user_repository,
    get_order_repository,
    get_db,
    validate_store_access,
)
from ..services import org_validation as ov
from database.repositories.order_repository import (
    INVOICE_CODE_RE,
    invoice_code_clash,
    invoice_fy_start,
    invoice_series_problem,
    store_invoice_code,
)
from ..services.stores_util import ONLINE_STORE_TYPE, is_online_store, physical_stores

logger = logging.getLogger(__name__)

router = APIRouter()

# Store outlet types. ONLINE is the storefront-fulfilment store type (WizOpt
# multi-storefront Phase 0): an ONLINE store (e.g. BV-ONLINE-01) is where an
# online storefront's orders are fulfilled from. Additive only -- existing HQ /
# RETAIL / WAREHOUSE stores are completely unaffected.
STORE_TYPES = ("HQ", "RETAIL", "WAREHOUSE", "ONLINE")
# Canonical product categories a store can stock/sell (constrains the free-text
# enabled_categories list). Mirrors the catalog category enum.
STORE_CATEGORIES = (
    "FRAME",
    "OPTICAL_LENS",
    "CONTACT_LENS",
    "COLORED_CONTACT_LENS",
    "READING_GLASSES",
    "SUNGLASS",
    "WATCH",
    "SMARTWATCH",
    "WALL_CLOCK",
    "HEARING_AID",
    "ACCESSORIES",
    "SERVICES",
)


# ============================================================================
# SCHEMAS
# ============================================================================


class StoreCreate(BaseModel):
    store_code: str = Field(..., min_length=2, max_length=10)
    store_name: str
    brand: str  # BETTER_VISION, WIZOPT
    entity_id: str  # REQUIRED -- every store belongs to a legal entity (PAN)
    address: str
    city: str
    state: str  # state name (display / back-compat)
    state_code: Optional[str] = None  # 2-digit GST code; used to derive GSTIN
    pincode: str
    phone: str
    email: Optional[str] = None
    whatsapp: Optional[str] = None
    # GSTIN is DERIVED from the entity by state; any supplied value is ignored.
    gstin: Optional[str] = None
    enabled_categories: List[str] = []
    # --- geo-fence (roles 4-7 must log in within radius of these coords) ---
    latitude: Optional[float] = Field(default=None, ge=-90, le=90)
    longitude: Optional[float] = Field(default=None, ge=-180, le=180)
    geofence_radius_m: Optional[int] = Field(default=500, ge=50, le=20000)
    # --- operational ---
    locality: Optional[str] = None
    landmark: Optional[str] = None
    store_type: Optional[str] = "RETAIL"
    region: Optional[str] = None
    opening_date: Optional[str] = None
    manager_user_id: Optional[str] = None
    working_hours: Optional[str] = None  # e.g. "10:00-20:00"
    weekly_off: Optional[str] = None  # e.g. "TUESDAY"
    upi_vpa: Optional[str] = None
    cost_center: Optional[str] = None
    # --- per-store invoice identity (overrides entity defaults slightly) ---
    invoice_prefix: Optional[str] = None
    # 5-char shop code in tax invoice numbers (BOK01/2627/00001); unset =
    # derived from store_code. Validated in _validate_invoice_code.
    invoice_code: Optional[str] = None
    invoice_header: Optional[str] = None
    invoice_footer: Optional[str] = None
    invoice_terms: Optional[str] = None
    # --- Shopify location (owner ruling 2026-09-06: every physical shop is a
    # Shopify location and IMS writes that shop's own on-hand there). The gid
    # `gid://shopify/Location/<n>`; bare digits are promoted; "" clears.
    # Refused on an ONLINE store (it holds no stock) and when another store
    # already carries the same gid (one shelf, one location). The name is
    # display only, copied from Shopify's locations read on save when the
    # push gates are live. Validated in _validate_store_payload -- the ONE
    # validator -- which scripts/migrate_store_locations.py also calls.
    shopify_location_id: Optional[str] = None
    shopify_location_name: Optional[str] = None


class StoreUpdate(BaseModel):
    store_name: Optional[str] = None
    brand: Optional[str] = None
    entity_id: Optional[str] = None
    address: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    state_code: Optional[str] = None
    pincode: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    whatsapp: Optional[str] = None
    enabled_categories: Optional[List[str]] = None
    latitude: Optional[float] = Field(default=None, ge=-90, le=90)
    longitude: Optional[float] = Field(default=None, ge=-180, le=180)
    geofence_radius_m: Optional[int] = Field(default=None, ge=50, le=20000)
    locality: Optional[str] = None
    landmark: Optional[str] = None
    store_type: Optional[str] = None
    region: Optional[str] = None
    opening_date: Optional[str] = None
    manager_user_id: Optional[str] = None
    working_hours: Optional[str] = None
    weekly_off: Optional[str] = None
    upi_vpa: Optional[str] = None
    cost_center: Optional[str] = None
    invoice_prefix: Optional[str] = None
    # 5-char shop code in tax invoice numbers (BOK01/2627/00001); unset =
    # derived from store_code. Validated in _validate_invoice_code.
    invoice_code: Optional[str] = None
    invoice_header: Optional[str] = None
    invoice_footer: Optional[str] = None
    invoice_terms: Optional[str] = None
    is_active: Optional[bool] = None
    # --- Shopify location (owner ruling 2026-09-06: every physical shop is a
    # Shopify location and IMS writes that shop's own on-hand there). The gid
    # `gid://shopify/Location/<n>`; bare digits are promoted; "" clears.
    # Refused on an ONLINE store (it holds no stock) and when another store
    # already carries the same gid (one shelf, one location). The name is
    # display only, copied from Shopify's locations read on save when the
    # push gates are live. Validated in _validate_store_payload -- the ONE
    # validator -- which scripts/migrate_store_locations.py also calls.
    shopify_location_id: Optional[str] = None
    shopify_location_name: Optional[str] = None


# ============================================================================
# HELPERS
# ============================================================================


def _get_db():
    try:
        from database.connection import get_db

        return get_db().db
    except Exception:
        return None


def _state_code_for(
    state_code: Optional[str], state_name: Optional[str]
) -> Optional[str]:
    """Best-effort 2-digit GST state code from an explicit code, abbreviation,
    or full state name (e.g. '20' / 'JH' / 'Jharkhand' -> '20')."""
    for candidate in (state_code, state_name):
        if candidate:
            code = ov.normalize_state_code(candidate)
            if code in ov.INDIAN_STATE_CODES:
                return code
    return None


def _derive_store_gstin(
    db, entity_id: Optional[str], state_code: Optional[str]
) -> Optional[str]:
    """The GSTIN stamped on a store at birth / on a company or state change:
    org_validation.shop_gstin for a shop of that company in that state -- the
    company's registration for the state, else None (the go-live checklist
    names the shop). The company's primary was the fallback, and it stamped a
    Maharashtra shop with the Jharkhand number."""
    if db is None or not entity_id:
        return None
    try:
        entity = db.get_collection("entities").find_one(
            {"entity_id": entity_id}, {"_id": 0, "gstins": 1}
        )
    except Exception:
        return None
    return ov.shop_gstin(entity, {"state_code": state_code})


_LOCATION_GID_RE = re.compile(r"^gid://shopify/Location/\d+$")


def _location_holder(db, gid: str) -> Optional[dict]:
    """The ACTIVE PHYSICAL store already carrying ``gid``, else None -- read
    through stores_util.physical_stores, the ONE reader the locations dropdown
    (GET /online-store/push/locations) joins against, so the validator and the
    dropdown can never disagree about who holds a location: an inactive or
    ONLINE doc holds nothing. That reader NORMALISES the gid (round-5 P3), so
    a doc carrying bare digits is held here exactly as the writer holds it --
    compared raw, it was mapped to the writer and free to this refusal, and two
    shops could claim one location (which the writer then wrote for NEITHER).
    No DB handle -> [] -> None."""
    return next(
        (s for s in physical_stores(db) if s.get("shopify_location_id") == gid), None
    )


def _validate_invoice_code(
    data: dict, *, db=None, store_id: Optional[str] = None, existing=None
) -> None:
    """The shop code in the store's tax invoice numbers (BOK01/2627/00001):
    ``invoice_code`` when set, else derived from the store code. A set code is
    NORMALISED in place ("" clears it back to the derived one) and must be 5
    capital letters/digits (400). On a create, or whenever the payload names
    an invoice_code, the code the store will carry (409):
      * must not be ANOTHER store's (invoice_code_clash);
      * must keep the shop on its ONE series this financial year -- no move off
        a code it already issued under, no code another store issued under
        (invoice_series_problem, the same question the mint asks).
    An unreadable stores/counters collection is a 503: fail closed."""
    declared = "invoice_code" in data
    if declared:
        code = str(data.get("invoice_code") or "").strip().upper()
        data["invoice_code"] = code or None
        if code and not INVOICE_CODE_RE.fullmatch(code):
            raise HTTPException(
                status_code=400,
                detail=(
                    "Invoice code must be 5 capital letters or digits, not "
                    "starting with 0 (e.g. BOK01)"
                ),
            )
    if db is None or not (declared or existing is None):
        return
    merged = {**(existing or {}), **data}
    merged["store_code"] = ov.normalize_store_code(merged.get("store_code")) or None
    owner = (existing or {}).get("store_id") or store_id or merged["store_code"]
    merged["store_id"] = owner
    code = store_invoice_code(merged)
    try:
        docs = list(
            db.get_collection("stores").find(
                {}, {"_id": 0, "store_id": 1, "store_code": 1, "invoice_code": 1}
            )
        )
        # code None (no derivable code): any series the shop owns this FY is
        # one it would be moving off, so ask with a key no series has.
        series = invoice_series_problem(
            db.get_collection("counters"), code or "", owner, invoice_fy_start()
        )
    except Exception as exc:  # noqa: BLE001 - fail closed
        raise HTTPException(
            status_code=503, detail="Could not check the invoice code -- try again"
        ) from exc
    if series:
        raise HTTPException(status_code=409, detail=series[0].upper() + series[1:])
    other = code and invoice_code_clash(
        code, (store_id, owner, merged["store_code"]), docs
    )
    if other:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Invoice code {code} is already store {other}'s -- "
                "set a different invoice code"
            ),
        )


# D73: the fields the store form marks required. A NEW store must carry each
# (blank or whitespace-only is refused, 422 naming the field). An EDIT of an
# older store that already has blanks is accepted; it only may not blank a
# field that currently holds a value.
_REQUIRED_STORE_FIELDS = {
    "store_name": "Store name",
    "state": "State",
    "city": "City",
    "pincode": "PIN code",
    "phone": "Phone",
    "address": "Address",
}


def _blank(v) -> bool:
    return not str(v or "").strip()


def _require_store_fields(data: dict, existing: Optional[dict]) -> None:
    for key, label in _REQUIRED_STORE_FIELDS.items():
        if existing is not None and key not in data:
            continue
        if _blank(data.get(key)) and (existing is None or not _blank(existing.get(key))):
            raise HTTPException(status_code=422, detail=f"{label} is required")


def _validate_store_payload(
    data: dict,
    *,
    db=None,
    store_id: Optional[str] = None,
    existing: Optional[dict] = None,
) -> Optional[str]:
    """Block (HTTP 400) on malformed store fields. Validates only present keys.
    Returns the OLD Shopify location gid the caller must RELEASE before saving
    (see below), else None.

    ``shopify_location_id`` (when present) is NORMALISED in place -- bare
    digits become ``gid://shopify/Location/<n>`` -- and refused with 400 when
    malformed. Clearing ("") also clears the display name. Then, on the gid
    the doc will carry AFTER this write (the payload's, else ``existing``'s):
    400 when the store is ONLINE (``store_type`` in the payload or on
    ``existing``, or a known online id) -- so flipping a mapped shop to ONLINE
    is refused until the mapping is cleared; 409 when an ACTIVE PHYSICAL store
    already carries it (``_location_holder``), checked whenever the doc enters
    the physical list with a gid: a gid in the payload, or ``is_active: True``.
    ``store_id`` is the doc's own id on an update (create passes none and the
    known-id check falls back to ``store_code``).

    CHANGING or CLEARING a gid the doc already carries is NOT refused any more
    -- it is RELEASED. The per-store writer only touches locations the store
    list maps, so the old location would otherwise keep showing that shop's
    units on Shopify forever; refusing the save was the wrong remedy, because
    on a fresh setup the FIRST wrong pick from a dropdown of four
    similarly-named locations then became permanent the moment the shop
    received one GRN unit of a listed product ("transfer the units out first"
    is not a thing an optical shop can do). This returns the OLD gid on EVERY
    change or clear so the async caller can run it through THE writer
    (``shopify_push.release_store_location``) and only then save -- that door
    zeroes the old location when (and only when) the shop holds listed units
    there, and ALWAYS re-arms the per-store baseline, which is keyed by store
    and therefore blind to a remap.
    """
    release_old: Optional[str] = None
    _require_store_fields(data, existing)
    if data.get("pincode") and not ov.validate_pincode(data["pincode"]):
        raise HTTPException(status_code=400, detail="Invalid PIN code (6 digits)")
    if data.get("phone") and not ov.validate_phone(data["phone"]):
        raise HTTPException(status_code=400, detail="Invalid phone number")
    if data.get("whatsapp") and not ov.validate_phone(data["whatsapp"]):
        raise HTTPException(status_code=400, detail="Invalid WhatsApp number")
    sc = data.get("state_code")
    if sc and sc not in ov.INDIAN_STATE_CODES:
        raise HTTPException(status_code=400, detail=f"Unknown state code: {sc}")
    st = data.get("store_type")
    if st and st not in STORE_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid store_type. Allowed: {', '.join(STORE_TYPES)}",
        )
    bad = [
        c for c in (data.get("enabled_categories") or []) if c not in STORE_CATEGORIES
    ]
    if bad:
        raise HTTPException(
            status_code=400, detail=f"Unknown categories: {', '.join(bad)}"
        )
    _validate_invoice_code(data, db=db, store_id=store_id, existing=existing)
    declared = "shopify_location_id" in data
    if declared:
        gid = _as_shopify_gid(data.get("shopify_location_id"), "Location")
        if gid and not _LOCATION_GID_RE.match(gid):
            raise HTTPException(
                status_code=400,
                detail=(
                    "shopify_location_id must be gid://shopify/Location/<n> "
                    "or the bare location number"
                ),
            )
        data["shopify_location_id"] = gid
        if not gid:
            data["shopify_location_name"] = None
        old = _as_shopify_gid((existing or {}).get("shopify_location_id"), "Location")
        if old and gid != old and db is not None:
            # EVERY change and EVERY clear, whatever the shelf holds (round-5
            # P1/P2). The last-sent baseline is keyed by STORE, not by
            # location, so a remap is invisible to the diff and the NEW
            # location would never be written at all. Gated on "does this shop
            # hold listed units", a correction of a shop holding nothing was a
            # fully green NOOP over a location Shopify keeps selling from.
            # What the shelf holds decides only whether the OLD location is
            # ZEROED, and release_store_location -- the ONE reader of that
            # shelf, STRICT -- decides that there.
            release_old = old
    # The gid the doc carries AFTER this write, whichever side of the rule the
    # payload touches (a new gid, a store_type flip, a reactivation).
    gid = (
        data["shopify_location_id"]
        if declared
        else str((existing or {}).get("shopify_location_id") or "")
    )
    if not gid:
        return release_old
    sid = store_id or data.get("store_code")
    if declared or "store_type" in data:
        declared_type = str(
            data.get("store_type") or (existing or {}).get("store_type") or ""
        ).strip().upper()
        if declared_type == ONLINE_STORE_TYPE or is_online_store(db, sid):
            raise HTTPException(
                status_code=400,
                detail=(
                    "Online stores hold no stock and take no Shopify location "
                    "(clear the Shopify location first)"
                ),
            )
    if declared or data.get("is_active") is True:
        holder = _location_holder(db, gid)
        if holder and holder.get("store_id") != sid:
            raise HTTPException(
                status_code=409,
                detail=(
                    "That Shopify location is already mapped to store "
                    f"{holder.get('store_code') or holder.get('store_id')}"
                ),
            )
    return release_old


async def _shopify_location_name(db, gid: str) -> Optional[str]:
    """The display name Shopify holds for ``gid``, from the ONE locations read
    (shopify_push.list_locations -- DARK gates return [] with zero network).
    None when dark, unknown or on any error: the name is display only."""
    try:
        from ..services import shopify_push

        read = await shopify_push.list_locations(db)
        for row in read.get("locations") or []:
            if row.get("id") == gid:
                return row.get("name") or None
    except Exception:  # noqa: BLE001 -- display only, never blocks a save
        return None
    return None


_STOCK_UNREADABLE = (
    "Cannot read this shop's stock right now, so nothing was changed. "
    "Try again in a moment."
)


def _stock_unreadable(exc: Exception) -> HTTPException:
    """STRICT. The stock read behind the location and deactivation rules used
    to be wrapped in ``except: pass`` -> None, which every caller reads as
    "the shop holds nothing" -- the ONE door that lets a remap through while
    the old Shopify location keeps advertising units nothing will ever zero
    again. services/stores_util.py propagates a Mongo error for exactly this
    reason ("an unknown store list must never silently read as no shops"); an
    unknown SHELF must not read as an empty one either."""
    logger.warning("[STORES] stock read failed (STRICT -> refuse): %s", exc)
    return HTTPException(status_code=503, detail=_STOCK_UNREADABLE)


def _on_hand_count(db, extra: dict) -> int:
    """On-hand units matching ``extra``. "On hand" is
    ``item_events.on_hand_match()`` -- the SAME question the writer and eleven
    other readers ask. It used to be hand-typed here as ``{"status": {"$nin":
    ["SOLD", "RETURNED", "SCRAPPED"]}}`` over a legacy ``stock`` collection
    that was never provisioned: two of those tokens are not even StockState
    members, and a second spelling of on-hand is how the same unit comes to be
    here for one reader and gone for the next."""
    if db is None:
        return 0
    from ..services.item_events import on_hand_match

    try:
        coll = db.get_collection("stock_units")
        if coll is None:
            return 0
        return int(coll.count_documents({**extra, **on_hand_match()}))
    except Exception as exc:  # noqa: BLE001 -- re-raised as 503, never swallowed
        raise _stock_unreadable(exc) from exc


def _store_on_hand_units(db, store_id: str) -> Optional[str]:
    """Human description of the stock a store still holds ("3 on-hand stock
    unit(s)"), else None -- the "units must leave first" rule behind
    DEACTIVATION. Raises 503 when the shelf cannot be read."""
    n = _on_hand_count(db, {"store_id": store_id})
    return f"{n} on-hand stock unit(s)" if n else None


async def _release_location_or_refuse(db, store_id: str, location_gid) -> None:
    """THE door behind every way a shop stops owning a Shopify location: a
    remap, a clear, a DEACTIVATION and a soft DELETE. Zero the units that
    location is advertising, re-arm the baseline, and refuse the save if that
    could not be done.

    Deactivation and delete were outside it (round-6 oversell P3) -- they ran
    the dependents guard and saved. The dependents guard measures the SHELF,
    and the shelf is not what Shopify is showing: three units sold with the
    fail-soft write-back never landing left the shelf empty, the guard happy,
    and 3 on the website. The save then dropped the shop out of
    ``physical_stores``, so its gid left the store map and ``_mapped`` never
    targeted that location again: the units stayed on sale indefinitely."""
    if db is None or not location_gid:
        return
    from ..services import shopify_push as _push

    released = await _push.release_store_location(db, store_id, location_gid)
    if released.get("ok"):
        return
    if released.get("code") == _push.STOCK_ONHAND_UNKNOWN:
        # STRICT: an unknown shelf is never "holds nothing".
        raise _stock_unreadable(
            RuntimeError(released.get("error") or "listed stock unreadable")
        )
    if released.get("code") == _push.STOCK_BASELINE_NOT_RESET:
        # 503, not 400: nothing about the request is wrong and there is nothing
        # for the owner to correct -- the whole door is idempotent, so a retry
        # re-sends the zeroing and re-arms the record.
        logger.warning("[STORES] baseline not re-armed (STRICT -> refuse): %s", released.get("error"))
        raise HTTPException(
            status_code=503,
            detail=(
                "The website numbers came down, but this shop's last-sent record "
                "could not be reset, so nothing was changed. Try again in a moment."
            ),
        )
    raise HTTPException(
        status_code=400,
        detail=(
            "Could not zero this shop's units at its Shopify location, so nothing "
            "was changed (they would keep showing on the website): "
            f"{released.get('error') or 'Shopify refused the write'}"
        ),
    )


def _store_active_dependents(db, store_id: str) -> Optional[str]:
    """Human description if a store still has stock / open orders / staff, so
    deactivation can be blocked. Every half is STRICT: an unreadable shelf,
    order book or staff list raises 503, never "has none" (#1434 round 2 --
    the orders and staff halves used to swallow the error and allow the
    deactivation)."""
    if db is None:
        return None
    held = _store_on_hand_units(db, store_id)
    if held:
        return held
    try:
        n = db.get_collection("orders").count_documents(
            {
                "store_id": store_id,
                "status": {"$nin": ["DELIVERED", "CANCELLED", "COMPLETED", "REFUNDED"]},
            }
        )
    except Exception as e:
        logger.error("store dependents: orders read failed: %s", e)
        raise HTTPException(status_code=503, detail="Store dependents unavailable")
    if n:
        return f"{n} open order(s)"
    try:
        n = db.get_collection("users").count_documents(
            {
                "is_active": {"$ne": False},
                "$or": [{"store_ids": store_id}, {"home_store_id": store_id}],
            }
        )
    except Exception as e:
        logger.error("store dependents: staff read failed: %s", e)
        raise HTTPException(status_code=503, detail="Store dependents unavailable")
    if n:
        return f"{n} assigned staff member(s)"
    return None


def _read_store(repo, store_id: str) -> Dict:
    """THE store detail read for every door (GET / PUT / DELETE / categories).
    No repository or a failed read is 503 -- never "Store not found" (a fail-soft
    find_by_id turned an outage into a false 404) and never a stub store."""
    if repo is None:
        raise HTTPException(status_code=503, detail="Store unavailable")
    try:
        store = repo.read_or_raise(store_id)
    except Exception as e:
        logger.error("store read failed for %s: %s", store_id, e)
        raise HTTPException(status_code=503, detail="Store unavailable")
    if store is None:
        raise HTTPException(status_code=404, detail="Store not found")
    return store


def _write_store(repo, store_id: str, data: Dict) -> None:
    """THE store field write for PUT and DELETE. Success only when the database
    confirms it matched the row; a failed or unacknowledged write is 503 (the
    caller re-reads before retrying -- the write is idempotent, so a retry of
    a write whose reply was lost lands the same values)."""
    try:
        matched = repo.update_if(store_id, {}, data)
    except Exception as e:
        logger.error("store write failed for %s: %s", store_id, e)
        raise HTTPException(
            status_code=503, detail="Store change not confirmed (database unavailable); reload the store before retrying"
        )
    if not matched:
        raise HTTPException(status_code=404, detail="Store not found")


# ============================================================================
# ENDPOINTS
# ============================================================================


@router.get("/summary")
async def get_store_summary(current_user: dict = Depends(get_current_user)):
    """Get summary of all stores by brand"""
    repo = get_store_repository()

    if repo is not None:
        summary = repo.get_store_summary()
        return {"summary": summary}

    return {"summary": {}}


def _count(db, collection: str, query: dict) -> int:
    """Mock-safe count_documents; 0 on any error / missing collection."""
    try:
        coll = db.get_collection(collection)
        if coll is None:
            return 0
        return coll.count_documents(query)
    except Exception:
        return 0


@router.get("/go-live-checklist")
async def go_live_checklist(current_user: dict = Depends(require_roles("ADMIN"))):
    """Go-live readiness checklist. Aggregates the real prerequisites for the
    first live sale into one payload so the owner sees what's done vs still
    missing, each with a 'do this next' route. Read-only; never mutates.

    Checks (each: key, label, status PASS/WARN/FAIL, count, hint, route):
      * stores      — at least one active store exists (GST invoice + geo-fence
                      login both need a store on file).
      * store_gstin — every active store has a GSTIN (B2B/GST invoice needs it).
      * staff       — at least one active non-admin login exists to run a till.
      * products    — catalog has active products to sell.
      * tax_codes   — products carry an HSN + GST rate (deep check is the
                      tax-code audit report; here we just flag blanks).
      * invoice     — invoice numbering settings are configured.
    A FAIL is a hard blocker; WARN is 'should fix'; PASS is ready.
    """
    db = get_db()
    checks = []

    def add(key, label, status, count, hint, route):
        checks.append(
            {
                "key": key,
                "label": label,
                "status": status,
                "count": count,
                "hint": hint,
                "route": route,
            }
        )

    if db is None or not getattr(db, "is_connected", True):
        # No DB reachable — report unknown rather than a false green.
        return {
            "ready": False,
            "checks": [
                {
                    "key": "database",
                    "label": "Database connection",
                    "status": "FAIL",
                    "count": 0,
                    "hint": "Backend can't reach the database. Check the server.",
                    "route": None,
                }
            ],
            "summary": {"pass": 0, "warn": 0, "fail": 1, "total": 1},
        }

    # 1. Active stores
    active_stores = _count(db, "stores", {"is_active": {"$ne": False}})
    add(
        "stores",
        "Stores set up",
        "PASS" if active_stores > 0 else "FAIL",
        active_stores,
        (
            "Add at least one store — GST invoices and staff geo-fenced login both "
            "need a store on file."
            if active_stores == 0
            else f"{active_stores} active store(s)."
        ),
        "/organization",
    )

    # 2. Stores missing a GSTIN
    stores_no_gstin = _count(
        db,
        "stores",
        {
            "is_active": {"$ne": False},
            "$or": [{"gstin": {"$in": [None, ""]}}, {"gstin": {"$exists": False}}],
        },
    )
    if active_stores > 0:
        add(
            "store_gstin",
            "Store GSTIN on file",
            "PASS" if stores_no_gstin == 0 else "WARN",
            stores_no_gstin,
            (
                "Every store has a GSTIN."
                if stores_no_gstin == 0
                else f"{stores_no_gstin} store(s) have no GSTIN — required on a GST tax invoice."
            ),
            "/organization",
        )

    # 2b. A shop whose record disagrees with its registration. The GSTIN
    # decides the state (owner, 2026-09-30): every bill, return, transfer and
    # purchase order reads org_validation.shop_gstin, so a shop whose declared
    # state or stamped number says otherwise is named here to be fixed at the
    # source -- never silently used either way.
    if active_stores > 0:
        try:
            resolved = ov.shop_gstins(db)
            off = []
            for st in db.get_collection("stores").find(
                {"is_active": {"$ne": False}},
                {"_id": 0, "store_id": 1, "gstin": 1, "state_code": 1, "state": 1},
            ):
                sid = st.get("store_id")
                g = resolved.get(sid, "")
                own = str(st.get("gstin") or "").strip().upper()
                declared = ov.resolve_state_code(st.get("state_code"), st.get("state"))
                if not g:
                    off.append(f"{sid}: no GST number of its company for its state")
                elif own and own != g:
                    off.append(f"{sid}: its GSTIN {own} is not its company's")
                elif declared and declared != g[:2]:
                    off.append(
                        f"{sid}: declared {ov.state_name(declared)}, but its GSTIN "
                        f"{g} is {ov.state_name(g[:2]) or g[:2]}"
                    )
            add(
                "store_gst_state",
                "Store GSTIN matches its state",
                "PASS" if not off else "WARN",
                len(off),
                (
                    "Every store's GSTIN is its company's registration for its state."
                    if not off
                    else "Bills, returns and orders follow each store's GSTIN, not its "
                    "declared state -- fix these records: " + "; ".join(off[:5])
                ),
                "/organization",
            )
        except Exception:
            add(
                "store_gst_state",
                "Store GSTIN matches its state",
                "WARN",
                0,
                "Could not read the stores and companies to check this.",
                "/organization",
            )

    # 3. Staff logins (active, non-superadmin/admin — someone to run a till)
    staff = _count(
        db,
        "users",
        {"is_active": {"$ne": False}, "roles": {"$nin": ["SUPERADMIN", "ADMIN"]}},
    )
    add(
        "staff",
        "Staff logins created",
        "PASS" if staff > 0 else "WARN",
        staff,
        (
            "Create store staff logins (cashier / optometrist / manager) so they can "
            "sign in and bill."
            if staff == 0
            else f"{staff} staff login(s)."
        ),
        "/settings?tab=users",
    )

    # 4. Active products
    products = _count(db, "products", {"is_active": {"$ne": False}})
    add(
        "products",
        "Products loaded",
        "PASS" if products > 0 else "FAIL",
        products,
        (
            "Load your catalog — there's nothing to sell yet."
            if products == 0
            else f"{products} active product(s)."
        ),
        "/catalog/add",
    )

    # 5. Products missing a tax code (blank HSN or no GST rate)
    if products > 0:
        bad_tax = _count(
            db,
            "products",
            {
                "is_active": {"$ne": False},
                "$or": [
                    {"hsn_code": {"$in": [None, ""]}},
                    {"hsn_code": {"$exists": False}},
                    {"gst_rate": {"$in": [None]}},
                    {"gst_rate": {"$exists": False}},
                ],
            },
        )
        add(
            "tax_codes",
            "Product tax codes set",
            "PASS" if bad_tax == 0 else "WARN",
            bad_tax,
            (
                "All products have an HSN + GST rate. Run the Tax-Code Audit to "
                "confirm they're correct."
                if bad_tax == 0
                else f"{bad_tax} product(s) have a blank HSN or GST rate — fix before billing."
            ),
            "/reports?tab=inventory",
        )

    # 6. Invoice numbering configured
    has_invoice = _count(db, "invoice_settings", {}) > 0
    add(
        "invoice",
        "Invoice numbering configured",
        "PASS" if has_invoice else "WARN",
        1 if has_invoice else 0,
        (
            "Invoice prefix + starting number are set."
            if has_invoice
            else "Set your invoice prefix and starting number before the first bill."
        ),
        "/settings?tab=tax-invoice",
    )

    n_pass = sum(1 for c in checks if c["status"] == "PASS")
    n_warn = sum(1 for c in checks if c["status"] == "WARN")
    n_fail = sum(1 for c in checks if c["status"] == "FAIL")
    return {
        "ready": n_fail == 0,
        "checks": checks,
        "summary": {
            "pass": n_pass,
            "warn": n_warn,
            "fail": n_fail,
            "total": len(checks),
        },
    }


@router.get("")
async def list_stores(
    brand: Optional[str] = Query(None),
    city: Optional[str] = Query(None),
    active_only: bool = Query(True),
    current_user: dict = Depends(get_current_user),
):
    """List stores with optional filtering"""
    repo = get_store_repository()

    if repo is not None:
        filter_dict = {}
        if brand:
            filter_dict["brand"] = brand
        if city:
            filter_dict["city"] = city

        # APP-01 (#1434 round 1): a failed READ is not an empty install either.
        # strict=True makes the repository raise instead of answering [].
        try:
            if active_only:
                stores = repo.find_active(filter_dict if filter_dict else None, strict=True)
            else:
                stores = repo.find_many(
                    filter_dict, sort=[("brand", 1), ("store_name", 1)], strict=True
                )
        except Exception as e:
            logger.error("list_stores read failed: %s", e)
            raise HTTPException(status_code=503, detail="Store list unavailable")

        return {"stores": stores, "total": len(stores)}

    # APP-01: an unreachable database is NOT "this install has no stores" --
    # an empty list here would offer the owner first-store setup during an
    # outage. Say the list is unavailable so the picker shows Retry.
    raise HTTPException(status_code=503, detail="Store list unavailable")


@router.post("", status_code=201)
async def create_store(
    store: StoreCreate, current_user: dict = Depends(get_current_user)
):
    """Create a new store (SUPERADMIN/ADMIN only)"""
    # RBAC: Only admins can create stores
    if not any(
        role in current_user.get("roles", []) for role in ["SUPERADMIN", "ADMIN"]
    ):
        raise HTTPException(status_code=403, detail="Only admins can create stores")

    repo = get_store_repository()
    db = _get_db()

    # A store must belong to a known legal entity (so its GSTIN + payroll
    # filings always resolve). Verified when the DB is available.
    entity = None
    if db is not None:
        try:
            entity = db.get_collection("entities").find_one(
                {"entity_id": store.entity_id}
            )
        except Exception as e:
            # A failed read is not "unknown entity".
            logger.error("create_store entity read failed: %s", e)
            raise HTTPException(status_code=503, detail="Store setup unavailable")
        if entity is None:
            raise HTTPException(
                status_code=400,
                detail="entity_id does not match a known legal entity",
            )

    store_data = store.model_dump()
    _validate_store_payload(store_data, db=db)

    # The store CODE is the store's identity. Every consumer -- users[].store_ids,
    # store-scope checks, the topbar store pill, order/invoice store context --
    # keys off store_id, and the whole app was built assuming store_id IS the
    # human code (BV-BOK-01, ...). So we make store_id == the validated, uppercased
    # store_code rather than letting the repo mint a random uuid (which leaked into
    # the UI and broke assignment-by-code). Reject a malformed code up front.
    code = ov.normalize_store_code(store.store_code)
    if not ov.validate_store_code(code):
        raise HTTPException(
            status_code=400,
            detail=(
                "Invalid store code. Use a short human code like 'BV-BOK-01' "
                "(2-10 chars, letters/digits/hyphens, starting with a letter)."
            ),
        )

    if repo is not None:
        # store_code is now the unique identifier -- reject a duplicate (409).
        # Check both store_code (legacy) and store_id (== code going forward) so a
        # collision can't slip in either way.
        if repo.find_by_code(code) or repo.find_by_id(code):
            raise HTTPException(
                status_code=409, detail=f"Store code '{code}' already exists"
            )

        state_code = _state_code_for(store.state_code, store.state)
        derived_gstin = _derive_store_gstin(db, store.entity_id, state_code)

        if store_data.get("shopify_location_id"):
            store_data["shopify_location_name"] = (
                await _shopify_location_name(db, store_data["shopify_location_id"])
                or store_data.get("shopify_location_name")
            )

        # Persist every supplied field, then stamp derived / server values.
        store_data.update(
            {
                "store_code": code,
                # store_id == store_code (NOT a uuid). Set explicitly so the repo
                # does not auto-generate a uuid in BaseRepository.create().
                "store_id": code,
                "state_code": state_code,
                "gstin": derived_gstin,  # single source of truth = entity
                "is_active": True,
                "is_hq": (store.store_type == "HQ"),
                "created_by": current_user.get("user_id"),
            }
        )

        try:
            created = repo.create(store_data, raise_on_duplicate=True)
        except Exception as e:
            if e.__class__.__name__ != "DuplicateKeyError":
                raise
            # Two creates of one code at once: the loser gets the same 409 as
            # a later duplicate, never a 500 for a store that exists.
            raise HTTPException(
                status_code=409, detail=f"Store code '{code}' already exists"
            )
        if created:
            return {
                "store_id": created["store_id"],
                "store_code": created["store_code"],
                "gstin": derived_gstin,
                "message": "Store created",
            }

        raise HTTPException(status_code=500, detail="Failed to create store")

    # No repo (DB unreachable): nothing was stored, so never answer "created".
    raise HTTPException(status_code=503, detail="Store setup unavailable")


@router.get("/{store_id}")
async def get_store(store_id: str, current_user: dict = Depends(get_current_user)):
    """Get store by ID"""
    # Store-scope: a non-HQ user may only read a store they're assigned to.
    validate_store_access(store_id, current_user)
    store = _read_store(get_store_repository(), store_id)
    # RESOLVED EMI RATE, on the one store read every POS role already
    # has (this route is AUTHENTICATED + store-scoped). The policies
    # endpoint is deliberately NOT open to SALES_CASHIER/SALES_STAFF,
    # and widening it would hand cashiers every policy value in the
    # system just to fetch one number. Delivering the single resolved
    # figure here keeps least-privilege AND closes the quote-vs-charge
    # gap: the same shared resolver computes what the order will
    # actually charge (orders.py imports it too).
    store["emi_annual_rate_percent"] = resolve_emi_annual_rate(store_id)
    return store


@router.get("/{store_id}/stats")
async def get_store_stats(
    store_id: str, current_user: dict = Depends(get_current_user)
):
    """Quick store KPIs — order count + revenue + staff count. The
    frontend's storeApi.getStoreStats was 404'ing (no such route).
    Two-segment path, so it isn't shadowed by GET /{store_id}."""
    validate_store_access(store_id, current_user)  # cross-store read guard
    order_repo = get_order_repository()
    user_repo = get_user_repository()
    stats = {
        "store_id": store_id,
        "total_orders": 0,
        "total_revenue": 0.0,
        "staff_count": 0,
    }
    try:
        if order_repo is not None:
            orders = order_repo.find_many({"store_id": store_id}, limit=0) or []
            stats["total_orders"] = len(orders)
            stats["total_revenue"] = round(
                sum(float(o.get("grand_total") or 0) for o in orders), 2
            )
    except Exception:
        pass
    try:
        if user_repo is not None:
            # Users whose store access includes this store
            staff = user_repo.find_many({"store_ids": store_id}) or []
            stats["staff_count"] = len(staff)
    except Exception:
        pass
    return stats


@router.get("/{store_id}/users")
async def get_store_users(
    store_id: str,
    roles: Optional[str] = Query(
        None,
        description=(
            "Optional CSV of role names to filter to "
            "(e.g. 'SALES_CASHIER,SALES_STAFF,STORE_MANAGER,OPTICIAN'). "
            "Case-insensitive, whitespace tolerant."
        ),
    ),
    active_only: bool = Query(
        True,
        description="If true (default), excludes users with is_active=false.",
    ),
    current_user: dict = Depends(get_current_user),
):
    """List users **explicitly assigned** to this store.

    Match criteria: ``store_ids`` contains store_id, OR ``home_store_id`` equals
    store_id. We deliberately do NOT match ``active_store_id`` -- that was a
    bug where a logged-in SUPERADMIN/ADMIN (or any cross-store role) viewing
    this store would appear here even though they are not assigned to it, and
    show up in the POS salesperson picker. ``active_store_id`` reflects the
    user's currently-selected store context, not a permanent assignment.

    Defaults to active users only. Pass ``active_only=false`` for admin
    deactivated-staff views. Pass ``roles=...`` to narrow to specific role(s);
    the POS salesperson picker passes the sales-attributable role set so it
    never shows accountants/optometrists/superadmins.
    """
    validate_store_access(store_id, current_user)  # cross-store read guard (staff PII)
    user_repo = get_user_repository()
    if user_repo is None:
        return {"users": [], "total": 0}

    query: dict = {
        "$or": [
            {"store_ids": store_id},
            {"home_store_id": store_id},
        ]
    }
    if active_only:
        # Treat a missing is_active flag as "active" (legacy docs); explicit
        # False excludes.
        query["is_active"] = {"$ne": False}
    if roles:
        role_list = [r.strip().upper() for r in roles.split(",") if r.strip()]
        if role_list:
            query["roles"] = {"$in": role_list}

    users = user_repo.find_many(query) or []
    # P0 fix (security panel, PR #967). The guard above bounds the STORE, never
    # the ROLE, so ANY authenticated colleague assigned to this store -- a
    # SALES_CASHIER -- may read this roster, and it is live traffic on every
    # shift (POSLayout.tsx:1491 salesperson picker, NewTaskModal.tsx:143,
    # WalkoutIntakeModal.tsx:121). It used to return the raw user document minus
    # two password fields, which handed every caller each colleague's
    # approval_pin_hash (bcrypt of the 4-6 digit maker-checker PIN) plus their
    # aadhaar_no / pan_no / uan_no / pf_no / esic_no.
    #
    # This is now an ALLOW-LIST projection (users.picker_user), not a pop-list.
    # A deny-list makes "exposed" the default for every field added to the user
    # document later -- which is exactly how the PIN hash got here -- and it was
    # still shipping must_change_password (who is on the admin-issued temporary
    # password) and discount_cap / permissions / module_access (whose override
    # authority is worth social-engineering). One shared definition lives in the
    # users router so the two routers cannot drift apart again.
    safe = [picker_user(u) for u in users]
    return {"users": safe, "total": len(safe)}


@router.put("/{store_id}")
async def update_store(
    store_id: str, store: StoreUpdate, current_user: dict = Depends(get_current_user)
):
    """Update store details"""
    # SYSTEM_INTENT section 11: store configuration is HQ-only. This was open to
    # any authenticated user, letting a cashier rewrite/disable any store's
    # geo-fence. Restrict writes to Admin/Superadmin.
    if not any(r in current_user.get("roles", []) for r in ("SUPERADMIN", "ADMIN")):
        raise HTTPException(
            status_code=403,
            detail="Store configuration is restricted to HQ (Admin/Superadmin)",
        )
    repo = get_store_repository()
    existing = _read_store(repo, store_id)
    update_data = store.model_dump(exclude_unset=True)
    db = _get_db()
    release_old = _validate_store_payload(
        update_data, db=db, store_id=store_id, existing=existing
    )
    if release_old:
        # The shop is moving off a Shopify location. THE writer zeroes the
        # units that location advertises (once the gid is gone from the
        # store list nothing ever writes it again) and re-arms the
        # per-store baseline so the NEW location is written on the next
        # pass. The save only happens if that succeeded, so a failure
        # leaves the mapping as it was instead of stranding numbers on an
        # orphaned location -- or saving a gid the diff will never send.
        await _release_location_or_refuse(db, store_id, release_old)
    if update_data.get("shopify_location_id"):
        update_data["shopify_location_name"] = (
            await _shopify_location_name(db, update_data["shopify_location_id"])
            or update_data.get("shopify_location_name")
        )

    # Integrity: block deactivation while the store still holds stock, has
    # open orders, or has staff assigned to it.
    if update_data.get("is_active") is False:
        dep = _store_active_dependents(db, store_id)
        if dep:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Cannot deactivate store: it still has {dep}. "
                    "Clear/transfer those first."
                ),
            )
        # Going inactive drops the shop out of physical_stores, so its
        # Shopify location leaves the store map and nothing writes it
        # again. Release it first -- the gid the doc will carry AFTER this
        # write, so a remap+deactivate in one PUT releases both.
        await _release_location_or_refuse(
            db,
            store_id,
            update_data.get("shopify_location_id")
            if "shopify_location_id" in update_data
            else existing.get("shopify_location_id"),
        )

    # Re-derive the store GSTIN whenever its entity or state changes, so the
    # store always bills under the correct registration.
    if any(k in update_data for k in ("entity_id", "state", "state_code")):
        entity_id = update_data.get("entity_id") or existing.get("entity_id")
        state_code = _state_code_for(
            update_data.get("state_code") or existing.get("state_code"),
            update_data.get("state") or existing.get("state"),
        )
        update_data["state_code"] = state_code
        update_data["gstin"] = _derive_store_gstin(db, entity_id, state_code)

    update_data["updated_by"] = current_user.get("user_id")

    _write_store(repo, store_id, update_data)
    return {"store_id": store_id, "message": "Store updated"}


@router.delete("/{store_id}")
async def delete_store(store_id: str, current_user: dict = Depends(get_current_user)):
    """Soft-delete a store (is_active=False). Frontend adminStoreApi.deleteStore
    was 404'ing. Hard delete is intentionally not exposed — stores carry
    historical orders/inventory that must remain referenceable."""
    roles = current_user.get("roles") or []
    if not any(r in {"SUPERADMIN", "ADMIN"} for r in roles):
        raise HTTPException(status_code=403, detail="SUPERADMIN/ADMIN required")
    repo = get_store_repository()
    existing = _read_store(repo, store_id)
    db = _get_db()
    dep = _store_active_dependents(db, store_id)
    if dep:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Cannot deactivate store: it still has {dep}. "
                "Clear/transfer those first."
            ),
        )
    # Same door as the PUT: a soft delete also takes the shop out of
    # physical_stores, so whatever its location is advertising must come down
    # first or it stays on sale for ever.
    await _release_location_or_refuse(db, store_id, existing.get("shopify_location_id"))
    _write_store(
        repo,
        store_id,
        {
            "is_active": False,
            "deactivated_at": utc_now_iso(),
            "deactivated_by": current_user.get("user_id"),
        },
    )
    return {"store_id": store_id, "message": "Store deactivated"}


@router.post("/{store_id}/categories/{category}")
async def enable_category(
    store_id: str, category: str, current_user: dict = Depends(get_current_user)
):
    """Enable a category for the store"""
    # SYSTEM_INTENT section 11: store configuration is HQ-only (Admin/Superadmin).
    if not any(r in current_user.get("roles", []) for r in ("SUPERADMIN", "ADMIN")):
        raise HTTPException(
            status_code=403,
            detail="Store configuration is restricted to HQ (Admin/Superadmin)",
        )
    repo = get_store_repository()
    _read_store(repo, store_id)
    if repo.enable_category(store_id, category):
        return {"message": f"Category {category} enabled"}
    raise HTTPException(status_code=503, detail="Category change not saved")


@router.delete("/{store_id}/categories/{category}")
async def disable_category(
    store_id: str, category: str, current_user: dict = Depends(get_current_user)
):
    """Disable a category for the store"""
    # SYSTEM_INTENT section 11: store configuration is HQ-only (Admin/Superadmin).
    if not any(r in current_user.get("roles", []) for r in ("SUPERADMIN", "ADMIN")):
        raise HTTPException(
            status_code=403,
            detail="Store configuration is restricted to HQ (Admin/Superadmin)",
        )
    repo = get_store_repository()
    _read_store(repo, store_id)
    if repo.disable_category(store_id, category):
        return {"message": f"Category {category} disabled"}
    raise HTTPException(status_code=503, detail="Category change not saved")
