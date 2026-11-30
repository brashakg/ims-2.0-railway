"""
IMS 2.0 - Online catalog source (IMS Mongo -- post-BVI)
=======================================================
BVI (the separate e-commerce app) and its Postgres were DELETED on 2026-07-20;
IMS Mongo is now the SOLE source of online truth. This module answers, per
SKU/barcode, "is this product online (on Shopify)?" and resolves the Shopify
inventory targets the stock write-back needs -- reading ONLY the IMS catalog:

  catalog_products.ecom   -- status (DRAFT/PUBLISHED/ARCHIVED) +
                             shopify_product_id (set on first LIVE push)
  catalog_variants        -- sku / store_barcode / barcode / gtin identity +
                             shopify_variant_id / shopify_inventory_item_id
                             (the same fields online_sync_health + the parity
                             monitor already consume). NOT
                             shopify_location_id: the location is per SHOP on
                             the store record (owner ruling 2026-09-06); the
                             per-variant column is dropped from the schema and
                             never projected.

Design rules (unchanged from the old bridge contract):
- Fully FAIL-SOFT. Missing DB / collection -> empty result, never raise,
  never break the existing IMS endpoints.
- Read-only. Nothing here mutates the catalog.
- Match key: the caller may pass any mix of SKUs and barcodes; each requested
  identifier is matched against catalog_variants.sku / store_barcode / barcode
  / gtin and catalog_products.sku / barcode, and the result is keyed by the
  REQUESTED identifier so the caller can map straight back.
- The live LISTED quantity is NOT tracked here: Shopify owns it, and IMS reads
  it live where needed (online_sync_health.live_listed_qty_for_skus) or via the
  nightly shopify_stock_parity check. online_status_for_skus therefore reports
  online_stock=None (unknown) -- never a fake 0.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)


def normalize_sku(value: Any) -> str:
    return str(value).strip() if value not in (None, "") else ""


def _coll(db, name: str):
    """Collection access tolerant of DatabaseConnection (get_collection), a real
    pymongo Database (both) and the in-memory MockDatabase (subscript only).
    Fail-soft -> None."""
    if db is None:
        return None
    try:
        getter = getattr(db, "get_collection", None)
        if callable(getter):
            coll = getter(name)
            if coll is not None:
                return coll
    except Exception:  # noqa: BLE001
        pass
    try:
        return db[name]
    except Exception:  # noqa: BLE001
        return None


# Identifier fields a requested key is matched against, per collection.
_VARIANT_KEY_FIELDS = ("sku", "store_barcode", "barcode", "gtin")
_PRODUCT_KEY_FIELDS = ("sku", "barcode")


def merge_variant_rows(*groups: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """THE union of catalog_variants rows found by DIFFERENT parent links,
    de-duplicated on sku (then variant_id), ordered by sku.

    A product's size rows are linked to it TWICE -- ``parent_product_id`` and
    ``parent_sku`` -- and ``product_master._variant_row`` keys the first on
    ``parent.pim_product_id or parent.product_id``, so a size created before
    the parent's catalog twin existed carries the SPINE id and one created
    after carries the CATALOG id. The three readers of these rows each wrote
    ``by_pid ... or by_sku ...``, which is an EITHER/OR: one row under the id
    link hid every row that only had the sku link. On the stock path that meant
    a size whose inventory item was written at no location at all, under a run
    that reported ok=True and synced=1 -- IMS silently stopped being the master
    of that number. Union, not fallback, in ONE place."""
    out: Dict[str, Dict[str, Any]] = {}
    for group in groups:
        for row in group or []:
            if not isinstance(row, dict):
                continue
            key = normalize_sku(row.get("sku")) or str(row.get("variant_id") or id(row))
            out.setdefault(key, row)
    return [out[k] for k in sorted(out)]


def variant_rows_for_product(
    db, product: Dict[str, Any], *, strict: bool = False
) -> List[Dict[str, Any]]:
    """Every catalog_variants row of ``product`` -- the UNION of its
    ``parent_product_id`` and ``parent_sku`` links (see
    :func:`merge_variant_rows`). Fail-soft -> [] -- or, ``strict``, a raised
    read (the stray-size check: a dead read is never "this listing has no
    sizes"). Read-only; ``_id`` stripped."""
    coll = _coll(db, "catalog_variants")
    if coll is None and strict:
        raise RuntimeError("catalog_variants did not resolve -- this listing's sizes are UNKNOWN")
    if coll is None or not isinstance(product, dict):
        return []
    pid = str(product.get("id") or product.get("product_id") or "")
    sku = normalize_sku(product.get("sku"))
    by_pid: List[Dict[str, Any]] = []
    by_sku: List[Dict[str, Any]] = []
    try:
        if pid:
            by_pid = list(coll.find({"parent_product_id": pid}))
        if sku:
            by_sku = list(coll.find({"parent_sku": sku}))
    except Exception as exc:  # noqa: BLE001 -- a read never raises into a push
        if strict:
            raise
        logger.warning("[ONLINE_CATALOG] variant read failed for %s: %s", pid or sku, exc)
    rows = merge_variant_rows(by_pid, by_sku)
    for r in rows:
        r.pop("_id", None)
    return rows


def listed_skus_on_hand_at(db, store_id: str) -> List[str]:
    """The SKUs this shop holds ON-HAND that the WEBSITE LISTS (they carry a
    Shopify inventory item).

    STRICT -- it RAISES on a read it cannot answer. Two doors hang off it (the
    Organization page's "you cannot move the Shopify location while these units
    are on the shelf" rule, and the location RELEASE that makes correcting a
    mis-mapping possible), and for both of them "I could not read" answering as
    "nothing is listed" is the failure: the first waves a remap through, the
    second silently releases nothing. A collection that does not resolve is the
    one exit its own docstring named as the failure and it answered ``[]``
    anyway (round-5 P2), so it RAISES now too; only "there is no database at
    all" (db is None -- mock mode, nothing was ever published) answers ``[]``.
    """
    if db is None or not store_id:
        return []
    from .item_events import on_hand_match

    units = _coll(db, "stock_units")
    products = _coll(db, "products")
    catalog = _coll(db, "catalog_products")
    if units is None or products is None or catalog is None:
        raise RuntimeError(
            "stock_units / products / catalog_products did not resolve -- what "
            "this shop holds is UNKNOWN, not 'nothing'"
        )
    pids = [p for p in units.distinct("product_id", {"store_id": store_id, **on_hand_match()}) if p]
    if not pids:
        return []
    skus = sorted(
        {
            normalize_sku(d.get("sku"))
            for d in products.find(
                {"product_id": {"$in": pids}}, {"_id": 0, "product_id": 1, "sku": 1}
            )
            if normalize_sku(d.get("sku"))
        }
    )
    # inventory_items_for_skus is fail-SOFT ({} on a bad read) and {} here would
    # read as "nothing is listed". One strict touch of the catalog first, so a
    # collection that cannot be read raises instead of answering "no".
    catalog.find_one({}, {"_id": 1})
    listed = set(inventory_items_for_skus(db, skus))
    return [s for s in skus if s in listed]


def _clean_keys(skus: Optional[List[str]]) -> List[str]:
    return sorted({normalize_sku(s) for s in (skus or []) if normalize_sku(s)})


def _match_query(fields: Tuple[str, ...], keys: List[str]) -> Dict[str, Any]:
    return {"$or": [{f: {"$in": keys}} for f in fields]}


def _variants_by_key(db, keys: List[str], *, strict: bool = False) -> Dict[str, Dict[str, Any]]:
    """{requested_key: catalog_variants doc} for every key that matches a
    variant identifier (sku > store_barcode > barcode > gtin). Fail-soft {}
    -- or, ``strict``, a raised read (the target reader's contract)."""
    coll = _coll(db, "catalog_variants")
    if coll is None or not keys:
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    try:
        docs = list(
            coll.find(
                _match_query(_VARIANT_KEY_FIELDS, keys),
                {
                    "_id": 0,
                    "sku": 1,
                    "store_barcode": 1,
                    "barcode": 1,
                    "gtin": 1,
                    "parent_product_id": 1,
                    "parent_sku": 1,
                    "shopify_variant_id": 1,
                    "shopify_inventory_item_id": 1,
                },
            )
        )
        keyset = set(keys)
        # DETERMINISTIC precedence: assign keys by FIELD priority (sku beats
        # store_barcode beats barcode beats gtin), NOT document order -- an
        # identifier that is one variant's sku and another variant's barcode
        # must always resolve to the sku owner. sku and store_barcode carry
        # unique indexes; within the non-unique barcode/gtin tiers the first
        # matching document wins (fail-soft).
        for field in _VARIANT_KEY_FIELDS:
            for doc in docs:
                ident = normalize_sku(doc.get(field))
                if ident and ident in keyset and ident not in out:
                    out[ident] = doc
    except Exception as exc:  # noqa: BLE001
        if strict:
            raise
        logger.warning("[ONLINE_CATALOG] variant lookup failed: %s", exc)
        return {}
    return out


def _products_by_key(db, keys: List[str], *, strict: bool = False) -> Dict[str, Dict[str, Any]]:
    """{requested_key: catalog_products doc} for keys matching a product's
    sku/barcode directly. Fail-soft {} -- or, ``strict``, a raised read."""
    coll = _coll(db, "catalog_products")
    if coll is None or not keys:
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    try:
        docs = list(
            coll.find(
                _match_query(_PRODUCT_KEY_FIELDS, keys),
                {"_id": 0, "id": 1, "sku": 1, "barcode": 1, "ecom": 1},
            )
        )
        keyset = set(keys)
        # Same deterministic precedence as variants: sku assignments first,
        # then barcode fills the remainder (catalog_products.sku is unique).
        for field in _PRODUCT_KEY_FIELDS:
            for doc in docs:
                ident = normalize_sku(doc.get(field))
                if ident and ident in keyset and ident not in out:
                    out[ident] = doc
    except Exception as exc:  # noqa: BLE001
        if strict:
            raise
        logger.warning("[ONLINE_CATALOG] product lookup failed: %s", exc)
        return {}
    return out


def _parents_for_variants(
    db, variants: List[Dict[str, Any]], *, strict: bool = False
) -> Dict[str, Dict[str, Any]]:
    """Fetch the parent catalog_products docs for matched variants, keyed by
    BOTH product id and product sku (so either linkage resolves). Fail-soft {}
    -- or, ``strict``, a raised read (a door that must report a dead read,
    never answer "not on Shopify")."""
    coll = _coll(db, "catalog_products")
    if coll is None or not variants:
        return {}
    ids = sorted({v.get("parent_product_id") for v in variants if v.get("parent_product_id")})
    skus = sorted({v.get("parent_sku") for v in variants if v.get("parent_sku")})
    if not ids and not skus:
        return {}
    clauses: List[Dict[str, Any]] = []
    if ids:
        clauses.append({"id": {"$in": ids}})
    if skus:
        clauses.append({"sku": {"$in": skus}})
    out: Dict[str, Dict[str, Any]] = {}
    try:
        for doc in coll.find(
            {"$or": clauses}, {"_id": 0, "id": 1, "sku": 1, "ecom": 1}
        ):
            if doc.get("id"):
                out.setdefault(str(doc["id"]), doc)
            if doc.get("sku"):
                out.setdefault(normalize_sku(doc.get("sku")), doc)
    except Exception as exc:  # noqa: BLE001
        if strict:
            raise
        logger.warning("[ONLINE_CATALOG] parent lookup failed: %s", exc)
        return {}
    return out


def _parent_from(parents: Dict[str, Dict[str, Any]], row: Dict[str, Any]) -> Dict[str, Any]:
    """THE parent of a catalog_variants row, from a ``_parents_for_variants``
    answer: ``parent_product_id`` OR ``parent_sku`` -- the one way every
    reader resolves the link (``merge_variant_rows`` says why both exist: a
    size created before the parent's catalog twin carries the SPINE id, which
    no catalog doc has). ``{}`` when neither link lands."""
    return (
        parents.get(str(row.get("parent_product_id") or ""))
        or parents.get(normalize_sku(row.get("parent_sku")))
        or {}
    )


def _ecom_online(ecom: Dict[str, Any]) -> bool:
    """DISPLAY semantics (same as the old bridge): a product is 'online' when
    it has been pushed to Shopify (gid present) OR is staged PUBLISHED. NOTE:
    this includes unpurchasable Shopify DRAFTs -- for anything guard/alert
    related use the sellable_online flag instead."""
    if not isinstance(ecom, dict):
        return False
    pushed = bool(normalize_sku(ecom.get("shopify_product_id")))
    return pushed or str(ecom.get("status") or "").upper() == "PUBLISHED"


def _ecom_sellable(ecom: Dict[str, Any]) -> bool:
    """SELLABLE semantics, ecom-status leg only: ecom.status PUBLISHED (push
    maps PUBLISHED -> Shopify ACTIVE).

    THE ACTUAL RULE lives at the call sites in online_status_for_skus, where
    this is OR-ed with "the product's own variant carries a live Shopify
    variant gid". Net effect, stated plainly: a product PUSHED to Shopify --
    even as a Shopify DRAFT -- is treated as sellable for alarm purposes,
    because shopify_push writes variant gids back for DRAFT pushes too and the
    variant-gid write-back precedes the staged-draft publish on this project's
    own roadmap. TRADE-OFF: that can raise an oversell alert for a pushed,
    not-yet-purchasable draft; it deliberately errs toward ALERTING, because
    the alternative (keying on ecom.status alone) went silent for 27 live
    Ray-Ban Meta SKUs whose IMS status said DRAFT while Shopify said ACTIVE.
    Only a staged-but-never-pushed DRAFT (no gid anywhere) stays silent."""
    if not isinstance(ecom, dict):
        return False
    return str(ecom.get("status") or "").upper() == "PUBLISHED"


def _own_variant(doc: Dict[str, Any], var: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Return `var` only when it is DOC'S OWN variant, else {}.

    _variants_by_key matches a requested key on sku > store_barcode > barcode >
    gtin -- so the variant resolved for a key can be an UNRELATED variant whose
    barcode merely equals this product's sku. Lending that variant's Shopify
    gids to the product would fabricate online/sellable flags. Ownership =
    variant.parent_product_id == doc.id, or the variant's sku/parent_sku equals
    the product's sku (a PM-created parent has exactly one variant whose sku ==
    the spine sku)."""
    if not var or not isinstance(var, dict):
        return {}
    doc_id = str(doc.get("id") or "")
    if doc_id and str(var.get("parent_product_id") or "") == doc_id:
        return var
    doc_sku = normalize_sku(doc.get("sku"))
    if doc_sku and (
        normalize_sku(var.get("sku")) == doc_sku
        or normalize_sku(var.get("parent_sku")) == doc_sku
    ):
        return var
    return {}


def online_mapping_available(db) -> bool:
    """True when the IMS catalog carries at least one Shopify-mapped object
    (a pushed product OR a variant with an inventory-item id) -- i.e. the
    Mongo online-truth source is populated. Replaces the retired
    ecommerce_db_configured() env check (the BVI Postgres is gone).
    Fail-soft -> False."""
    try:
        prods = _coll(db, "catalog_products")
        if prods is not None and prods.find_one(
            {"ecom.shopify_product_id": {"$exists": True, "$nin": [None, ""]}},
            {"_id": 0, "id": 1},
        ):
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        variants = _coll(db, "catalog_variants")
        if variants is not None and variants.find_one(
            {"shopify_inventory_item_id": {"$exists": True, "$nin": [None, ""]}},
            {"_id": 0, "sku": 1},
        ):
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def online_status_for_skus(
    db, skus: List[str], *, strict: bool = False
) -> Dict[str, Dict[str, Any]]:
    """Return {requested_key: {online, sellable_online, online_stock, status}}
    for identifiers that exist in the IMS online catalog (catalog_products.ecom,
    resolved directly or via a matching catalog_variants row).

    ``strict``: a catalog read that FAILED raises (the three key lookups
    carry the same knob). Fail-soft, a dead read answered {} -- "not sellable
    online" -- to the one caller for which that answer is the oversell
    (the post-sale guard gap alarm, online_stock_writeback): a read that
    died is not a SKU that is not online.

    online          -- legacy display flag: pushed to Shopify (product
                       gid, or the product's OWN variant carrying a variant /
                       inventory-item gid -- resolved the SAME way on the
                       product and the variant path) OR staged PUBLISHED.
                       Includes unpurchasable Shopify DRAFTs. No screen
                       reads it: /catalog/online-status (the Inventory
                       screen), the Stock Tally, the reconcile screen and
                       the nightly parity decide "is this listing live"
                       with ONE reader, shopify_push.inventory.
                       skus_on_live_listings.
    sellable_online -- GUARD flag: ecom.status PUBLISHED, or the product's OWN
                       variant carrying a live variant gid (same resolution on
                       both paths). PLAINLY: anything PUSHED to Shopify, even
                       as a DRAFT, counts -- errs toward alerting (see
                       _ecom_sellable). Use THIS for oversell alarms, never
                       `online` alone; a staged-but-never-pushed DRAFT has no
                       gid anywhere, so it alone stays silent.
    online_stock    -- ALWAYS None: Shopify owns the live listed quantity and
                       IMS does not mirror it; use online_sync_health's live
                       readers for a real number. Never a fake 0.
    status          -- the ecom.status (DRAFT/PUBLISHED/ARCHIVED) when known.

    Empty dict on any failure (fail-soft)."""
    keys = _clean_keys(skus)
    if not keys or db is None:
        return {}

    products = _products_by_key(db, keys, strict=strict)
    # ALL keys, not just the ones the product branch missed. The product branch
    # is resolved FIRST and wins, so scoping this to the residue would let a
    # catalog_products row SHADOW its own variant's live Shopify gid -- and the
    # `or live variant gid` clause below (mirrored from the variant branch) is
    # the only thing that keeps a stale-DRAFT-in-IMS-but-ACTIVE-on-Shopify SKU
    # tripping the post-sale oversell-guard alarm. Before catalog_products rows
    # carried a top-level `sku` these keys fell through to the variant branch by
    # accident; populating `sku` must not silently disarm the alarm.
    # THE PRICE OF WIDENING: both loops below must now enforce ownership
    # (_own_variant), not just the product loop -- see the check in the variant
    # loop for the ecom-less-row hole widening alone would have re-opened.
    variants = _variants_by_key(db, keys, strict=strict)
    parents = _parents_for_variants(db, list(variants.values()), strict=strict)

    out: Dict[str, Dict[str, Any]] = {}
    for key, doc in products.items():
        ecom = doc.get("ecom") or {}
        if not ecom:
            continue
        # ONLY the product's OWN variant may lend it Shopify ids: the key
        # lookup matches sku/store_barcode/barcode/gtin, so an unrelated
        # variant whose barcode equals this product's sku would otherwise
        # fabricate the flags (see _own_variant).
        var = _own_variant(doc, variants.get(key))
        # Mirrors the variant branch below, BOTH flags. THE RULE, plainly: a
        # product pushed to Shopify (even as a DRAFT -- shopify_push writes
        # variant gids back for DRAFT pushes too, and the variant-gid
        # write-back precedes the staged-draft publish on this project's own
        # roadmap) is treated as online AND as sellable for alarm purposes.
        # Deliberate trade-off: errs toward ALERTING (a pushed draft may raise
        # an oversell alert before it is purchasable) rather than silence for
        # live SKUs whose IMS status lags Shopify. Only a staged-but-never-
        # pushed DRAFT (no gid anywhere) stays out of both flags. `online`
        # is display only: the stock tally, the reconcile screen and parity
        # read inventory.skus_on_live_listings instead.
        var_pushed = bool(
            normalize_sku(var.get("shopify_variant_id"))
            or normalize_sku(var.get("shopify_inventory_item_id"))
        )
        out[key] = {
            "online": _ecom_online(ecom) or var_pushed,
            "sellable_online": _ecom_sellable(ecom)
            or bool(normalize_sku(var.get("shopify_variant_id"))),
            "online_stock": None,
            "status": ecom.get("status"),
        }
    for key, var in variants.items():
        if key in out:
            continue
        # SAME OWNERSHIP DISCIPLINE AS THE PRODUCT BRANCH ABOVE. `key in out` is
        # NOT the guard it looks like: when a key resolves to a catalog_products
        # row with no `ecom` sub-doc, the product loop `continue`s and the key
        # never enters `out` -- so without this check the key would be served
        # from whatever variant matched on the barcode / store_barcode / gtin
        # tier, inheriting an UNRELATED parent's ecom (status string included).
        # Widening the variant lookup to ALL keys (so a catalog row can no
        # longer shadow its own variant's live Shopify gid) is what re-opened
        # that hole on this branch. A genuinely OWN gid-carrying variant still
        # reports online -- _own_variant returns it.
        owner = products.get(key)
        if owner is not None and not _own_variant(owner, var):
            continue
        parent = (
            parents.get(str(var.get("parent_product_id") or ""))
            or parents.get(normalize_sku(var.get("parent_sku")))
            or {}
        )
        ecom = parent.get("ecom") or {}
        # A variant carrying Shopify ids is itself proof of a push even when
        # the parent linkage is missing.
        var_pushed = bool(
            normalize_sku(var.get("shopify_variant_id"))
            or normalize_sku(var.get("shopify_inventory_item_id"))
        )
        if not ecom and not var_pushed:
            continue
        out[key] = {
            "online": _ecom_online(ecom) or var_pushed,
            # Sellable when the parent is PUBLISHED, OR when the variant
            # carries a live variant gid -- UNCONDITIONALLY, matching the
            # product-branch resolution above (both branches must agree: the
            # same conceptual case, "a DRAFT parent whose own variant carries
            # a gid", must never compute a different sellable_online purely
            # because of which key-matching path resolved the identifier).
            #
            # History: an earlier #944 follow-up here gated this proxy on
            # `not ecom` (parent doc genuinely missing) specifically so a
            # KNOWN DRAFT parent could never be reported sellable. #956
            # (merged to main after that) proved that gate wrong against
            # live data: once catalog_products rows carry their own sku, a
            # KNOWN DRAFT parent whose gid-carrying variant IS actually
            # ACTIVE on Shopify is common (Shopify's real status can lead
            # IMS's local ecom.status) -- 27 live Ray-Ban Meta SKUs went
            # silent to the oversell alarm under the `not ecom`-gated
            # version. #956 deliberately errs toward ALERTING: a gid on a
            # product's OWN variant means it was pushed, so it is treated as
            # sellable for guard purposes even while ecom.status still says
            # DRAFT. Only a staged-but-never-pushed DRAFT (no gid anywhere)
            # stays silent. See _ecom_sellable's docstring for the full
            # rationale.
            "sellable_online": _ecom_sellable(ecom)
            or bool(normalize_sku(var.get("shopify_variant_id"))),
            "online_stock": None,
            "status": ecom.get("status"),
        }
    return out


def inventory_items_for_skus(db, skus: List[str]) -> Dict[str, str]:
    """{requested_key: shopify_inventory_item_id} for identifiers that map to an
    online variant carrying an InventoryItem gid (catalog_variants first, then
    the catalog_products ecom sub-doc fallback). ``listings_for_skus`` walks
    the same two lookups to name the LISTING.

    STRICT (recheck round 1): a read failure RAISES. Every caller is a stock
    writer or its guard, and {} here reads as "this SKU is not online" -- the
    one answer that lets a POS sale during a Mongo blip vanish silently
    (skipped_no_mapping, no run row, no task) while the same failure one layer
    down (``skus_claiming_inventory_items``) was already coded UNKNOWN on both
    doors. One contract for one read; the callers turn the raise into
    STOCK_ONHAND_UNKNOWN in ``inventory._target_error``'s words."""
    keys = _clean_keys(skus)
    if not keys or db is None:
        return {}
    out: Dict[str, str] = {}
    variants = _variants_by_key(db, keys, strict=True)
    for key, var in variants.items():
        inv = normalize_sku(var.get("shopify_inventory_item_id"))
        if inv:
            out[key] = inv
    remaining = [k for k in keys if k not in out]
    if remaining:
        for key, doc in _products_by_key(db, remaining, strict=True).items():
            inv = normalize_sku((doc.get("ecom") or {}).get("shopify_inventory_item_id"))
            if inv:
                out[key] = inv
    return out


def skus_on_shopify(db, skus: List[str]) -> Set[str]:
    """THE "is this colour / size online" rule: the SKUs that have a Shopify
    variant mapped to them. The sync screen's colour/size parity and Store
    Health's "No Shopify mapping" both read this, so they cannot disagree.

      1. the SKU's own catalog_variants row carries a variant or
         inventory-item gid; else
      2. its own catalog_products twin's ``ecom`` carries the variant gid --
         the product-level pseudo-variant a product with no (or an unmapped)
         variant row is pushed through (shopify_push.variants ->
         writeback._writeback_product) -- and no OTHER SKU's row owns that
         gid (listing._ecom_ids_are_the_leads, the push's own adoption test).

    Matched on the SKU itself only (never a barcode that equals it).
    STRICT: a read failure raises -- a dead read is never "not online"."""
    keys = _clean_keys(skus)
    if not keys or db is None:
        return set()
    from .shopify_push.listing import _ID_FIELDS, _ecom_ids_are_the_leads

    out = {
        k for k, v in _variants_by_key(db, keys, strict=True).items()
        if normalize_sku(v.get("sku")) == k and any(normalize_sku(v.get(f)) for f in _ID_FIELDS)
    }
    rest = [k for k in keys if k not in out]
    for key, doc in (_products_by_key(db, rest, strict=True) if rest else {}).items():
        if normalize_sku(doc.get("sku")) == key and _ecom_ids_are_the_leads(db, doc.get("ecom") or {}, key):
            out.add(key)
    return out


def is_archived_row(*docs: Any) -> bool:
    """THE archived test the online diagnostics share (sync parity, Store
    Health): any of the given docs -- a catalog twin, its spine, its ecom
    sub-doc -- soft-deleted (THE archived rule, catalog_ecom.is_archived),
    flagged ``is_archived`` or carrying status ARCHIVED."""
    from .catalog_ecom import is_archived

    return any(
        isinstance(d, dict) and (
            is_archived(d) or d.get("is_archived") or str(d.get("status") or "").upper() == "ARCHIVED"
        )
        for d in docs
    )


def _delisted_live(ecom: Dict[str, Any]) -> bool:
    """This twin's take-down REACHED Shopify: ``online_state`` DELISTED from a
    LIVE (not SIMULATED) delist. Spelled once for the claim read."""
    return str(ecom.get("online_state") or "") == "DELISTED" and str(ecom.get("delist_mode") or "") == "LIVE"


def skus_claiming_inventory_items(db, gids: List[str]) -> Dict[str, List[str]]:
    """THE REVERSE of ``inventory_items_for_skus``: ``{inventory_item_gid:
    [sku, ...]}`` for EVERY SKU in the catalogue that claims one of ``gids`` --
    a ``catalog_variants`` row or a ``catalog_products.ecom`` sub-doc.

    Shopify holds exactly ONE quantity per (inventory item, location), so an
    item two SKUs claim is unwritable whoever is writing it. Asked forwards
    ("do the SKUs in THIS call collide?") the question is batch-local and every
    single-SKU door -- a POS sale, an ingest claim, a return restock -- writes
    straight through it; asked backwards it is the database-global fact the
    guard is actually about, exactly as ``inventory._location_conflicts`` asks
    the OTHER axis of the same pair over the whole shop list.

    A SOFT-DELETED listing (``deleted_at``) is not a claimant ONLY when its
    take-down actually reached Shopify -- ``ecom.online_state == DELISTED``
    stamped by a LIVE delist (``ecom.delist_mode``): then it is off the site
    and its gid is nobody's number, and counting it would freeze the live
    SKU's writes for ever. Any other soft-deleted twin -- the take-down failed
    (the delete door is fail-soft, the delete stands), or it "succeeded" DARK
    as a SIMULATED no-op with zero network -- is still ACTIVE on Shopify with a
    live inventory item, and a SKU mis-stamped onto that item would otherwise
    write its shelf onto a listing IMS believes is gone (recheck round 1). The
    same SKU found on both sides counts ONCE (a twin carrying its own variant's
    gid is not a collision).

    STRICT, unlike its forward twin: it RAISES on a read failure. {} here means
    "nobody else claims these items", which is the answer that lets an absolute
    writer overwrite another SKU's shelf -- the one thing this guard exists to
    stop. The caller (``inventory.push_skus_stock``) turns the raise into the
    same whole-batch abort an unreadable shop list gets."""
    wanted = {normalize_sku(g) for g in (gids or [])}
    wanted.discard("")
    if not wanted or db is None:
        return {}
    out: Dict[str, List[str]] = {}

    def _claim(gid: Any, sku: Any) -> None:
        gid, sku = normalize_sku(gid), normalize_sku(sku)
        if gid in wanted and sku and sku not in out.setdefault(gid, []):
            out[gid].append(sku)

    items = sorted(wanted)
    coll = _coll(db, "catalog_variants")
    if coll is not None:
        for doc in coll.find(
            {"shopify_inventory_item_id": {"$in": items}},
            {"_id": 0, "sku": 1, "shopify_inventory_item_id": 1},
        ):
            _claim(doc.get("shopify_inventory_item_id"), doc.get("sku"))
    coll = _coll(db, "catalog_products")
    if coll is not None:
        for doc in coll.find(
            {"ecom.shopify_inventory_item_id": {"$in": items}},
            {"_id": 0, "sku": 1, "ecom": 1, "deleted_at": 1},
        ):
            ecom = doc.get("ecom") or {}
            if doc.get("deleted_at") and _delisted_live(ecom):
                continue
            _claim(ecom.get("shopify_inventory_item_id"), doc.get("sku"))
    return {gid: sorted(skus) for gid, skus in out.items()}


def listings_for_skus(db, skus: List[str], *, strict: bool = False) -> Dict[str, List[str]]:
    """``{catalog product id: [requested keys]}`` -- THE listing that carries
    each key, for the stock baseline (``ecom.online_stock`` lives on the
    listing) and for THE "is this listing live" reader
    (shopify_push.inventory.skus_on_live_listings). A key with a TARGET is
    placed exactly where ``inventory_items_for_skus`` found it, so the
    target and the listing never disagree:
      1. the catalog_variants row that carries the inventory item: its
         PARENT's listing (a size row rides its parent's listing);
      2. else the catalog_products row whose ``ecom`` carries it (its own
         sku / barcode): that listing.
    A key with NO target yet (a size not yet minted on Shopify) is placed
    by its own catalog_variants row (its sku is the key) -> that row's
    parent, else by its catalog_products row. Either way a catalog_products
    row that is a variant-of twin resolves to its PARENT twin
    (``ecom.variant_of.twin_id``), never to itself: a size variant owns no
    listing and must never carry a baseline the schedule never diffs. A row
    matched only through another product's barcode that carries no item
    never names the listing, and a size row whose parent link lands nowhere
    falls through to the catalog_products row instead of naming no
    listing. Fail-soft ``{}`` -- or, ``strict``, a raised read (the nightly
    parity: a dead read is never "no listing is live")."""
    keys = _clean_keys(skus)
    if not keys or db is None:
        return {}
    out: Dict[str, List[str]] = {}

    def _add(pid: Any, key: str) -> None:
        if pid and key not in out.setdefault(str(pid), []):
            out[str(pid)].append(key)

    variants = _variants_by_key(db, keys, strict=strict)
    parents = _parents_for_variants(db, list(variants.values()), strict=strict)
    placed = set()

    def _place(key: str, pid: Any) -> None:
        if pid:
            _add(pid, key)
            placed.add(key)

    def _listing_of(doc: Dict[str, Any]) -> Any:
        link = (doc.get("ecom") or {}).get("variant_of")
        return (link.get("twin_id") if isinstance(link, dict) else None) or doc.get("id")

    for key, var in variants.items():  # 1. the variant row that IS the target
        if normalize_sku(var.get("shopify_inventory_item_id")):
            _place(key, _parent_from(parents, var).get("id"))
    rest = [k for k in keys if k not in placed]
    products = _products_by_key(db, rest, strict=strict) if rest else {}
    for key, doc in products.items():  # 2. the product row whose ecom IS the target
        if normalize_sku((doc.get("ecom") or {}).get("shopify_inventory_item_id")):
            _place(key, _listing_of(doc))
    for key, var in variants.items():  # no target: the key's own size row
        if key not in placed and normalize_sku(var.get("sku")) == key:
            _place(key, _parent_from(parents, var).get("id"))
    for key, doc in products.items():  # ... else its product row
        if key not in placed:
            _place(key, _listing_of(doc))
    return out


def online_summary(db) -> Dict[str, Any]:
    """Small health/summary for diagnostics: is the Mongo online-truth source
    populated + counts. Shape keeps the old configured/reachable keys the FE
    types, now meaning: configured = at least one Shopify-mapped object exists;
    reachable = the catalog collections are readable."""
    out: Dict[str, Any] = {"configured": False, "reachable": False}
    prods = _coll(db, "catalog_products")
    variants = _coll(db, "catalog_variants")
    if prods is None:
        return out
    try:
        pushed_products = int(
            prods.count_documents(
                {"ecom.shopify_product_id": {"$exists": True, "$nin": [None, ""]}}
            )
        )
        published = int(prods.count_documents({"ecom.status": "PUBLISHED"}))
        draft = int(prods.count_documents({"ecom.status": "DRAFT"}))
        mapped_variants = 0
        if variants is not None:
            mapped_variants = int(
                variants.count_documents(
                    {"shopify_inventory_item_id": {"$exists": True, "$nin": [None, ""]}}
                )
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[ONLINE_CATALOG] summary failed: %s", exc)
        return out
    return {
        "configured": bool(pushed_products or mapped_variants),
        "reachable": True,
        "source": "ims_mongo",
        "online_products": pushed_products,
        "online_variants": mapped_variants,
        "published_products": published,
        "draft_products": draft,
        # The Catalog screen's counts row (+ the sidebar badges). Same
        # per-doc rule as the list rows -- see product_online_state. None when
        # the tally could not be read (the screen shows "could not be loaded").
        "catalog": catalog_counts(db),
    }


# ---------------------------------------------------------------------------
# Catalog screen truth: per-product photo / online state + the counts row
# ---------------------------------------------------------------------------
# ONE predicate answers "does this product have a usable photo": the push's
# own shopify_push.product_photo_urls -- the publish gate ("no photo, no
# publish") and the media the push attaches both read it. The Photo column,
# the Photo filter, the Missing-photos work list and the "No usable photo"
# figure all come from THIS function, computed on the server; the frontend
# never re-derives it, so what the screen calls a photo and what the push
# accepts can never disagree.


def product_online_state(doc: Dict[str, Any], refusal: Optional[str]) -> Dict[str, Any]:
    """The per-row online truth for ONE catalog_products doc -- the Catalog
    screen, the products list and the Buy Desk all read it.

    ``refusal`` is THE push gate's verdict for this same doc
    (shopify_push.product_push_refusal(db, doc): a push-locked brand, or a
    brand Brand Master keeps off the website). The caller asks the gate; no
    screen decides on its own whether a product may go online, so a screen
    and the push can never give two answers for one product.

      has_photo -- the push predicate (absolute http(s) URL on image_url /
                   images[] / image; missing, None, "" and a relative path
                   are all "no photo", exactly as the publish gate sees them)
      queued    -- ecom.locally_modified AND the gate lets it through: the
                   rows the push sweep actually walks (it skips a refused
                   one) and the pending counts read
      online    -- DELIST_FAILED  IMS retired it (deleted / deactivated) but
                                  the automatic take-down failed: STILL LIVE
                                  on Shopify (services/online_delist)
                   LIVE     on Shopify (_ecom_online: gid present or PUBLISHED)
                            and not taken down by the retire hook -- even when
                            the gate now refuses it (see `note`)
                   NOT_FOR_WEBSITE  not live and the gate refuses it
                   BLOCKED  not live and no usable photo: the push refuses it
                   QUEUED   has a photo, waiting for the next sync (the
                            scheduled run publishes new products too)
                   OFF      not live, not queued
                   (DELIBERATELY not collection_registry.listing_facts:
                   LIVE here includes a Shopify Draft -- it still syncs
                   stock; "can a shopper see it in a collection" there
                   leaves a Draft out. Each docstring names the other.)
      note      -- the gate's own reason, whenever it refuses: a LIVE listing
                   still sells (stock keeps syncing) but its price and images
                   no longer sync; a NOT_FOR_WEBSITE row says which (a brand
                   switched off, misspelt, renamed or inactive in Brand
                   Master, a push-locked brand, a Brand Master read failure).
                   None otherwise.

    Pure; never raises."""
    # Lazy: shopify_push is the heavy Shopify client module and this helper
    # runs on every list request.
    from .shopify_push import is_variant_of, product_photo_urls

    doc = doc if isinstance(doc, dict) else {}
    ecom = doc.get("ecom") if isinstance(doc.get("ecom"), dict) else {}
    has_photo = bool(product_photo_urls(doc))
    # A size variant is NEVER queued as a listing (the sweep skips it; its
    # price/stock ride the parent), and neither is a product the gate refuses
    # (the sweep skips it too, until its brand is ticked), so the column and
    # catalog_counts.pending must not show either as QUEUED.
    queued = bool(ecom.get("locally_modified")) and not is_variant_of(doc) and not refusal
    delist_state = str(ecom.get("online_state") or "").upper()
    note = None
    if delist_state == "DELIST_FAILED":
        online = "DELIST_FAILED"
    elif _ecom_online(ecom) and delist_state != "DELISTED":
        online = "LIVE"
        if refusal:
            note = "Price and images no longer sync: %s" % refusal
    elif refusal:
        online = "NOT_FOR_WEBSITE"
        note = "Not for the website: %s" % refusal
    elif not has_photo:
        online = "BLOCKED"
    elif queued:
        online = "QUEUED"
    else:
        online = "OFF"
    return {"has_photo": has_photo, "online": online, "queued": queued, "note": note}


def doc_online_state(db, doc: Dict[str, Any]) -> Dict[str, Any]:
    """product_online_state with THE push gate asked for this doc -- what every
    reader with a db calls. ponytail: one brand_masters read per doc; cache the
    brand map per request if the catalogue grows past a few hundred rows."""
    from .shopify_push import product_push_refusal

    return product_online_state(doc, product_push_refusal(db, doc))


def stamp_online_state(db, products: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Stamp `has_photo` + `online` onto SPINE (`products`) rows from their
    catalog_products twin -- the doc the push actually reads, so a spine row
    is judged exactly as the publish gate would judge it. Twin key:
    pim_product_id first (the create door's own link), sku as the legacy
    fallback (products convergence; prod 2026-09-04: 76/76 match on both). A
    spine row with no twin at all is judged on its own fields -- it cannot be
    pushed either way. Mutates in place and returns the same list. Fail-soft:
    a lookup failure judges every row on its own fields."""
    if not products:
        return products
    by_id: Dict[str, Dict[str, Any]] = {}
    by_sku: Dict[str, Dict[str, Any]] = {}
    try:
        coll = _coll(db, "catalog_products")
        ids = [p.get("pim_product_id") for p in products if p.get("pim_product_id")]
        skus = [p.get("sku") for p in products if p.get("sku")]
        ors: List[Dict[str, Any]] = []
        if ids:
            ors.append({"id": {"$in": ids}})
        if skus:
            ors.append({"sku": {"$in": skus}})
        if coll is not None and ors:
            flt = ors[0] if len(ors) == 1 else {"$or": ors}
            for twin in coll.find(flt, {"_id": 0}):
                if twin.get("id"):
                    by_id.setdefault(str(twin["id"]), twin)
                if twin.get("sku"):
                    by_sku.setdefault(str(twin["sku"]), twin)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[ONLINE_CATALOG] twin lookup failed: %s", exc)
    for p in products:
        twin = by_id.get(str(p.get("pim_product_id") or "")) or by_sku.get(
            str(p.get("sku") or "")
        )
        state = doc_online_state(db, twin if twin is not None else p)
        p["has_photo"] = state["has_photo"]
        p["online"] = state["online"]
        p["online_note"] = state["note"]
    return products


def _in_catalog(doc: Dict[str, Any]) -> bool:
    """The online catalog population over a stamped copy
    (product_master.stamp_ordered_drafts): active (a missing flag is active)
    and not in Needs review."""
    from .product_master import in_needs_review

    return doc.get("is_active") is not False and not in_needs_review(doc)


def pending_unreadable(doc: Dict[str, Any], state: Dict[str, Any]) -> bool:
    """D102, the ONE rule both pending figures (Catalog 'Waiting to push' and
    the Online Store screen's products pending) use: True when the push gate
    could not be read (Brand Master / the row itself unreadable) for a row that
    would otherwise be waiting -- the count is then unknown (None), never a
    number that silently leaves it out."""
    from .shopify_push import is_variant_of

    return bool(
        not state.get("queued")
        and isinstance(doc.get("ecom"), dict)
        and doc["ecom"].get("locally_modified")
        and not is_variant_of(doc)
        and "could not be read" in str(state.get("note") or "")
    )


def catalog_counts(db) -> Optional[Dict[str, Optional[int]]]:
    """The Catalog screen's counts row, tallied over catalog_products with the
    SAME doc_online_state the per-row columns use (push gate included) -- so
    the figures and the rows cannot disagree.

      in_catalog / smartglasses / own / no_photo / live -- over the catalog
          population (_in_catalog)
      pending      -- every queued row, population or not: what the "push all
                      pending" sweep walks (a row the gate refuses is not),
                      the same figure as the Online Store screen's pending.
                      None (D102) when the push gate could not be read for a
                      row that would otherwise be waiting: "not available"
                      with Retry, never a low number that reads "nothing to do"
      needs_review -- the Needs-review queue's total: ordered drafts and
                      imports awaiting review (product_master.in_needs_review)

    ponytail: one Python pass over the catalog (~80 rows); aggregate in Mongo
    if it ever passes a few thousand. A failed read (or no database) is None,
    never zeros: the screen then says the figures could not be loaded (UI-03;
    a real catalogue read failure used to show IN CATALOG 0)."""
    out = {
        "in_catalog": 0,
        "smartglasses": 0,
        "own": 0,
        "no_photo": 0,
        "live": 0,
        "published": 0,
        "pending": 0,
        "needs_review": 0,
    }
    prods = _coll(db, "catalog_products")
    if prods is None:
        return None
    try:
        from .product_master import in_needs_review, resolve_category, stamp_ordered_drafts

        docs = stamp_ordered_drafts(list(prods.find({}, {"_id": 0})), _coll(db, "products"))
        pending_unknown = False
        for doc in docs:
            state = doc_online_state(db, doc)
            if state["queued"]:
                out["pending"] += 1
            elif pending_unreadable(doc, state):
                pending_unknown = True
            if in_needs_review(doc):
                out["needs_review"] += 1
            if not _in_catalog(doc):
                continue
            out["in_catalog"] += 1
            cat = resolve_category(doc.get("category")) or doc.get("category")
            if cat == "SMARTGLASSES":
                out["smartglasses"] += 1
            else:
                out["own"] += 1
            if not state["has_photo"]:
                out["no_photo"] += 1
            if state["online"] == "LIVE":
                out["live"] += 1
                # CAT-08: LIVE includes a Shopify DRAFT (it still syncs stock);
                # only a PUBLISHED one is a listing a shopper can open.
                if _ecom_sellable(doc.get("ecom") or {}):
                    out["published"] += 1
    except Exception as exc:  # noqa: BLE001
        logger.warning("[ONLINE_CATALOG] catalog counts failed: %s", exc)
        return None
    if pending_unknown:
        out["pending"] = None
    return out


def reconcile_store_barcodes(
    pairs: Dict[str, Any], apply: bool = False, only_empty: bool = True
) -> Dict[str, Any]:
    """RETIRED (2026-07-20). This tool filled ProductVariant.storeBarcode in the
    BVI Postgres, which has been deleted -- IMS catalog_variants.store_barcode
    is now the physical join key and is maintained by the catalog itself.
    Kept as an honest no-op so the existing SUPERADMIN endpoint keeps its
    contract instead of crashing. Never writes anything."""
    return {
        "retired": True,
        "applied": False,
        "error": (
            "The BVI e-commerce Postgres was deleted on 2026-07-20; store "
            "barcodes now live on IMS catalog_variants.store_barcode and "
            "there is nothing left to reconcile."
        ),
        "input_pairs": len(pairs or {}),
    }
