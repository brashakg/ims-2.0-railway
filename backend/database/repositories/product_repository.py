"""
IMS 2.0 - Product Repository
=============================
Product and Stock data access operations
"""

from api.utils.event_time import utc_now_iso, utc_now_naive

import logging
import re
import uuid
from typing import Any, List, NamedTuple, Optional, Dict
from datetime import datetime, date, timedelta, timezone

from api.services.barcode import find_unit_by_code
from api.services.gtin import gtin_spellings
from api.utils.expiry import first_sellable_expiry
from api.utils.ist import ist_today

from .base_repository import BaseRepository

# release_sold_units_for_order(sale_mark=...) left at this: any sale of the unit.
ANY_SALE: Any = object()

logger = logging.getLogger(__name__)


def _stored_forms(barcode) -> List:
    """Every spelling of one GTIN plus its number form: a barcode saved as a
    number (036000291452 -> the int 36000291452, bson Int64 on a real
    MongoDB) is the same code, and an $in of strings never matches it."""
    spellings = gtin_spellings(barcode)
    numbers = {int(s) for s in spellings if s.isdigit()}
    return spellings + sorted(numbers)

# Sentinel for "caller did not pass is_active" so the legacy active_only
# behaviour of find_by_category is preserved byte-for-byte while new callers
# (the Catalog Manager list) can request an explicit tri-state filter
# (True = active only, False = inactive only, None = everything).
_LEGACY = object()

# Case variants of the sellable status. stock_units is written with "AVAILABLE"
# everywhere in current code, but legacy / imported rows carry lowercase forms
# and inventory.py + oracle.py already treat those as on-hand. Used by the
# guarded mark_sold so tightening it from an unguarded update cannot make a
# legacy row silently unsellable.
AVAILABLE_STATUS_VALUES = ["AVAILABLE", "available", "Available"]


def group_with_oldest_arrival(group: Dict) -> List[Dict]:
    """``group`` as a $group stage plus ``oldest``: when the oldest unit in the
    group arrived on the shelf, or None when that is unknown.

    $min skips a unit with no created_at, so 5 legacy units beside 1 received
    today read as arrived today on Aging and Alerts while Non-moving, judging
    unit by unit, called the same 5 old (audit F54). Unknown age is legacy
    stock, so old (inventory.helpers._had_the_window): one undated unit makes
    the whole group's ``oldest`` None.

    Opening stock ages from the day it was entered, like any other unit
    (owner ruling 2026-10-08): a shop's go-live stock is 0 days old on its
    first day, not unknown and not 180+.

    THE arrival rule: Aging, Alerts and Non-moving all group through here."""
    dated = {"$ifNull": ["$created_at", False]}
    return [
        {
            "$group": {
                **group,
                "oldest": {"$min": "$created_at"},
                "undated": {"$sum": {"$cond": [dated, 0, 1]}},
            }
        },
        {"$addFields": {"oldest": {"$cond": [{"$gt": ["$undated", 0]}, None, "$oldest"]}}},
    ]


class StockReleaseResult(NamedTuple):
    """Outcome of a stock release (order cancel / DRAFT line removal).

    `incomplete` is the half that used to be missing: a mid-loop write failure
    returned a PARTIAL list that was indistinguishable from a clean run, so the
    caller reported success while units stayed SOLD against a CANCELLED order.
    Callers must OR `incomplete` into whatever failure flag they persist.
    """

    released: List[str]
    incomplete: bool


class ProductRepository(BaseRepository):
    """Repository for Product operations"""

    # THE TILL'S RULE (the default, and what POS, goods receipt, the command
    # palette, Returns and QuickShare get): every whitespace token must START
    # one of SEARCH_FIELDS -- or, in WORD_SEARCH_FIELDS, any word of it, so
    # the till and the counter lookup find "Air Optix", "Acuvue Oasys" and
    # "Ray Ban Aviator" (owner-approved 2026-10-08). `name` is the minted
    # title the till card shows (it carries the shape: "Ray-Ban RB3025
    # Aviator Sunglasses"); a SUNGLASS/FRAME's spine model is its model_no,
    # so its model_name and a lens's subbrand ("Acuvue") are searched where
    # they live. The codes (sku, variant, barcode) keep matching from their
    # start; `barcode` is the Catalog Manager scanner passthrough. Not the
    # wide rule: that crowds a 24-result strip ('ray' is inside 'Gray').
    WORD_SEARCH_FIELDS = (
        "brand", "model", "name", "attributes.model_name", "attributes.subbrand",
    )
    SEARCH_FIELDS = WORD_SEARCH_FIELDS + ("sku", "variant", "barcode")
    # Main's till rule before 2026-10-08: every word STARTS one of these.
    # What it finds is listed first, in main's order (search_products).
    LEGACY_SEARCH_FIELDS = ("brand", "model", "sku", "variant", "barcode")
    # The maker's GTIN (attributes.gtin, where Manage Barcode now writes it,
    # or the legacy top-level gtin) is NOT a prefix field here: the till finds
    # it only on the EXACT, complete code (_till_query), so '890' never lists
    # every Indian-made product.
    TILL_GTIN_FIELDS = ("attributes.gtin", "gtin")

    # THE WIDE RULE, opt-in (`anywhere=True`; the purchase-order product box,
    # audit F21). NAME fields match ANYWHERE and ignore spaces/hyphens: the
    # model number off a vendor's list is the END of 'CA 8895', Ray-Ban is
    # typed 'ray ban' or 'rayban', and the colour words live under attributes
    # (every colour key product_master stores; the watch dial is spelt both
    # ways there). CODE fields match from their START -- a scanned barcode,
    # a typed SKU or the manufacturer's GTIN off the box is its beginning.
    # Each word also takes the till's own clause (_product_search_query), so
    # the wide rule keeps every row the till finds -- the minted title, model
    # name and sub-brand by their word starts only: 'sgray' is not inside
    # 'Sunglasses - Gray'.
    NAME_SEARCH_FIELDS = (
        "brand",
        "model",
        "color",
        "attributes.frame_color",
        "attributes.temple_color",
        "attributes.lens_colour",
        "attributes.tint",
        "attributes.colour_name",
        "attributes.dial_color",
        "attributes.dial_colour",
        "attributes.body_colour",
        "attributes.belt_colour",
    )
    CODE_SEARCH_FIELDS = ("sku", "variant", "barcode", "attributes.gtin", "gtin")

    @property
    def entity_name(self) -> str:
        return "Product"

    @property
    def id_field(self) -> str:
        return "product_id"

    def create(self, data: Dict, *, raise_on_duplicate: bool = False) -> Optional[Dict]:
        created = super().create(data, raise_on_duplicate=raise_on_duplicate)
        if created is not None:
            from api.services.cache import invalidate_product_lists

            invalidate_product_lists()
        return created

    def update_if(self, id: str, expected: Dict, data: Dict) -> bool:
        saved = super().update_if(id, expected, data)
        if saved:
            from api.services.cache import invalidate_product_lists

            invalidate_product_lists()
        return saved

    def update(self, id: str, data: Dict, *, expected: Optional[Dict] = None) -> bool:
        """BaseRepository.update, plus: a write that switches the product on
        stamps `switched_on_at`. A provisional buy (ruling 13) is born
        inactive and keeps `provisional` for good, so this stamp is how
        reorder_policy.discontinued() tells 'not switched on yet' from
        'switched on, sold, switched off'. Every spine door that writes
        is_active (catalog drawer, PUT /products, /products/master) writes
        through here. An optional preimage fences the write without bypassing
        these stamps or cache invalidation; database failures still raise on
        that conditional path rather than masquerading as a lost race."""
        if "attributes.gtin" in data or "attributes" in data or "barcode" in data:
            # A failed catalogue CAS may compensate its own barcode write.
            # Every later billing-product barcode write takes ownership so
            # that compensation cannot undo the later editor's code.
            data.setdefault("_gtin_write_token", uuid.uuid4().hex)
        if data.get("is_active") is True:
            data["switched_on_at"] = datetime.now(timezone.utc)
        if "updated_by" not in data and "edited_at" not in data:
            # NOT a catalogue edit (every edit door writes updated_by through
            # api.services.catalog_list.edit_stamp), yet this write moves
            # updated_at. A product last edited before edited_at existed
            # keeps that edit's moment, so the write cannot make it read as
            # edited now (catalog_list.LAST_EDITED_AT). One read, fail-soft.
            try:
                doc = self.find_by_id(id) or {}
                if doc.get("updated_by") and not doc.get("edited_at") and doc.get("updated_at"):
                    data["edited_at"] = doc["updated_at"]
            except Exception:  # noqa: BLE001 -- the write itself stands
                pass
        saved = (
            super().update_if(id, expected, data)
            if expected is not None else super().update(id, data)
        )
        if saved:
            from api.services.cache import invalidate_product_lists

            invalidate_product_lists()
        return saved

    def find_by_sku(self, sku: str) -> Optional[Dict]:
        return self.find_one({"sku": sku})

    def find_by_identity_key(self, identity_key: str) -> Optional[Dict]:
        """Find a product by its brand+model+colour identity (Hub Phase 1
        duplicate guard). Returns None for a blank key."""
        if not identity_key:
            return None
        return self.find_one({"identity_key": identity_key})

    def find_by_barcode(
        self,
        barcode: str,
        exclude_product_id: Optional[str] = None,
        *,
        live_only: bool = False,
        strict: bool = False,
    ) -> Optional[Dict]:
        """Find the product holding this manufacturer barcode (Hub Phase 1
        duplicate guard + the create and edit doors' uniqueness check). It can
        live in `barcode` or in the `gtin` attribute (what Manage Barcode and the
        Add Product form write), so both are read, in every spelling of the one
        GTIN (a UPC-A and its 13-digit form are one code). None for a blank
        value. `exclude_product_id` is excluded IN the query: a find_one that
        returned the product being edited would hide another holder.
        `live_only`: archived rows (deleted_at set) are no holder, filtered IN
        the query (Restore). `strict`: a read error raises instead of reading
        as "no holder"."""
        spellings = _stored_forms(barcode)
        if not spellings:
            return None
        query: Dict = {
            "$or": [
                {"barcode": {"$in": spellings}},
                {"attributes.gtin": {"$in": spellings}},
            ]
        }
        if exclude_product_id:
            query["product_id"] = {"$ne": exclude_product_id}
        if live_only:
            query["deleted_at"] = None
        if strict:
            return self._clean_id(self.collection.find_one(query))
        return self.find_one(query)

    def find_twin_by_barcode(
        self,
        barcode: str,
        exclude_product_id: Optional[str] = None,
        *,
        live_only: bool = False,
    ) -> Optional[Dict]:
        """A catalog_products twin holding this manufacturer barcode that is
        not `exclude_product_id`'s own (a spine id, or a spineless twin's id).
        The bulk import writes a twin with no spine, and the Shopify push sends
        a twin's gtin as its variant barcode, so the one-holder rule reads twins
        too: every field a twin carries a barcode in (the gtin attribute, its
        top-level projection, the legacy barcode), in every spelling. A
        spine's own twin is the one keyed on its id or pim_product_id -- never
        one that merely shares its sku (an unrelated review-queue twin can).
        `live_only`: an archived twin is no holder (filtered IN the query). A
        read error raises (the raw collection)."""
        spellings = _stored_forms(barcode)
        db = getattr(self.collection, "database", None)
        if not spellings or db is None:
            return None
        query: Dict = {
            "$or": [
                {field: {"$in": spellings}}
                for field in ("attributes.gtin", "gtin", "barcode")
            ]
        }
        if exclude_product_id:
            own = self.find_by_id(exclude_product_id) or {}
            ids = [exclude_product_id, own.get("pim_product_id")]
            query["id"] = {"$nin": [i for i in ids if i]}
        if live_only:
            query["deleted_at"] = None
        return db["catalog_products"].find_one(query)

    def _category_filter(
        self,
        category: str,
        is_active: Optional[bool],
        created_by: Optional[str] = None,
    ) -> Dict:
        filter = {"category": category}
        if is_active is not None:
            filter["is_active"] = is_active
        if created_by:
            filter["created_by"] = created_by
        return filter

    def find_by_category(
        self,
        category: str,
        active_only: bool = True,
        *,
        is_active=_LEGACY,
        created_by: Optional[str] = None,
        skip: int = 0,
        limit: int = 100,
        strict: bool = False,
    ) -> List[Dict]:
        # Legacy contract preserved: active_only=True -> is_active True filter,
        # active_only=False -> no filter. The keyword-only `is_active` tri-state
        # (True/False/None) wins when passed explicitly (Catalog Manager).
        # `created_by` (cataloguer attribution) is an additive equality filter;
        # None (the default) preserves the pre-existing query byte-for-byte.
        if is_active is _LEGACY:
            is_active = True if active_only else None
        return self.find_many(
            self._category_filter(category, is_active, created_by),
            sort=[("brand", 1), ("model", 1)],
            skip=skip,
            limit=limit,
            strict=strict,
        )

    def count_by_category(
        self,
        category: str,
        *,
        is_active: Optional[bool] = True,
        created_by: Optional[str] = None,
        strict: bool = False,
    ) -> int:
        return self.count(self._category_filter(category, is_active, created_by), strict=strict)

    def _brand_filter(
        self,
        brand: str,
        category: Optional[str],
        is_active: Optional[bool],
        created_by: Optional[str] = None,
    ) -> Dict:
        filter: Dict = {"brand": brand}
        if is_active is not None:
            filter["is_active"] = is_active
        if category:
            filter["category"] = category
        if created_by:
            filter["created_by"] = created_by
        return filter

    def find_by_brand(
        self,
        brand: str,
        category: str = None,
        *,
        is_active: Optional[bool] = True,
        created_by: Optional[str] = None,
        skip: int = 0,
        limit: int = 100,
        strict: bool = False,
    ) -> List[Dict]:
        return self.find_many(
            self._brand_filter(brand, category, is_active, created_by),
            sort=[("model", 1)],
            skip=skip,
            limit=limit,
            strict=strict,
        )

    def count_by_brand(
        self,
        brand: str,
        category: str = None,
        *,
        is_active: Optional[bool] = True,
        created_by: Optional[str] = None,
        strict: bool = False,
    ) -> int:
        return self.count(self._brand_filter(brand, category, is_active, created_by), strict=strict)

    def _search_extra_filter(
        self,
        category: Optional[str],
        is_active: Optional[bool],
        created_by: Optional[str] = None,
    ) -> Dict:
        filter: Dict = {}
        if is_active is not None:
            filter["is_active"] = is_active
        if category:
            filter["category"] = category
        if created_by:
            filter["created_by"] = created_by
        return filter

    def _product_search_query(self, text: str, extra: Dict, till: bool = True) -> Dict:
        """The WIDE product search query -- shared by the list and its count
        so the two can never drift. Each word's $or holds the till's own
        clause for it, so it is a superset of the till's rule (outside a query
        of nothing but hyphens, which lists nothing); till=False leaves that
        clause out, which is main's wide rule (the box's second tier).
        ponytail: unanchored regex scans the collection; fine at catalogue
        size, a text index if it ever is not."""
        clauses = []
        for tok in (text or "").split():
            letters = [c for c in tok if c != "-"]
            if not letters:
                # A lone hyphen ('ray - ban') is spacing, not a word to match.
                continue
            name = {
                "$regex": r"[\s\-]*".join(re.escape(c) for c in letters),
                "$options": "i",
            }
            # A code still matches from its start; past main's tier
            # (till=False) its hyphens are ignored too, so 'SGRAY' finds a
            # readable SKU SG-RAYBAN-RB3025-001 (owner ruling 2026-09-28, D5).
            code = {
                "$regex": "^" + (name["$regex"] if till else re.escape(tok)),
                "$options": "i",
            }
            ors = [{f: code} for f in self.CODE_SEARCH_FIELDS]
            ors += [{f: name} for f in self.NAME_SEARCH_FIELDS]
            if till:
                ors.append(self._search_token(tok, self.SEARCH_FIELDS))
            clauses.append({"$or": ors})
        if not clauses:
            # Nothing but hyphens and spaces ('--'): nothing to look for, so
            # no product -- not the whole catalogue.
            return {"_id": {"$in": []}}
        if extra:
            clauses.append(extra)
        return {"$and": clauses}

    def _till_query(
        self, text: str, extra: Dict, fields=None, word_fields=None
    ) -> Dict:
        """THE till's query: every word matches one of `fields` (default
        SEARCH_FIELDS) by the word rule (_search_query; word_fields as there),
        or the whole text, through the one GTIN normaliser, IS a stored maker's
        GTIN (any spelling of that one code; never a prefix of one)."""
        words = self._search_query(
            text, list(fields or self.SEARCH_FIELDS), extra, word_fields=word_fields
        )
        spellings = gtin_spellings(text)
        if not spellings:
            return words
        code: Dict = {
            "$or": [{f: {"$in": spellings}} for f in self.TILL_GTIN_FIELDS]
        }
        return {"$or": [words, {"$and": [code, extra]} if extra else code]}

    def search_products(
        self,
        query: str,
        category: str = None,
        *,
        is_active: Optional[bool] = True,
        created_by: Optional[str] = None,
        skip: int = 0,
        limit: int = 100,
        anywhere: bool = False,
        strict: bool = False,
    ) -> List[Dict]:
        extra = self._search_extra_filter(category, is_active, created_by)
        # Main's results come FIRST, in main's order, then what the new rule
        # adds -- so no page (the till's 24, the box's 20, a page of one) ever
        # loses a result main listed: an exact SKU, a scan, a 'Ray-Ban' behind
        # thirty 'Gunmetal Gray' frames for 'ray', or a model behind a title
        # word. Tier 1 is main's till rule; the box's tier 2 is main's wide
        # rule (main listed its till hits, then its wide ones). Every tier
        # sits inside search_products_filter, the query count_search_products
        # counts ('  ' is everything to the till, nothing to the wide rule).
        tiers = [
            self._till_query(query, extra, self.LEGACY_SEARCH_FIELDS, word_fields=())
        ]
        if anywhere:
            tiers.append(self._product_search_query(query, extra, till=False))
        return self.find_ranked(
            self.search_products_filter(
                query, category, is_active=is_active, created_by=created_by, anywhere=anywhere
            ),
            tiers,
            skip=skip,
            limit=limit,
            strict=strict,
        )

    def search_products_filter(
        self,
        query: str,
        category: str = None,
        *,
        is_active: Optional[bool] = True,
        created_by: Optional[str] = None,
        anywhere: bool = False,
    ) -> Dict:
        """THE filter search_products lists and count_search_products counts --
        one builder, so a list, its total and the counter stock lookup's total
        (which ORs it into a wider query) can never disagree."""
        extra = self._search_extra_filter(category, is_active, created_by)
        if anywhere:
            return self._product_search_query(query, extra)
        return self._till_query(query, extra)

    def count_search_products(
        self,
        query: str,
        category: str = None,
        *,
        is_active: Optional[bool] = True,
        created_by: Optional[str] = None,
        anywhere: bool = False,
        strict: bool = False,
    ) -> int:
        return self.count(
            self.search_products_filter(
                query, category, is_active=is_active, created_by=created_by, anywhere=anywhere
            ),
            strict=strict,
        )

    def cataloguer_stats(self) -> List[Dict]:
        """Per-creator cataloguing rollup (attribution feature).

        Groups the products collection by `created_by`, excluding rows with no
        creator (legacy/system-seeded docs). Returns one row per cataloguer:
          {_id: user_id, name: best created_by_name seen (or None),
           created_count, last_created_at}
        sorted by created_count desc. Fail-soft [] via aggregate()."""
        pipeline = [
            {"$match": {"created_by": {"$nin": [None, "", "system", "SYSTEM"]}}},
            {
                "$group": {
                    "_id": "$created_by",
                    # $max ignores missing values, so any doc that carries the
                    # display name wins over older docs that lack it.
                    "name": {"$max": "$created_by_name"},
                    "created_count": {"$sum": 1},
                    "last_created_at": {"$max": "$created_at"},
                }
            },
            {"$sort": {"created_count": -1, "_id": 1}},
        ]
        return self.aggregate(pipeline)

    def update_price(
        self, product_id: str, mrp: float, offer_price: float, updated_by: str
    ) -> bool:
        if offer_price > mrp:
            raise ValueError("Offer price cannot exceed MRP")
        return self.update(
            product_id,
            {
                "mrp": mrp,
                "offer_price": offer_price,
                "price_updated_at": utc_now_naive(),
                "price_updated_by": updated_by,
            },
        )

    def get_brands(self, category: str = None) -> List[str]:
        filter = {"is_active": True}
        if category:
            filter["category"] = category
        pipeline = [
            {"$match": filter},
            {"$group": {"_id": "$brand"}},
            {"$sort": {"_id": 1}},
        ]
        return [r["_id"] for r in self.aggregate(pipeline)]

    def get_tags(self, prefix: str = None, limit: int = 200) -> List[str]:
        """Distinct normalised product tags (step-12 autocomplete backbone).

        Optional case-insensitive `prefix` narrows for typeahead. Tags are
        already stored lowercased; we unwind the `tags` array and group."""
        match: Dict = {"is_active": True, "tags": {"$exists": True, "$ne": []}}
        pipeline: List[Dict] = [
            {"$match": match},
            {"$unwind": "$tags"},
        ]
        if prefix:
            safe = re.escape(str(prefix).strip().lower())
            pipeline.append({"$match": {"tags": {"$regex": f"^{safe}"}}})
        pipeline += [
            {"$group": {"_id": "$tags", "count": {"$sum": 1}}},
            {"$sort": {"count": -1, "_id": 1}},
            {"$limit": int(limit)},
        ]
        return [r["_id"] for r in self.aggregate(pipeline)]


class StockRepository(BaseRepository):
    """Repository for Stock Unit operations"""

    @property
    def entity_name(self) -> str:
        return "StockUnit"

    @property
    def id_field(self) -> str:
        return "stock_id"

    def find_by_barcode(self, barcode: str) -> Optional[Dict]:
        try:
            return self._clean_id(find_unit_by_code(self.collection, barcode))
        except Exception as e:  # noqa: BLE001 -- same fail-soft as find_one
            print(f"Error finding {self.entity_name}: {e}")
            return None

    def find_by_product_store(self, product_id: str, store_id: str) -> List[Dict]:
        return self.find_many(
            {"product_id": product_id, "store_id": store_id, "status": "AVAILABLE"}
        )

    # E3 item-event ledger: statuses that are explicitly NOT sellable on-hand
    # (mirrors api.services.item_events.EXCLUDED_STATUSES). A unit in any of
    # these states can never be counted as sellable POS stock.
    EXCLUDED_STATUSES = [
        "QUARANTINED",
        "UNDER_AUDIT",
        "BLIND_COUNT",
        "TRANSFERRED",
        "SOLD",
        "VOID",
        "DAMAGED",
        "RTV",
    ]

    # ======================================================================
    # F2 (patient-safety / compliance): the EXPIRY FLOOR
    # ======================================================================
    # Contact lenses / solutions carry `expiry_date`, stamped at GRN and
    # persisted by add_stock as an ISO date STRING (date.isoformat(), e.g.
    # "2026-05-30") -- see find_expiring below. EVERY other unit (frames,
    # sunglasses, accessories, watches...) carries NO expiry_date at all.
    #
    # Before this guard a past-dated unit was fully sellable AND, because the
    # FEFO claim sorted expiry ASCENDING with no floor, it was dispensed FIRST:
    # POS handed out the MOST-expired lens on the shelf, silently.
    #
    # THE ONE INVARIANT THAT MATTERS HERE: a unit that does not carry an
    # expiry_date must be COMPLETELY UNAFFECTED. Hence every filter below is
    # built as an $or whose FIRST branch is "undated" -- a frame matches that
    # branch and is never hidden, never re-sorted, never re-counted.
    #
    # ONLY a value we can actually PARSE may take stock off the shelf. A raw
    # string $gte is not a date comparison, it is a lexicographic one, and on the
    # real data shapes it is WRONG IN BOTH DIRECTIONS (panel must-fix 8):
    #   "15-08-2027" (a valid FUTURE date, DD-MM-YYYY) sorts BELOW "2026-08-09",
    #       so real in-date stock went dark while the counter was told it was
    #       "PAST THEIR EXPIRY DATE";
    #   "31/12/2025" (genuinely EXPIRED) sorts ABOVE it, so it stayed sellable.
    # The GRN door (vendors.py) validates the field with nothing but a whitespace
    # strip, so both shapes are accepted today.
    #
    # So the floor now only bites on a CANONICAL ISO value (^YYYY-MM-DD). Every
    # other shape -- missing, null, blank, malformed string, or a legacy BSON
    # datetime -- passes through as SELLABLE with a warning at the scan door.
    # That makes the fail-soft direction CONSISTENT: when we cannot interpret the
    # value we never false-block the counter. The real fix for the malformed
    # shapes is normalisation AT INGEST (see the note on _ISO_DATE_RE below).
    _ISO_DATE_RE = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}"

    @staticmethod
    def _expiry_floor_iso() -> str:
        """The earliest still-sellable expiry as an ISO date string:
        utils.expiry.first_sellable_expiry, i.e. IST TOMORROW (owner ruling
        2026-11-01: a lens is expired on its expiry date itself).

        IST (not UTC): the box runs UTC, so between 00:00-05:30 IST a naive
        date.today() is still YESTERDAY -- a lens would stay sellable for the
        first 5.5 hours of the day it expired.
        """
        try:
            return first_sellable_expiry().isoformat()
        except Exception:  # noqa: BLE001 -- clock helper must never break a sale
            return first_sellable_expiry(date.today()).isoformat()

    @staticmethod
    def _expiry_floor_datetime() -> datetime:
        """The earliest still-sellable expiry at midnight as a NAIVE datetime --
        the floor for BSON date-typed expiry values.

        Deliberately the same day the ISO floor represents, and deliberately
        the same rule inventory.partition_by_expiry uses (utils.expiry: a unit
        expiring TODAY is expired). The two surfaces must agree about a given
        lens or staff see it quarantined on the Contact Lens screen while the
        till dispenses it.
        """
        try:
            d = first_sellable_expiry()
        except Exception:  # noqa: BLE001
            d = first_sellable_expiry(date.today())
        return datetime(d.year, d.month, d.day)

    @classmethod
    def _not_expired_or(cls) -> List[Dict]:
        """$or branches selecting every unit that is NOT past its expiry.

        FOUR branches, one per storage shape, so each comparison only ever runs
        against a value of the type it can actually compare:
          1. undated -- missing, null, or blank            -> ALWAYS sellable
          2. malformed STRING (not ^YYYY-MM-DD)            -> unreadable, so
             allowed through rather than silently hidden (fail-open)
          3. canonical ISO string on/after IST today       -> still in date
          4. BSON date-typed value on/after IST midnight   -> still in date

        Branch ORDER matters: the two branches that perform NO comparison come
        first, so a non-comparable value short-circuits before any $gte is
        evaluated. A raw $gte reached first raises TypeError inside
        MockCollection, BaseRepository.count swallows it and returns 0, and
        EVERY unit for that product+store disappears -- including the undated
        frames beside it. (MockCollection is also type-guarded now, but the
        ordering is the belt to that braces.)

        Branch 4 is the correction to treating every non-string as
        uninterpretable: inventory._parse_expiry reads BSON dates natively and
        buckets a past one as EXPIRED, so selling it here made the CL screen and
        the till contradict each other about the same physical lens. Whatever
        partition_by_expiry calls EXPIRED is now unclaimable.
        """
        return [
            {"expiry_date": {"$in": [None, ""]}},
            {"expiry_date": {"$type": "string", "$not": {"$regex": cls._ISO_DATE_RE}}},
            {
                "expiry_date": {
                    "$type": "string",
                    "$regex": cls._ISO_DATE_RE,
                    "$gte": cls._expiry_floor_iso(),
                }
            },
            {"expiry_date": {"$type": "date", "$gte": cls._expiry_floor_datetime()}},
        ]

    @classmethod
    def is_iso_expiry(cls, value) -> bool:
        """True when `value` is a canonical ^YYYY-MM-DD string -- i.e. the only
        shape the expiry floor is allowed to act on."""
        return bool(isinstance(value, str) and re.match(cls._ISO_DATE_RE, value))

    def sellable_filter(self, product_id: str, store_id: str) -> Dict:
        """Canonical 'what POS may actually sell' query for one product+store:
        AVAILABLE status AND not past its expiry date."""
        return {
            "product_id": product_id,
            "store_id": store_id,
            "status": "AVAILABLE",
            "$or": self._not_expired_or(),
        }

    def find_available(self, product_id: str, store_id: str) -> int:
        # The sellable-stock count for the POS path. The positive AVAILABLE match
        # already excludes every E3 non-sellable status (QUARANTINED /
        # UNDER_AUDIT / BLIND_COUNT / TRANSFERRED / SOLD / VOID / DAMAGED / RTV),
        # since none of those equals "AVAILABLE" -- this is the E3 rollup-
        # exclusion guarantee (intent #4 / #12). A quarantined or under-audit
        # unit therefore drops out of POS sellable on-hand immediately.
        #
        # F2: an EXPIRED dated unit is likewise not sellable on-hand. Units with
        # no expiry_date (frames etc.) match the undated $or branch and are
        # counted exactly as before.
        return self.count(self.sellable_filter(product_id, store_id))

    def count_expired(self, product_id: str, store_id: str) -> int:
        """How many AVAILABLE units for this product+store the expiry floor is
        holding back (F2's visible bucket -- expired stock is QUARANTINED FROM
        SALE, never silently deleted).

        Derived as (AVAILABLE total) - (sellable) rather than as its own query,
        so the two buckets ALWAYS reconcile: any AVAILABLE unit that find_available
        does not count shows up here. A product with no dated units always
        returns 0, and so does one whose dates are unreadable -- those are
        SELLABLE now (see _not_expired_or branch 3), so counting them here would
        be a lie in the other direction.
        """
        try:
            total = self.count(
                {"product_id": product_id, "store_id": store_id, "status": "AVAILABLE"}
            )
        except Exception:  # noqa: BLE001
            return 0
        return max(total - self.find_available(product_id, store_id), 0)

    def find_low_stock(self, store_id: str, threshold: int = 5) -> List[Dict]:
        # One stock_units row == one physical unit. Legacy rows have no
        # `quantity` field, so summing `$quantity` raw yields 0 and every
        # product looks out-of-stock. $ifNull treats a missing quantity as 1.
        pipeline = [
            {"$match": {"store_id": store_id, "status": "AVAILABLE"}},
            {
                "$group": {
                    "_id": "$product_id",
                    "quantity": {"$sum": {"$ifNull": ["$quantity", 1]}},
                }
            },
            {"$match": {"quantity": {"$lte": threshold}}},
            {"$sort": {"quantity": 1}},
        ]
        return self.aggregate(pipeline)

    def find_expiring(self, store_id: str, days: int = 30) -> List[Dict]:
        # expiry_date is persisted as an ISO date string (date.isoformat(),
        # e.g. "2026-05-30") by add_stock, NOT a BSON datetime. Datetime $gte/
        # $lte bounds never match a string field in Mongo (BSON type-bracketing),
        # which is why this returned 0. Compare string-vs-string with date-only
        # ISO bounds, mirroring how /contact-lenses/expiry-status parses these
        # values. ISO date strings sort lexicographically the same as
        # chronologically. The window is IST days 1..N (utils.expiry): the
        # expiry day itself is EXPIRED, so the floor is the till's own floor.
        lower = self._expiry_floor_iso()
        upper = (ist_today() + timedelta(days=days)).isoformat()
        return self.find_many(
            {
                "store_id": store_id,
                "expiry_date": {"$lte": upper, "$gte": lower},
                "status": "AVAILABLE",
            }
        )

    def reserve_stock(self, stock_id: str) -> bool:
        return self.update(
            stock_id, {"status": "RESERVED", "reserved_at": utc_now_naive()}
        )

    def release_stock(self, stock_id: str) -> bool:
        return self.update(stock_id, {"status": "AVAILABLE", "reserved_at": None})

    def read_unit(self, stock_id: str) -> Optional[Dict]:
        """One unit by stock_id, or None when there is no such unit. A database
        error RAISES: BaseRepository.find_by_id reports it as "no such unit",
        and a sale must tell "try again" from "not in the stock records"."""
        return self._clean_id(self.collection.find_one({self.id_field: stock_id}))

    def mark_sold(
        self,
        stock_id: str,
        order_id: str,
        store_id: Optional[str] = None,
        product_ids=None,
        claim_op: Optional[str] = None,
    ) -> bool:
        """Flip ONE SPECIFIC unit AVAILABLE -> SOLD (barcode-scan POS path).

        F7: this used to be an UNGUARDED update() -- it happily re-sold a unit
        that was already SOLD / TRANSFERRED / QUARANTINED / DAMAGED / RTV / VOID
        and OVERWROTE its prior sale lineage (order_id / sold_at), so the earlier
        sale's unit could never be traced or returned. It is now an ATOMIC
        GUARDED update keyed on status (same pattern as claim_for_transfer):
        the unit must still be AVAILABLE **and** not past its expiry date, else
        NOTHING is written and False is returned. The caller (POS) must surface
        that as a real error -- never a silent success.

        The status match accepts the CASE VARIANTS of AVAILABLE. Turning an
        unguarded update into an exact-equality guard would otherwise make a
        legacy lowercase `available` row silently unsellable through this door
        (inventory.py / oracle.py already treat those as on-hand). Deliberately
        NOT widened to `in_stock`: that is a different status token which neither
        this method nor claim_one_available ever sold before, so accepting it
        here would be a NEW behaviour change rather than a regression fix.

        `store_id` / `product_ids` (every id the line's product goes by) bind
        the write to what the caller checked: a transfer can land the unit at
        another shop between that check and this write, so a sale door passes
        both and the shop that billed the unit is the shop that gives it up.

        `claim_op`: the operation taking the unit, stamped in the same write.
        A claim that wrote but lost its reply reads as a refusal; only this
        stamp tells it from another press's claim, so only this operation
        gives it back (release_sold_units_for_order(claim_op=...)).
        """
        flt: Dict = {
            "stock_id": stock_id,
            "status": {"$in": AVAILABLE_STATUS_VALUES},
            "$or": self._not_expired_or(),
        }
        if store_id:
            flt["store_id"] = store_id
        if product_ids:
            flt["product_id"] = {"$in": list(product_ids)}
        try:
            doc = self.collection.find_one_and_update(
                flt,
                {
                    "$set": {
                        "status": "SOLD",
                        "sold_at": utc_now_naive(),
                        "order_id": order_id,
                        "claim_op": claim_op,
                        "sale_mark": uuid.uuid4().hex,
                    }
                },
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[STOCK] mark_sold(%s) failed: %s", stock_id, exc)
            return False
        return doc is not None

    def release_sold_units_for_order(
        self,
        order_id: str,
        *,
        product_id: Optional[str] = None,
        stock_id: Optional[str] = None,
        exclude_stock_ids=None,
        limit: Optional[int] = None,
        reason: str = "ORDER_CANCELLED",
        claim_op: Optional[str] = None,
        sale_mark: Any = ANY_SALE,
    ) -> "StockReleaseResult":
        """Flip units still SOLD against `order_id` back to AVAILABLE. Returns
        ``StockReleaseResult(released=[stock_ids], incomplete=bool)`` -- the
        stock-side UNDO of a sale that never happened (order cancelled / a DRAFT
        line removed).

        IDEMPOTENT BY CONSTRUCTION: each unit is claimed with an ATOMIC
        find_one_and_update whose filter requires status=="SOLD" AND
        order_id==this order. The very same write clears `order_id`, so the
        unit can never match again -- a retried / double cancel reactivates
        NOTHING (and a concurrent return-restock can never double-count it).
        That property is what makes a RE-RUN safe after a partial failure.

        `incomplete` is TRUE when a write failed mid-loop (panel must-fix 4).
        This used to `break` and return the partial list indistinguishably from
        a clean run, so the caller reported the cancel as a success while units
        stayed SOLD against a CANCELLED order -- silent, permanent stock loss.
        The caller MUST surface `incomplete` (see orders.cancel_order, which
        flags the order and allows a re-run).

        Lineage is preserved, not overwritten: the stale sale attribution
        (order_id / sold_at / sold_to_customer_id) is CLEARED so an AVAILABLE
        unit no longer "answers to" a cancelled order, while
        prior_sold_order_id / released_from_order_id keep the audit trail
        (mirrors returns._reactivate_original_unit).

        Targeting (panel must-fix 5):
          * `stock_id`  -- release THAT EXACT unit. Required for a removed DRAFT
            line that named its own serial: releasing an arbitrary unit of the
            same product leaves the customer holding a serial the system shows
            AVAILABLE (double-sellable) while a frame sitting on the shelf reads
            SOLD. Never guess when the line told us the answer.
          * `product_id` + `limit` -- the FIFO fallback for a line that never
            named a unit.
          * `claim_op` -- every unit that one operation claimed (mark_sold /
            claim_one_available): an edit that never saved gives back exactly
            what it took, a lost-reply claim included, never another press's.
          * `sale_mark` -- only THAT sale of the unit (the mark its SOLD write
            stamped; None = a sale stamped before marks existed). A runner
            that read the mark before a later edit sold the very piece to this
            order again matches nothing (Codex r7 P1).
          * neither -- the whole order (cancel).

        `exclude_stock_ids` protects the FIFO fallback from SERIALIZED OVERSELL:
        two lines of the same product, one of them scanned. Removing the FIFO
        line would otherwise release whichever unit matched first -- possibly the
        serial the SURVIVING line is still billing -- putting a unit the customer
        is buying back on the sellable shelf. Callers pass the stock_ids named by
        every line that remains on the order.
        """
        released: List[str] = []
        if not order_id:
            return StockReleaseResult(released, False)
        flt: Dict = {"order_id": order_id, "status": "SOLD"}
        if claim_op:
            flt["claim_op"] = claim_op
        if sale_mark is not ANY_SALE:
            flt["sale_mark"] = sale_mark
        if stock_id:
            flt["stock_id"] = stock_id
        elif exclude_stock_ids:
            keep = [str(s) for s in exclude_stock_ids if s]
            if keep:
                flt["stock_id"] = {"$nin": keep}
        if product_id:
            flt["product_id"] = product_id
        # Hard bound so a misbehaving collection can never spin forever; no real
        # order has 500 serialized units. An explicit stock_id targets exactly
        # that unit, so the caller must sweep any REMAINING quantity separately
        # (a qty>1 line consumes the named unit once and FIFO-allocates the
        # rest on the way in -- see orders._release_line_units).
        if stock_id:
            max_units = 1
        elif limit is None:
            max_units = 500
        else:
            max_units = max(int(limit), 0)
        incomplete = False
        for _ in range(min(max_units, 500)):
            try:
                doc = self.collection.find_one_and_update(
                    dict(flt),
                    {
                        "$set": {
                            "status": "AVAILABLE",
                            "order_id": None,
                            "sold_at": None,
                            "sold_to_customer_id": None,
                            "reserved_at": None,
                            "prior_sold_order_id": order_id,
                            "released_from_order_id": order_id,
                            "release_reason": reason,
                            "released_at": utc_now_iso(),
                        }
                    },
                )
            except Exception as exc:  # noqa: BLE001
                # A write failed: units may still be SOLD against a cancelled
                # order. Report it -- do NOT return a partial list as success.
                logger.error(
                    "[STOCK] release_sold_units_for_order(%s) write failed after "
                    "%d unit(s): %s -- remaining units may be STRANDED SOLD",
                    order_id,
                    len(released),
                    exc,
                )
                incomplete = True
                break
            if not doc:
                break
            sid = doc.get("stock_id") or doc.get("_id")
            if sid:
                released.append(str(sid))
        self._unsell(order_id)
        return StockReleaseResult(released, incomplete)

    def _unsell(self, order_id: str) -> None:
        """S4: a piece a supplier bill trued up while sold comes back at what
        was paid (product_cost.unsell). Every piece this order ever released,
        not only this call's: a re-run after a crash between the release and
        this finishes it (unsell is exactly-once per piece). Fail-soft: the
        stock release stands; the log names what was not re-costed."""
        db = getattr(self.collection, "database", None)
        if db is None:
            return
        try:
            from api.services import product_cost

            ids = [u["stock_id"] for u in self.collection.find(
                {"released_from_order_id": order_id}, {"_id": 0, "stock_id": 1}) if u.get("stock_id")]
            if ids:
                product_cost.unsell(db, ids, utc_now_iso())
        except Exception:  # noqa: BLE001
            logger.error("[STOCK] order %s released, its pieces' cost NOT re-averaged (product_cost.unsell)",
                         order_id, exc_info=True)

    def sold_unit_ids(self, order_id: str, product_id: str, exclude=(), limit: int = 1) -> List[str]:
        """Which units this order holds of a product: the names an edit writes
        down before it frees a line that never named one, so its recovery
        re-runs by name. A read fault raises: the caller refuses, unchanged."""
        flt: Dict = {"order_id": order_id, "status": "SOLD", "product_id": product_id}
        if exclude:
            flt["stock_id"] = {"$nin": [str(s) for s in exclude]}
        rows = self.collection.find(flt, {"_id": 0, "stock_id": 1}).limit(max(int(limit), 0))
        return [str(r["stock_id"]) for r in rows if r.get("stock_id")]

    def sale_marks(self, order_id: str, stock_ids) -> Dict[str, Optional[str]]:
        """{stock_id: sale_mark} for those of `stock_ids` SOLD to this order now
        (None: sold before marks existed). A read fault raises."""
        ids = [str(s) for s in stock_ids or [] if s]
        if not ids:
            return {}
        rows = self.collection.find({"order_id": order_id, "status": "SOLD", "stock_id": {"$in": ids}},
                                    {"_id": 0, "stock_id": 1, "sale_mark": 1})
        return {str(r["stock_id"]): r.get("sale_mark") for r in rows if r.get("stock_id")}

    def count_sold_units_for_order(self, order_id: str) -> int:
        """How many units are STILL SOLD against this order. Lets the cancel
        path tell "nothing to release" apart from "release did not finish", and
        makes a re-run after a partial failure verifiable."""
        if not order_id:
            return 0
        try:
            return self.count({"order_id": order_id, "status": "SOLD"})
        except Exception:  # noqa: BLE001
            return 0

    def claim_one_available(
        self,
        product_id: str,
        store_id: str,
        order_id: str,
        exclude_ids=None,
        claim_op: Optional[str] = None,
    ) -> Optional[str]:
        """Atomically claim one AVAILABLE unit for product+store and flip it
        SOLD; return its stock_id, or None when none is available. A stock
        backend error raises (fails closed) rather than reading as None.

        Concurrency-safe: a single find_one_and_update with a status="AVAILABLE"
        filter means two racing sales can NEVER claim the same physical unit (the
        loser gets the next unit or None). Replaces the old find_by_product_store
        + mark_sold check-then-act FIFO path, which let two concurrent last-unit
        sales both mark the SAME unit SOLD.

        FEFO (First-Expiry-First-Out): expirable stock (contact lenses, solutions)
        carries expiry_date stamped at GRN. The claim is TWO-PHASE:
          1. Among DATED units that are STILL IN DATE (expiry_date >= IST today)
             claim the EARLIEST expiry first (sort ascending). Dispensing
             near-expiry units first is a clinical/inventory-correctness
             requirement -- but ONLY down to today.
          2. Only when no in-date dated unit is available, fall back to the
             original unsorted claim, now restricted to units the expiry floor
             allows (undated units -- frames, sunglasses -- plus any legacy
             non-string expiry). Plain undated products behave EXACTLY as before:
             they match the first $or branch, in natural order, unsorted.
        A naive single ascending sort would pick null/undated units FIRST under
        BSON ordering (null sorts before dates), hence the two phases. Each phase
        is still one atomic find_one_and_update, so the no-double-claim contract
        is unchanged.

        F2 (patient safety): phase 1 previously had NO date floor, so the claim
        sorted expiry ASCENDING across ALL dated units and handed POS the
        MOST-EXPIRED unit first. A past-dated unit is now claimable by NEITHER
        phase -- it stays AVAILABLE-but-unsellable and is reported by
        count_expired() so staff can quarantine it.
        """
        flt = {
            "product_id": product_id,
            "store_id": store_id,
            "status": "AVAILABLE",
        }
        if exclude_ids:
            flt["stock_id"] = {"$nin": list(exclude_ids)}
        update = {
            "$set": {
                "status": "SOLD",
                "sold_at": utc_now_naive(),
                "order_id": order_id,
                "claim_op": claim_op,
                # this sale, by name: a stale release of an earlier sale of the
                # same piece to the same order cannot match it
                "sale_mark": uuid.uuid4().hex,
            }
        }
        # Phase 1 (FEFO): earliest-expiring IN-DATE unit first, ISO strings.
        # The $type + $regex gate is NOT optional: without it this raw $gte is a
        # lexicographic compare, so a genuinely EXPIRED non-ISO value like
        # "31/12/2025" sorts ABOVE today's floor and gets FEFO-dispensed AHEAD
        # of real in-date stock -- silently, because the unreadable-expiry
        # warning lives on the scan door, which a FIFO line never reaches.
        dated_flt = dict(flt)
        dated_flt["expiry_date"] = {
            "$type": "string",
            "$regex": self._ISO_DATE_RE,
            "$gte": self._expiry_floor_iso(),
        }
        try:
            doc = self.collection.find_one_and_update(
                dated_flt, update, sort=[("expiry_date", 1)]
            )
        except Exception:
            doc = None
        if not doc:
            # Phase 1b: the same FEFO ordering for BSON date-typed values, which
            # cannot be compared against a string bound.
            typed_flt = dict(flt)
            typed_flt["expiry_date"] = {
                "$type": "date",
                "$gte": self._expiry_floor_datetime(),
            }
            try:
                doc = self.collection.find_one_and_update(
                    typed_flt, update, sort=[("expiry_date", 1)]
                )
            except Exception:
                doc = None
        if not doc:
            # Phase 2: nothing in-date and dated -> claim any unit the expiry
            # floor still permits (undated, or an unreadable value we fail open
            # on rather than hide).
            undated_flt = dict(flt)
            undated_flt["$or"] = self._not_expired_or()
            # A backend error here RAISES (POS 4): None means "none on the
            # shelf", and the till must never tell a cashier that for an outage.
            doc = self.collection.find_one_and_update(undated_flt, update)
        if not doc:
            return None
        # TRACEABILITY for the fail-open path: a FIFO sale never touches the
        # scan door, so this is the only place an unreadable expiry can be
        # recorded at the moment the unit actually leaves.
        claimed_expiry = doc.get("expiry_date")
        if claimed_expiry not in (None, "") and not (
            self.is_iso_expiry(claimed_expiry)
            or isinstance(claimed_expiry, (datetime, date))
        ):
            logger.warning(
                "[STOCK] SOLD unit %s on order %s with an UNREADABLE expiry_date "
                "%r (fail-open) -- normalise this value at the GRN door",
                doc.get("stock_id") or doc.get("_id"),
                order_id,
                claimed_expiry,
            )
        return doc.get("stock_id") or doc.get("_id")

    def mark_barcode_printed(self, stock_id: str) -> bool:
        return self.update(
            stock_id, {"barcode_printed": True, "barcode_printed_at": utc_now_naive()}
        )

    def claim_for_transfer(
        self, stock_id: str, transfer_id, to_store_id
    ) -> bool:
        """Atomically flip a SPECIFIC unit AVAILABLE -> TRANSFERRED, only if it is
        still AVAILABLE. Returns False when another concurrent ship already
        claimed it. Concurrency-safe replacement for update() in the transfer-ship
        loop, which previously let two concurrent ships of the same product double-
        claim the same physical unit (find_many + update = check-then-act)."""
        try:
            doc = self.collection.find_one_and_update(
                {"stock_id": stock_id, "status": "AVAILABLE"},
                {
                    "$set": {
                        "status": "TRANSFERRED",
                        "transfer_id": transfer_id,
                        "transferred_at": utc_now_iso(),
                        "transfer_to_store_id": to_store_id,
                    }
                },
            )
        except Exception:
            return False
        return doc is not None
