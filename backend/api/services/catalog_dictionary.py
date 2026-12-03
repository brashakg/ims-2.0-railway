"""
IMS 2.0 - Catalog Dictionary (settings-managed allowed values per field)
========================================================================
The owner-editable "dictionary" for Add-Product attribute fields, mirroring
the lens_enum_config pattern:

  - Collection `catalog_field_options`: ONE doc per attribute field,
    {"field_id": "<attribute name>", "items": [values...], "updated_at",
    "updated_by"}. Managed from Settings -> Catalog Dictionary.
  - Brand Name is NOT stored here: its allowed values come from the Brand
    Master (`brand_masters`, Settings -> Brand Master), filtered by the
    product category's short prefix (brand.categories stores short codes
    like "FR"/"SG"; an empty categories array means the brand applies to
    every category).

Consumed by:
  - GET /products/categories (products.py) — merges per-field `options`
    into the registry so the Add-Product form renders selects restricted
    to the configured values.
  - product_master.normalise_payload + PUT /products/{id} — server-side
    enforcement: when a field has a configured (non-empty) list, the value
    must match one of them (case-insensitive; canonicalised to the
    configured casing on save).

Every loader is FAIL-SOFT: no db / any error -> empty config, meaning "no
dictionary configured" (enforcement skips). NO emojis (cp1252).
"""

from __future__ import annotations

import logging
import re
import unicodedata
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

FIELD_OPTIONS_COLLECTION = "catalog_field_options"
BRAND_COLLECTION = "brand_masters"

# Field names whose values are managed elsewhere (Brand Master), never in the
# catalog_field_options collection. PATCHing them is rejected so there can
# never be two competing sources of truth for the brand list.
BRAND_MANAGED_FIELDS = frozenset({"brand_name", "subbrand"})

# Hard caps so a runaway PATCH can't store unbounded data.
MAX_VALUES_PER_FIELD = 300
MAX_VALUE_LENGTH = 80


def normalize_items(items: Any) -> List[str]:
    """Trim, drop empties, de-dupe case-insensitively (first casing wins),
    cap list + value lengths. Raises ValueError on a non-list payload or an
    over-long value so the router can 400 with a clear message."""
    if not isinstance(items, list):
        raise ValueError("items must be a list of strings")
    out: List[str] = []
    seen: set = set()
    for raw in items:
        s = str(raw or "").strip()
        if not s:
            continue
        if len(s) > MAX_VALUE_LENGTH:
            raise ValueError(
                f"Value '{s[:40]}...' is longer than {MAX_VALUE_LENGTH} characters"
            )
        key = s.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
        if len(out) > MAX_VALUES_PER_FIELD:
            raise ValueError(f"At most {MAX_VALUES_PER_FIELD} values per field")
    return out


# Scope key for lists that apply to every category ("All categories" docs,
# stored WITHOUT a category field).
GLOBAL_SCOPE = "*"


def load_field_options_raw(db) -> Dict[str, Dict[str, List[str]]]:
    """{scope: {field_name: [values...]}} for every CONFIGURED list, where
    scope is a canonical category key ('SUNGLASS', ...) or GLOBAL_SCOPE for
    docs saved without a category. Empty lists are treated as unconfigured
    and dropped. Fail-soft: {} on any error / no db."""
    if db is None:
        return {}
    try:
        coll = db.get_collection(FIELD_OPTIONS_COLLECTION)
        out: Dict[str, Dict[str, List[str]]] = {}
        for doc in coll.find({}):
            field = str(doc.get("field_id") or "").strip()
            items = doc.get("items")
            if not field or not isinstance(items, list):
                continue
            cleaned = [str(i).strip() for i in items if str(i or "").strip()]
            if not cleaned:
                continue
            scope = str(doc.get("category") or "").strip().upper() or GLOBAL_SCOPE
            out.setdefault(scope, {})[field] = cleaned
        return out
    except Exception as e:  # noqa: BLE001 - dictionary read must never break a caller
        logger.warning("[CATALOG-DICT] field options read failed: %s", e)
        return {}


def merged_field_options(
    raw: Dict[str, Dict[str, List[str]]], category: Optional[str]
) -> Dict[str, List[str]]:
    """The EFFECTIVE per-field lists for one category: the All-categories
    lists overlaid by that category's own lists (a category list fully
    REPLACES the global list for that field — fields that share a name across
    categories, e.g. lens_material, no longer bleed into each other)."""
    from .product_master import FIXED_FIELD_OPTIONS

    merged = dict(raw.get(GLOBAL_SCOPE, {}))
    if category:
        merged.update(raw.get(str(category).strip().upper(), {}))
    # A frame's fixed lists (clip-on, D156) are never replaced by a saved one.
    if str(category or "").strip().upper() == "FRAME":
        merged.update({k: list(v) for k, v in FIXED_FIELD_OPTIONS.items()})
    return merged


def load_field_options(db, category: Optional[str] = None) -> Dict[str, List[str]]:
    """{field_name: [allowed values...]} EFFECTIVE for `category` (global +
    per-category overrides; global-only when category is None). Fail-soft."""
    return merged_field_options(load_field_options_raw(db), category)


def load_brand_options(db, category_prefix: Optional[str] = None) -> Optional[List[str]]:
    """Active Brand Master names applicable to `category_prefix` (a short
    code like 'FR'/'SG'; a brand with an EMPTY categories array applies to
    all). Sorted case-insensitively.

    Returns None (NOT []) when the read failed / no db, so callers can
    distinguish "Brand Master is empty" (enforce nothing selectable) from
    "could not read" (fail-open, skip enforcement)."""
    if db is None:
        return None
    try:
        coll = db.get_collection(BRAND_COLLECTION)
        names: List[str] = []
        seen: set = set()
        for doc in coll.find({"is_active": {"$ne": False}}):
            if doc.get("is_active") is False:  # belt-and-braces vs mock backends
                continue
            cats = doc.get("categories") or []
            if category_prefix and cats and category_prefix not in cats:
                continue
            name = str(doc.get("name") or "").strip()
            if name and name.casefold() not in seen:
                seen.add(name.casefold())
                names.append(name)
        names.sort(key=str.casefold)
        return names
    except Exception as e:  # noqa: BLE001
        logger.warning("[CATALOG-DICT] brand options read failed: %s", e)
        return None


SUBBRAND_COLLECTION = "subbrand_masters"

# Brand Master tiers that map 1:1 onto product discount tiers.
BRAND_TIERS = frozenset({"MASS", "PREMIUM", "LUXURY"})


def brand_name_key(name: Any) -> str:
    """THE match key for a brand name: case, spaces and punctuation ignored
    (anything not a letter or digit, incl. "_", dashes, dots, apostrophes and
    zero-width spaces): "Ray-Ban" == "ray ban" == "RAY.BAN". Used where a
    near-spelling must not slip past the Never-sell-online block. A completely
    different name ("Hugo Boss" for "Boss") is NOT caught. NFKC, so a
    full-width or maths-letter look-alike (U+FF32 full-width R, U+1D411
    maths bold R) collapses to the same key (review of #1245) -- with the
    strip run BEFORE it too, because NFKC turns a trade mark sign into
    letters ("Ray-Ban" + U+2122 -> "...TM") (review of #1251). NFC before
    that first strip: a decomposed accent ("e" + U+0301) is a combining mark
    the strip would drop, so "Cafe" + U+0301 must compose to "Caf" + U+00E9
    first."""
    strip = re.compile(r"[\W_]+")
    first = strip.sub("", unicodedata.normalize("NFC", str(name or "")))
    return strip.sub("", unicodedata.normalize("NFKC", first)).casefold()


def blocked_brand_row(rows, brand_name: str) -> Optional[Dict[str, Any]]:
    """The Never-sell-online row among `rows` (brand_masters docs) whose name
    has the same brand_name_key as `brand_name`, or None."""
    key = brand_name_key(brand_name)
    if not key:
        return None
    for doc in rows:
        if doc.get("never_sell_online") is True and brand_name_key(doc.get("name")) == key:
            return doc
    return None


def _brand_rows(db, brand_name: str) -> List[Dict[str, Any]]:
    """Every brand_masters row whose name has the same brand_name_key as
    `brand_name` (case, spaces, punctuation ignored -- the Never-sell-online
    key, ONE rule: "Montblanc" finds master "Mont Blanc"), active or not.
    Raises on a read failure: callers decide."""
    key = brand_name_key(brand_name)
    if not key:
        return []
    return [
        doc
        for doc in db.get_collection(BRAND_COLLECTION).find({})
        if brand_name_key(doc.get("name")) == key
    ]


def _active_candidates(rows: List[Dict[str, Any]], brand_name: str) -> List[Dict[str, Any]]:
    """THE Brand Master rows that speak for `brand_name`, among its key-matched
    `rows`. An exact (casefold) spelling decides ALONE: its active rows, or
    none -- an inactive exact row never falls through to an active key twin.
    Without one, every active key twin; a caller whose field the twins
    DISAGREE on treats that as a gap (None / a refusal), never as whichever
    row the database handed back first."""
    exact = str(brand_name or "").strip().casefold()
    own = [d for d in rows if str(d.get("name") or "").strip().casefold() == exact] or rows
    return [d for d in own if d.get("is_active") is not False]


def load_brand_tier(db, brand_name: str) -> Optional[str]:
    """The Brand Master tier (MASS/PREMIUM/LUXURY) for a brand, or None when
    the brand is unknown / inactive / has no valid tier / its key twins
    disagree on the tier / the read failed. Used to DERIVE a product's
    discount tier at create time (owner rule: the tier is set brand-wise in
    Settings, not re-picked per product) -- a money field, so an ambiguous
    match is a visible gap, never a guess."""
    if db is None or not str(brand_name or "").strip():
        return None
    try:
        rows = _brand_rows(db, brand_name)
    except Exception as e:  # noqa: BLE001
        logger.warning("[CATALOG-DICT] brand lookup failed: %s", e)
        return None
    tiers = {str(d.get("tier") or "").strip().upper() for d in _active_candidates(rows, brand_name)}
    if len(tiers) != 1:
        return None
    tier = tiers.pop()
    return tier if tier in BRAND_TIERS else None


def brand_website_refusal(db, brand_name: str) -> Optional[str]:
    """None when Settings > Brand Master sends this brand to the website, else
    why not, in words a cataloguer can act on.

    THE website rule (owner ruling 2026-09-29, D6): the brand default always
    decides, read LIVE. The Shopify push gate (shopify_push.
    product_push_refusal) asks it, and the Add/Edit form's line asks that
    gate (GET /products/website-verdict). Products store no copy of it.
    FAIL-CLOSED (never sync by accident), each case with its own reason, so a
    misspelt or renamed brand, an inactive one or a read failure is never
    mistaken for a brand that is switched off."""
    name = str(brand_name or "").strip()
    if not name:
        return "the product has no brand"
    try:
        rows = _brand_rows(db, name) if db is not None else None
    except Exception as e:  # noqa: BLE001
        logger.warning("[CATALOG-DICT] brand lookup failed: %s", e)
        rows = None
    if rows is None:
        return "Settings > Brand Master could not be read just now"
    blocked = blocked_brand_row(rows, name)
    # SUPERADMIN hard block (owner 2026-10-19): the brand has not allowed
    # online selling. Checked before anything else, on ANY row (active or not)
    # with the same spelling-proof key, so neither another switch nor a near-
    # spelling ("Ray Ban" for "Ray-Ban") lets the brand's products out.
    if blocked is not None:
        return (
            "brand '%s' has not allowed online selling (Never sell online, "
            "set by SUPERADMIN in Settings > Brand Master)" % name
        )
    active = _active_candidates(rows, name)
    if not active:
        if rows:
            return "brand '%s' is inactive in Settings > Brand Master" % name
        return (
            "brand '%s' is not in Settings > Brand Master (check its spelling, "
            "or whether the brand was renamed)" % name
        )
    syncs = {d.get("sync_to_shopify_default") is True for d in active}
    if len(syncs) > 1:
        return (
            "brand '%s' matches Brand Master rows that disagree on the website "
            "(%s) -- make them one brand in Settings > Brand Master"
            % (name, ", ".join(sorted(str(d.get("name")) for d in active)))
        )
    if syncs != {True}:
        return "brand '%s' is not for the website (Settings > Brand Master)" % name
    return None


def load_subbrand_options(db, brand_name: str) -> Optional[List[str]]:
    """Subbrand names configured for the ACTIVE Brand-Master brand matching
    `brand_name` (brand_name_key, like the website gate). Returns:
      - None  when the read failed / no db (fail-open, skip enforcement),
      - []    when the brand is unknown or has NO subbrands (subbrand stays
              free-form — mirrors the lens 'series falls open per brand' rule),
      - [...] the configured subbrand names otherwise.
    """
    if db is None or not str(brand_name or "").strip():
        return None
    try:
        # The same rows the website gate and the tier read (brand_name_key,
        # an exact spelling deciding alone); key twins pool their subbrands.
        ids = [
            d["brand_id"]
            for d in _active_candidates(_brand_rows(db, brand_name), brand_name)
            if d.get("brand_id")
        ]
        subs = db.get_collection(SUBBRAND_COLLECTION)
        names: List[str] = []
        seen: set = set()
        for brand_id in ids:
            for sb in subs.find({"brand_id": brand_id}):
                name = str(sb.get("name") or "").strip()
                if name and name.casefold() not in seen:
                    seen.add(name.casefold())
                    names.append(name)
        names.sort(key=str.casefold)
        return names
    except Exception as e:  # noqa: BLE001
        logger.warning("[CATALOG-DICT] subbrand options read failed: %s", e)
        return None


def match_canonical(value: str, allowed: List[str]) -> Optional[str]:
    """Case-insensitive, trimmed membership check. Returns the CONFIGURED
    casing on match (so saved data is canonical), else None."""
    probe = str(value or "").strip().casefold()
    if not probe:
        return None
    for item in allowed:
        if item.casefold() == probe:
            return item
    return None
