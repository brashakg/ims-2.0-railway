"""
IMS 2.0 - Online-order MAPPER (Shopify order -> canonical IMS order)  [BVI Phase 3b]
====================================================================================
THE GAP this closes: the signed `/webhooks/shopify` receiver verifies + persists
a Shopify order to `webhook_inbox`, and NEXUS drains it -- but until now there was
NO single, authoritative MAPPER that turns an ingested Shopify ORDER into a
canonical IMS order so online sales flow into Orders / Finance / P&L. This is it.

DESIGN: count-once, do NOT fork.
  * The GST math + invoice-serial allocation + the hard idempotency guards already
    live in `api.services.shopify_ingest.ingest_shopify_order` (Council B10). This
    mapper REUSES that create path verbatim -- it never re-implements the line
    mapping, the inclusive GST extraction, the place-of-supply CGST/SGST/IGST split
    or the per-(store,FY) invoice counter. One create path = revenue counted ONCE.
  * On top of ingest, the mapper adds the three things Phase 3b requires that the
    raw ingest does not do:
      1. VARIANT RESOLUTION -- map each Shopify line's `variant_id` ->
         `catalog_variants` -> the IMS `sku` (then product_id), so the existing
         SKU->product-master HSN/GST resolution inside ingest fires. Fallback order:
         variant_id -> sku already on the line -> title. A pre-pass enriches the
         payload line_items in place; ingest then bills against the real SKU.
      2. CUSTOMER MATCH/CREATE -- match an IMS `customers` row by phone then email,
         else CREATE a minimal customer (channel ONLINE). The order is then stamped
         with the resolved `customer_id` so CRM / loyalty / AR see the same buyer.
      3. STATUS SYNC on re-ingest -- a replayed / updated / cancelled Shopify order
         for an EXISTING IMS order does NOT create a 2nd order; instead it UPDATES
         payment_status / fulfillment_status in place and hands the body's ONE
         lifecycle fact to online_order_status.apply_fact (orders/updated,
         orders/cancelled). The hard order-id guard in ingest already prevents the
         double-create; the mapper layers the status update on the duplicate path.

  * STORE bucket: the online channel bills under a configured store. Resolution
    order: explicit `_ims_online_store_id` on the payload -> the `shopify`
    integration config (`online_store_id`) -> ONLINE_STORE_ID env -> a SETTINGS
    value (`online_store_id`) -> the first/primary ACTIVE store -> the stable
    virtual default "BV-ONLINE-01". (shopify_ingest reads the payload field, so the
    mapper resolves the rest and stamps the payload before delegating.)

FAIL-SOFT, end to end: a bad / partial payload yields a logged SKIP result and NEVER
raises (the NEXUS drain loop must keep ticking). No DB -> the underlying ingest
SIMULATES. Every helper swallows its own errors.

PUBLIC API:
    map_shopify_order(payload, db, *, webhook_id=None, topic=None) -> dict
        Idempotently create-or-sync the IMS order for one Shopify order payload.
        Returns the ingest result dict, augmented with the resolved
        {"customer_id", "store_id"} and (on a re-ingest) {"status_synced": bool}.
"""

from __future__ import annotations

import logging
import math
import os
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .phone import normalize_indian_mobile
from ..utils.online_gst import PAYMENT_STATUS_MAP as _PAYMENT_STATUS_MAP

logger = logging.getLogger(__name__)


# Shopify financial_status -> canonical IMS payment_status now lives in the
# shared utils.online_gst.PAYMENT_STATUS_MAP (imported above as
# _PAYMENT_STATUS_MAP) so the shopify_ingest create path (_live_payment_fields)
# books off the SAME vocabulary instead of a two-entry emergency fallback.
# (Shopify: pending | authorized | partially_paid | paid | partially_refunded |
#  refunded | voided.) Anything unknown -> UNPAID (safe: it shows as a receivable).

# Shopify fulfillment_status -> canonical IMS fulfillment_status.
# (Shopify: null (unfulfilled) | partial | fulfilled | restocked.)
_FULFILLMENT_STATUS_MAP = {
    "fulfilled": "FULFILLED",
    "partial": "PARTIAL",
    "restocked": "RESTOCKED",
    "": "UNFULFILLED",
}

# The IMS order lifecycle `status` is NOT derived here: a body reduces to one
# fact (online_order_status.order_fact) and the ONE transition table decides.

# Money-panel P1 follow-up: bounded retry count for _sync_existing_order_status's
# snapshot-conditional money write. A single miss-and-give-up on a racing staff
# add_payment could leave amount_paid/balance_due understated until the next
# webhook or NEXUS's hourly pull sweep re-fires. A few in-request retries
# (re-read + recompute against the fresh snapshot) close that gap
# deterministically without waiting for either.
_MONEY_SYNC_MAX_ATTEMPTS = 3


def _f(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _norm(value: Any) -> str:
    return str(value or "").strip()


def _is_synth_gateway_row(p: Any) -> bool:
    """True for the gateway payment row the online pipeline itself synthesized
    (shopify_ingest._synth_gateway_payment): marked settled_outside_ims with
    method SHOPIFY. Staff-recorded tenders can never carry the marker -- the
    POS PaymentMethod enum has no SHOPIFY and PaymentCreate exposes no
    settled_outside_ims -- so the marker is unforgeable through the API."""
    return (
        isinstance(p, dict)
        and bool(p.get("settled_outside_ims"))
        and _norm(p.get("method")).upper() == "SHOPIFY"
    )


# ---------------------------------------------------------------------------
# 1) Variant resolution -- enrich each Shopify line with its IMS sku.
# ---------------------------------------------------------------------------


def _resolve_variant_sku(line: Dict[str, Any], variant_repo) -> str:
    """Resolve the IMS `sku` for one Shopify line item.

    Priority:
      1. the line's Shopify `variant_id` -> a `catalog_variants` row carrying that
         `shopify_variant_id` -> its `sku` (the authoritative Online-Store mapping);
      2. the `sku` Shopify already sent on the line (offline POS bills this SKU too);
      3. '' -> ingest then falls back to the product_type/title GST category hint.

    Best-effort: any repo error returns '' so ingest degrades to the hint path.
    """
    existing_sku = _norm(line.get("sku"))

    variant_id = _norm(line.get("variant_id"))
    if variant_id and variant_repo is not None:
        try:
            row = variant_repo.find_one({"shopify_variant_id": variant_id})
            if not row:
                # Shopify GIDs ("gid://shopify/ProductVariant/123") vs bare numeric
                # ids: try the other shape so a mapping stored either way resolves.
                alt = (
                    variant_id.rsplit("/", 1)[-1]
                    if variant_id.startswith("gid://")
                    else f"gid://shopify/ProductVariant/{variant_id}"
                )
                if alt and alt != variant_id:
                    row = variant_repo.find_one({"shopify_variant_id": alt})
            if row and _norm(row.get("sku")):
                return _norm(row.get("sku"))
        except Exception:  # noqa: BLE001 - variant lookup is best-effort
            logger.debug("[ONLINE_MAP] variant lookup failed", exc_info=True)

    # Fall back to the SKU Shopify already put on the line.
    return existing_sku


def _enrich_line_items_with_sku(payload: Dict[str, Any], variant_repo) -> int:
    """Mutate payload['line_items'] in place: stamp the resolved IMS `sku` on each
    line so the downstream ingest resolves the real product master + HSN/GST.
    Returns the count of lines whose sku was filled in from a variant mapping
    (purely for logging). Never raises."""
    filled = 0
    for line in payload.get("line_items") or []:
        if not isinstance(line, dict):
            continue
        before = _norm(line.get("sku"))
        resolved = _resolve_variant_sku(line, variant_repo)
        if resolved and resolved != before:
            line["sku"] = resolved
            filled += 1
        elif resolved:
            line["sku"] = resolved
    return filled


def _get_variant_repo(db):
    """A CatalogVariantRepository bound to the live `catalog_variants` collection,
    or None. Fail-soft (no DB / import error -> None -> ingest uses the hint path)."""
    if db is None:
        return None
    try:
        from database.repositories import CatalogVariantRepository

        coll = db.get_collection("catalog_variants")
        if coll is None:
            return None
        return CatalogVariantRepository(coll)
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# 2) Store bucket resolution (settings / primary-store fallback).
# ---------------------------------------------------------------------------


def _resolve_online_store_id(payload: Dict[str, Any], db) -> str:
    """The store the online channel bills under. Resolution order:
      1. explicit `_ims_online_store_id` on the payload (test / manual override);
      2. the `shopify` integration config `online_store_id`;
      3. the ONLINE_STORE_ID env var;
      4. a settings value (`settings` collection, key `online_store_id`);
      5. the first/primary ACTIVE store (store directory);
      6. the stable virtual default "BV-ONLINE-01".
    Never raises; each lookup is independently fail-soft."""
    explicit = _norm(payload.get("_ims_online_store_id"))
    if explicit:
        return explicit

    if db is not None:
        # (2) integration config
        try:
            integ = db.get_collection("integrations")
            if integ is not None:
                doc = integ.find_one({"type": "shopify"})
                cfg = (doc or {}).get("config") or {}
                cand = _norm(cfg.get("online_store_id"))
                if cand:
                    return cand
        except Exception:  # noqa: BLE001
            pass

    env_val = _norm(os.getenv("ONLINE_STORE_ID"))
    if env_val:
        return env_val

    if db is not None:
        # (4) settings collection -- a single settings doc may carry the key.
        try:
            settings = db.get_collection("settings")
            if settings is not None:
                row = settings.find_one({"key": "online_store_id"})
                cand = _norm((row or {}).get("value"))
                if cand:
                    return cand
                # Some deployments keep one settings singleton doc.
                singleton = settings.find_one({})
                cand = _norm((singleton or {}).get("online_store_id"))
                if cand:
                    return cand
        except Exception:  # noqa: BLE001
            pass

        # (5) first/primary active store.
        try:
            from ..dependencies import get_store_repository

            store_repo = get_store_repository()
            if store_repo is not None:
                actives = store_repo.find_active() or []
                if actives:
                    primary = next(
                        (s for s in actives if s.get("is_primary") or s.get("primary")),
                        actives[0],
                    )
                    cand = _norm(primary.get("store_id"))
                    if cand:
                        return cand
        except Exception:  # noqa: BLE001
            pass

    return "BV-ONLINE-01"


# ---------------------------------------------------------------------------
# 3) Customer match / create.
# ---------------------------------------------------------------------------


def _extract_buyer(payload: Dict[str, Any]) -> Dict[str, str]:
    """Pull a normalized buyer (name / phone / email / state) out of a Shopify
    order payload, looking at the nested customer object then the top-level
    contact fields + the shipping/billing address."""
    cust = payload.get("customer") if isinstance(payload.get("customer"), dict) else {}

    name = " ".join(
        _norm(p) for p in (cust.get("first_name"), cust.get("last_name")) if _norm(p)
    ).strip()

    phone = _norm(cust.get("phone")) or _norm(payload.get("phone"))
    email = (
        _norm(cust.get("email"))
        or _norm(payload.get("email"))
        or _norm(payload.get("contact_email"))
    )

    # Address fallbacks for phone + a human name + the buyer's state (OS-008:
    # an online-minted customer must carry a state, or every inter-state online
    # sale is misfiled CGST/SGST by the finance state-map fallback). Shipping
    # first (the place of supply), then billing, then the account default.
    state = ""
    for key in ("shipping_address", "billing_address", "default_address"):
        addr = cust.get(key) if isinstance(cust.get(key), dict) else payload.get(key)
        if isinstance(addr, dict):
            if not phone:
                phone = _norm(addr.get("phone"))
            if not name:
                name = (
                    _norm(addr.get("name"))
                    or " ".join(
                        _norm(p)
                        for p in (addr.get("first_name"), addr.get("last_name"))
                        if _norm(p)
                    ).strip()
                )
            if not state:
                # Prefer the full province name ("Maharashtra") -- the shape
                # store.state / customers.state comparisons already use; the
                # 2-letter code and a raw state key are fallbacks (finance's
                # _norm_state canonicalizes name / abbr / GST code alike).
                state = (
                    _norm(addr.get("province"))
                    or _norm(addr.get("province_code"))
                    or _norm(addr.get("state"))
                )

    if not name:
        name = email or phone or "Online Customer"

    return {
        "name": name,
        "phone": phone,
        "email": email,
        "state": state,
        "shopify_customer_id": _norm(cust.get("id")),
    }


def _normalize_indian_mobile(phone: str) -> str:
    """Reduce a Shopify phone (often '+91 98xxxxxxxx' / '0098...') to the bare
    10-digit Indian mobile IMS stores, so a match against an existing customer
    works. Delegates to the ONE canonical normalizer (api.services.phone) so the
    stored form never drifts from natively-created customers. Returns '' when no
    valid Indian mobile can be derived (the mapper is fail-soft and must never
    raise -- normalize_indian_mobile's ValueError is swallowed here)."""
    try:
        return normalize_indian_mobile(phone) or ""
    except ValueError:
        return ""


# ---------------------------------------------------------------------------
# Contact-tier model (owner-approved 2026-07-20)
# ---------------------------------------------------------------------------
# Mobile stays the PRIMARY retail identity (loyalty / WhatsApp / Rx need it), but
# an EMAIL-ONLY online buyer must no longer be dropped: it is captured as a
# customer record flagged contact_tier="MARKETING" (no loyalty, no WhatsApp
# sends, excluded from POS pickers where a tier filter opts in). It AUTO-UPGRADES
# to a full customer (contact_tier="FULL") the moment a phone appears for it.
#
# NOTE: this customer-record field is a DIFFERENT concept from
# ``match_keys.contact_tier`` (which labels an ad-audience row PHONE_ONLY /
# EMAIL_ONLY / ...). They live in separate namespaces and never interact.
CONTACT_TIER_MARKETING = "MARKETING"
CONTACT_TIER_FULL = "FULL"


def _is_full_record(doc: Dict[str, Any]) -> bool:
    """A record an email-only contact must NEVER be merged into by email alone:
    it carries a phone (a real, phone-keyed customer identity) OR is explicitly
    tagged contact_tier=FULL. A no-phone MARKETING (or legacy untagged email-only)
    record is NOT full and may be deduped/upgraded. Families share emails, so a
    shared email hitting a phone-carrying record is a DIFFERENT person."""
    if not isinstance(doc, dict):
        return False
    if _norm(doc.get("mobile")) or _norm(doc.get("phone")):
        return True
    return _norm(doc.get("contact_tier")).upper() == CONTACT_TIER_FULL


def _upgrade_marketing_to_full(
    repo, email: str, phone_norm: str, raw_phone: str, shopify_id: str = ""
) -> Optional[str]:
    """Auto-upgrade an email-only MARKETING contact to a FULL customer when a
    phone first appears for it. Returns the upgraded customer_id, or None when
    there is no upgradeable MARKETING record for this email.

    Guards (owner dedupe rules 2026-07-20):
      * phone-first still wins -- if ANY record already keys on this mobile we do
        NOT intercept (return None so the canonical mobile dedupe resolves it);
      * we NEVER touch a phone-carrying / FULL record matched only by a shared
        email (families share emails) -- only a no-phone MARKETING contact.
    Fail-soft: any repo error returns None (the caller then creates/dedupes as
    usual)."""
    email = _norm(email).lower()  # casefolded dedupe key (exact-match find_by_email)
    if not email or not phone_norm:
        return None
    try:
        if repo.find_by_mobile(phone_norm):
            return None  # an existing mobile-keyed record -> phone-first dedupe wins
    except Exception:  # noqa: BLE001
        return None
    try:
        match = repo.find_by_email(email)
    except Exception:  # noqa: BLE001
        return None
    if not match or not _norm(match.get("customer_id")):
        return None
    if _is_full_record(match):
        return None  # never merge a phone onto a FULL / shared-email family record
    cid = _norm(match.get("customer_id"))
    updates: Dict[str, Any] = {
        "mobile": phone_norm,
        "phone": phone_norm,
        "raw_phone": raw_phone or phone_norm,
        "contact_tier": CONTACT_TIER_FULL,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if shopify_id and not _norm(match.get("shopify_customer_id")):
        updates["shopify_customer_id"] = shopify_id
    try:
        repo.update(cid, updates)
    except Exception:  # noqa: BLE001
        logger.debug("[ONLINE_MAP] marketing->full upgrade write failed", exc_info=True)
        return None
    logger.info("[ONLINE_MAP] upgraded MARKETING contact %s -> FULL (phone added)", cid)
    return cid


def _match_or_create_customer(
    db, buyer: Dict[str, str], store_id: str
) -> Optional[str]:
    """Return the IMS `customer_id` for this online buyer -- matching an existing
    customer by phone then email, else creating a minimal ONLINE customer.

    Unification step-5: the MOBILE-keyed dedup+create is now delegated to the ONE
    canonical ``api.services.customer_service.ensure_customer`` (source="ONLINE"),
    so an online buyer resolves to the SAME single record as an in-store walk-in
    with the same number. This wrapper keeps the two online-specific concerns the
    generic service deliberately doesn't own: (1) the EMAIL-fallback match/create
    for buyers with no usable phone, and (2) stamping the Shopify linkage
    (``shopify_customer_id`` + ``email``) onto a freshly-minted ONLINE record so
    the Online-Store dashboard's "customers joined from Shopify" count (which keys
    on shopify_customer_id) still works.

    Behaviour change (intentional, step-5): a NEW phone-keyed record now carries the
    canonical skeleton + customer ``source="ONLINE"`` (was "shopify"; the ORDER doc
    still carries source="shopify", untouched) and the full store-key set, and
    dedups against in-store customers. ``channel="ONLINE"``, ``shopify_customer_id``,
    ``raw_phone`` (step-2) and ``email`` are all preserved.

    Fully fail-soft: no DB / repo error / nothing to key on -> returns None and the
    order is still created (carrying the buyer's name+phone on the order doc, exactly
    as before). NEVER raises.
    """
    if db is None:
        return None
    try:
        from ..dependencies import get_customer_repository

        repo = get_customer_repository()
    except Exception:  # noqa: BLE001
        repo = None
    if repo is None:
        return None

    # Store ONLY the canonical normalized mobile (no raw-string fallback): a
    # garbage/foreign number must not be persisted as a fake "mobile" that can
    # never dedup. The original input is preserved verbatim under raw_phone.
    raw_phone = _norm(buyer.get("phone"))
    phone = _normalize_indian_mobile(buyer.get("phone", ""))
    email = _norm(buyer.get("email"))
    # Normalized lowercase email is the dedupe key for email-only MARKETING
    # contacts (owner rule 2026-07-20). find_by_email is an exact match, so the
    # stored value AND every lookup use this same casefolded form.
    email_key = email.lower()
    shopify_id = buyer.get("shopify_customer_id") or ""

    # --- phone path: delegate the dedup+create to the canonical service --------
    if phone:
        # AUTO-UPGRADE (owner model 2026-07-20): a phone has now appeared for an
        # email-only MARKETING contact. Phone-first dedupe still wins (an existing
        # mobile-keyed record is matched by ensure_customer below); we only
        # intercept to UPGRADE a pre-existing MARKETING record that shares this
        # email -> flip it to FULL + set its mobile, instead of minting a
        # duplicate. Skipped when there is no email (nothing to match on) or no
        # MARKETING record -> the phone create path stays byte-identical.
        if email_key:
            upgraded_id = _upgrade_marketing_to_full(
                repo, email_key, phone, raw_phone, shopify_id
            )
            if upgraded_id:
                return upgraded_id
        from .customer_service import ensure_customer

        try:
            customer_id, created = ensure_customer(
                db,
                mobile=phone,
                name=buyer.get("name") or "Online Customer",
                store_id=store_id,
                source="ONLINE",
                raw_phone=raw_phone,
            )
        except Exception:  # noqa: BLE001 -- the mapper must never raise
            logger.warning("[ONLINE_MAP] ensure_customer failed", exc_info=True)
            customer_id, created = (None, False)
        if customer_id:
            # Stamp the Shopify-specific fields the generic skeleton omits onto a
            # NEWLY created record (a dedup match keeps its existing identity --
            # in particular we never overwrite an in-store customer's state with
            # a delivery address).
            buyer_state = _norm(buyer.get("state"))
            if created and (email or shopify_id or buyer_state):
                try:
                    repo.update(
                        customer_id,
                        {
                            k: v
                            for k, v in {
                                "email": email or None,
                                "shopify_customer_id": shopify_id,
                                # OS-008: delivery state -> customers.state so
                                # the finance/GSTR state-map fallback classifies
                                # this buyer's sales inter/intra correctly.
                                "state": buyer_state or None,
                            }.items()
                            if v
                        },
                    )
                except Exception:  # noqa: BLE001
                    logger.debug("[ONLINE_MAP] shopify-stamp failed", exc_info=True)
            return _norm(customer_id)
        # Service couldn't resolve via phone -> fall through to the email path.

    # --- email path: match an existing customer by email, else create ----------
    # The canonical service is mobile-keyed; an email-only buyer is handled here so
    # the prior behaviour (email-only buyers DO become customers) is preserved.
    if email_key:
        try:
            found = repo.find_by_email(email_key)
            # Email dedupe only collapses into a NON-full (MARKETING) contact. An
            # email shared with a phone-carrying / FULL record belongs to a
            # DIFFERENT person (families share emails) -> we do NOT merge; a fresh
            # MARKETING contact is created below instead.
            if found and _norm(found.get("customer_id")) and not _is_full_record(found):
                return _norm(found.get("customer_id"))
        except Exception:  # noqa: BLE001
            logger.debug("[ONLINE_MAP] email match failed", exc_info=True)

    # A phone-keyed buyer is resolved ONLY by the canonical service above -- the
    # unique-mobile dedup and the family-member guard live there. If it could not
    # resolve one, the order is recorded as a guest sale; this side door never
    # mints a phone-keyed record the one door refused. Nothing to key on at all
    # -> no orphan keyless customer either.
    if phone:
        # A buyer WITH a usable phone that the one door could not resolve is a
        # failure, not a guest: say so loudly (map_shopify_order also flags the
        # order customer_link_failed so staff can see it and a replay repairs it).
        logger.warning(
            "[ONLINE_MAP] phone buyer could not be linked to a customer; order "
            "recorded as guest (customer_link_failed)"
        )
        return None
    if not email:
        return None

    # --- create an email-only minimal ONLINE (MARKETING) customer ---------------
    # NO `mobile`/`phone` keys: the unique index on `mobile` is sparse, and a
    # sparse index still indexes an explicit "" / null. Writing `mobile: ""` made
    # the SECOND-ever email-only buyer's insert collide with the first.
    now = datetime.now(timezone.utc).isoformat()
    customer_id = str(uuid.uuid4())
    doc = {
        "customer_id": customer_id,
        "name": buyer.get("name") or "Online Customer",
        "raw_phone": raw_phone,
        "email": email,
        "customer_type": "B2C",
        # OS-008: delivery-address state so GST inter/intra classification's
        # customer-state fallback works for online-minted buyers ('' = unknown).
        "state": _norm(buyer.get("state")),
        "source": "ONLINE",
        "channel": "ONLINE",
        "home_store_id": store_id,
        "preferred_store_id": store_id,
        "primary_store_id": store_id,
        "store_ids": [store_id] if store_id else [],
        "is_active": True,
        "loyalty_points": 0,
        "store_credit": 0.0,
        "total_purchases": 0,
        "patients": [],
        "shopify_customer_id": shopify_id,
        "created_at": now,
        "updated_at": now,
    }
    # Owner model (2026-07-20): an email-only online contact is captured as a
    # MARKETING-tier customer (no loyalty / no WhatsApp / excluded from POS
    # pickers) that auto-upgrades to FULL the moment a phone appears. Store the
    # casefolded email so a re-delivery in any surface case dedupes
    # (find_by_email is exact-match).
    doc["contact_tier"] = CONTACT_TIER_MARKETING
    doc["email"] = email_key
    try:
        created = repo.create(doc)
    except Exception:  # noqa: BLE001
        created = None
    if created and _norm(created.get("customer_id")):
        return _norm(created.get("customer_id"))
    # The insert did not land (a unique-index rejection the repo swallowed, or a
    # racing email-only create): re-find the row that actually EXISTS. Never
    # hand back an id that was never persisted -- that links the order to a
    # phantom customer.
    try:
        found = repo.find_by_email(email_key)
        if found and _norm(found.get("customer_id")):
            return _norm(found.get("customer_id"))
    except Exception:  # noqa: BLE001
        pass
    logger.warning(
        "[ONLINE_MAP] email buyer could not be linked to a customer; order "
        "recorded as guest (customer_link_failed)"
    )
    return None


def _match_existing_customer(db, buyer: Dict[str, str]) -> Optional[str]:
    """HISTORICAL import ONLY: resolve an EXISTING IMS customer for this Shopify
    buyer WITHOUT ever creating one.

    Order-history buyers were already imported as customers (matched on
    mobile/email, tagged imported_from="shopify_order_history_2026_07_22"), so a
    historical order must LINK to that existing record -- never mint a duplicate.
    Match precedence, most-precise first: Shopify customer id -> normalized Indian
    mobile -> email. Returns the customer_id, or None for an unmatched buyer (the
    order is then recorded as a guest sale by _stamp_order_customer). Never raises.
    """
    if db is None:
        return None
    try:
        from ..dependencies import get_customer_repository

        repo = get_customer_repository()
    except Exception:  # noqa: BLE001
        repo = None

    # 1) Shopify customer id -- the import stamped shopify_customer_id on the
    #    customer record, so this is the strongest, phone/email-independent key.
    shopify_id = _norm(buyer.get("shopify_customer_id"))
    if shopify_id:
        try:
            coll = db.get_collection("customers")
            if coll is not None:
                row = coll.find_one({"shopify_customer_id": shopify_id})
                if row and _norm(row.get("customer_id")):
                    return _norm(row.get("customer_id"))
        except Exception:  # noqa: BLE001
            logger.debug("[ONLINE_MAP] historical shopify-id match failed", exc_info=True)

    if repo is None:
        return None

    # 2) Normalized Indian mobile (the canonical dedup key).
    phone = _normalize_indian_mobile(buyer.get("phone", ""))
    if phone:
        try:
            found = repo.find_by_mobile(phone)
            if found and _norm(found.get("customer_id")):
                return _norm(found.get("customer_id"))
        except Exception:  # noqa: BLE001
            logger.debug("[ONLINE_MAP] historical phone match failed", exc_info=True)

    # 3) Email.
    email = _norm(buyer.get("email"))
    if email:
        try:
            finder = getattr(repo, "find_by_email", None)
            if callable(finder):
                found = finder(email)
                if found and _norm(found.get("customer_id")):
                    return _norm(found.get("customer_id"))
        except Exception:  # noqa: BLE001
            logger.debug("[ONLINE_MAP] historical email match failed", exc_info=True)

    return None


# ---------------------------------------------------------------------------
# 4) Status sync (orders/updated, orders/cancelled re-ingest).
# ---------------------------------------------------------------------------


def _derive_statuses(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Canonical (payment_status, fulfillment_status, cancelled) from a Shopify
    payload's financial_status / fulfillment_status / cancelled_at. The
    lifecycle status is the transition table's (online_order_status)."""
    fin = _norm(payload.get("financial_status")).lower()
    ful = _norm(payload.get("fulfillment_status")).lower()
    cancelled_at = payload.get("cancelled_at")

    return {
        "payment_status": _PAYMENT_STATUS_MAP.get(fin, "UNPAID"),
        "fulfillment_status": _FULFILLMENT_STATUS_MAP.get(ful, "UNFULFILLED"),
        "cancelled": bool(cancelled_at),
    }


def _shopify_payload_stale(
    existing: Dict[str, Any], payload: Dict[str, Any], *, field: str = "shopify_updated_at"
) -> bool:
    """ONE rule for the webhook drain AND the hourly pull sweep (OUT-OF-ORDER
    guard, money-panel follow-up P2): a payload whose OWN `updated_at` is
    STRICTLY older than the one last applied (existing[field]) is skipped
    whole. `field` is the watermark of the clock the payload runs on: the
    order body's (shopify_updated_at, this mapper's) or a fulfilment's
    (shopify_fulfillment.FULFILLMENT_WATERMARK, the reconcile's). Shopify
    delivery is unordered -- a stale orders/updated (a
    partially_paid retried) can land AFTER the orders/paid -- and a pulled
    body can lose the race with a webhook that lands between the fetch and the
    sweep; recomputing money/status from the older body would transiently
    regress collected money (a Day-End run in the gap shows a phantom
    shortfall). Fail-open: a missing / unparseable stamp on either side never
    skips -- the guard fires only when the payload is PROVABLY stale."""
    try:
        from .shopify_ingest import _to_naive_utc
    except Exception:  # noqa: BLE001 -- staleness is best-effort, never blocks
        return False
    incoming = _to_naive_utc(payload.get("updated_at"))
    stored = _to_naive_utc(existing.get(field))
    return incoming is not None and stored is not None and incoming < stored


def _shopify_money_withheld(existing_payment_status: Any, derived_payment_status: str) -> bool:
    """ONE rule for the webhook drain AND the hourly pull sweep: Shopify's
    LESSER money state never beats what IMS holds. financial_status describes
    the GATEWAY leg only -- pending / authorized (UNPAID) means "the gateway
    collected nothing", which says nothing about the till: COD collected at
    the door, a CASH advance (routers/orders/payments.py), a khata sale. The
    mapper used to write payment_status UNPAID + bill_type PENDING straight
    over a PAID header on ANY Shopify edit (a note, a tag) -- an incoherent doc
    (UNPAID with amount_paid == grand_total). Withheld:
      * UNPAID over anything but UNPAID -- Shopify has nothing to add;
      * PARTIAL over CREDIT -- a khata promise is an IMS-only state no
        financial_status can describe (its rows are not collected tenders, so
        the staff-tender floor below cannot protect it).
    PARTIAL over UNPAID / PARTIAL / PAID still runs the recompute: the gateway
    leg is Shopify's to correct (a partial capture after a paid) and the
    staff-tender floor keeps the till's leg. paid / refunded / voided are
    post-payment facts only Shopify knows -- never withheld."""
    stored = _norm(existing_payment_status).upper() or "UNPAID"
    if derived_payment_status == "UNPAID":
        return stored != "UNPAID"
    if derived_payment_status == "PARTIAL":
        return stored == "CREDIT"
    return False


def _edit_recheck(
    existing: Dict[str, Any], payload: Dict[str, Any], fact: Optional[str]
) -> Optional[Dict[str, Any]]:
    """ONE rule for the webhook drain AND the hourly pull sweep: the totals
    check an order edit before dispatch re-reads, or None. An edit is a body
    stating no lifecycle fact (`fact`, online_order_status.order_fact) on an
    order still to ship; the check is the booking's own rule
    (shopify_ingest._totals_check: Shopify's current_total_price, refund money
    added back) and the COD courier gate reads it
    (delivery_gate.cod_collectable). A refund on an unpaid COD order moves no
    money, the buyer simply owes less, so it stays a MISMATCH and the courier
    never collects the old, higher IMS balance. Once the goods are out
    (returns) there is no re-check. One task per mismatch EPISODE: an
    unbroken run of the same pair of totals. task_raised carries over only
    while that run lasts; any other MISMATCH (a different pair, or a pair seen
    before but after a MATCH or another pair in between) is a new episode,
    numbered on from the last (`episode`, kept on MATCH checks too), and
    raises its own task (a lost alert is worse than a duplicate). Two sweeps
    reading the same stored check number it the same, so the episode's fixed
    task id still makes them raise it once."""
    from .online_order_status import BOOKED_STATUSES, GOODS_OUT
    from .shopify_ingest import _totals_check

    status_now = _norm(existing.get("status")).upper()
    if fact is not None or status_now not in BOOKED_STATUSES or status_now in GOODS_OUT:
        return None
    check = _totals_check(payload, _f(existing.get("grand_total")), current=True)
    if check["status"] == "UNCHECKED":
        return None
    old = existing.get("shopify_totals_check")
    old = old if isinstance(old, dict) else {}
    same_run = (
        old.get("status") == "MISMATCH"
        and old.get("shopify_total") == check.get("shopify_total")
        and old.get("ims_total") == check.get("ims_total")
    )
    episode = int(old.get("episode") or 0)
    if check["status"] == "MISMATCH" and not same_run:
        episode += 1
    check["episode"] = episode
    if same_run and old.get("task_raised"):
        check["task_raised"] = True
    return check


def _recompute_money(
    existing: Dict[str, Any],
    st: Dict[str, Any],
    payload: Dict[str, Any],
    payments_snapshot: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """MONEY fields (amount_paid / balance_due / payment_status / bill_type) +
    the row-granular gateway-payment reconciliation, recomputed fresh against
    ONE payments-array snapshot. Pure function of (existing's grand_total +
    payment_status, st, payload, payments_snapshot) -- calling it twice with
    the SAME snapshot yields the SAME result, which is what makes the bounded
    retry in _sync_existing_order_status safe (each attempt re-derives money
    from the CURRENT truth instead of replaying stale figures) and lets the
    pull sweep ask "what WOULD you write?" instead of keeping a second copy of
    the rule. Empty when _shopify_money_withheld says Shopify's state is the
    lesser one -- nothing to write.

    Staff-vs-gateway tender split (money-panel fix 1): rows this pipeline
    synthesized carry the marker settled_outside_ims + method SHOPIFY; every
    OTHER row is a staff-recorded tender (CASH/CARD/UPI...) the gateway knows
    NOTHING about -- Shopify's financial_status stays partially_paid forever
    after an in-store balance collection, so its total_outstanding must never
    write the header below money the till actually recorded. CREDIT-type rows
    (credit-note / store-credit adjustments) are not collected tenders and are
    excluded.
    """
    if _shopify_money_withheld(existing.get("payment_status"), st["payment_status"]):
        return {}
    grand_total = _f(existing.get("grand_total"))
    shopify_order_id = existing.get("shopify_order_id")
    staff_sum = round(
        sum(
            _f(p.get("amount"))
            for p in payments_snapshot
            if not _is_synth_gateway_row(p)
            and "CREDIT" not in _norm(p.get("method") or p.get("mode")).upper()
        ),
        2,
    )

    money: Dict[str, Any] = {"payment_status": st["payment_status"]}
    if st["payment_status"] == "PAID":
        money["amount_paid"] = grand_total
        money["balance_due"] = 0.0
    elif st["payment_status"] == "PARTIAL":
        # OS-007 (sync half): a partially_paid webhook carries Shopify's own
        # total_outstanding -- recompute collected vs due from it instead of
        # leaving the create-time values (which pre-fix were grand_total on
        # BOTH sides, i.e. double-counted). No parseable/finite
        # total_outstanding -> leave the money fields untouched (never guess).
        try:
            outstanding = float(payload.get("total_outstanding"))
        except (TypeError, ValueError):
            outstanding = None
        if outstanding is not None and not math.isfinite(outstanding):
            outstanding = None  # "NaN"/"inf" strings parse; never book them
        if outstanding is not None:
            grand = round(grand_total, 2)
            shopify_collected = min(
                max(round(grand - outstanding, 2), 0.0), grand
            )
            # FLOOR at gateway + staff tenders (panel fix 1): the header must
            # never drop below recorded collections just because Shopify does
            # not know about the in-store leg.
            collected = min(
                grand,
                max(shopify_collected, round(shopify_collected + staff_sum, 2)),
            )
            money["amount_paid"] = collected
            money["balance_due"] = round(grand - collected, 2)
            if collected >= grand:
                # Gateway + till together cover the order. A PARTIAL label
                # over a zero balance would be incoherent -- and would
                # clobber the PAID status the staff add_payment already
                # computed.
                money["payment_status"] = "PAID"

    # Bill type follows the money — derived ONCE, from the FINAL
    # payment_status (deriving before the PARTIAL->PAID flip above wrote
    # PAID + ADVANCE in one $set, clobbering add_payment's FINAL). Only
    # ladder-known statuses stamp: a REFUNDED/CANCELLED/PARTIAL_REFUND
    # webhook must not overwrite a paid order's FINAL with PENDING —
    # refund bill-type semantics are an owner decision, not a default.
    from database.repositories.order_repository import (
        BILL_TYPE_BY_PAYMENT_STATUS,
        derive_bill_type,
    )

    if money["payment_status"] in BILL_TYPE_BY_PAYMENT_STATUS:
        money["bill_type"] = derive_bill_type(money["payment_status"])

    # OS-030 (sync half), ROW-GRANULAR (panel fix 2): reconcile ONLY the
    # pipeline's own synthesized gateway row -- its amount is the collected
    # money the staff tenders do not explain (amount_paid - staff_sum) --
    # and never touch any other row. The existing row's identity
    # (payment_id / received_at / reference) is preserved; only `amount`
    # mutates, and an unchanged list is not written at all (no churn on
    # routine webhooks).
    if "amount_paid" in money:
        gateway_amount = max(0.0, round(_f(money["amount_paid"]) - staff_sum, 2))
        rebuilt: List[Dict[str, Any]] = []
        replaced = False
        for p in payments_snapshot:
            if _is_synth_gateway_row(p):
                if replaced:
                    continue  # defensive: collapse accidental duplicate rows
                replaced = True
                if gateway_amount > 0:
                    keep = dict(p)  # preserve payment_id/received_at/reference
                    keep["amount"] = gateway_amount
                    rebuilt.append(keep)
                # gateway_amount == 0 -> the gateway explains no money: drop
            else:
                rebuilt.append(dict(p))
        if not replaced and gateway_amount > 0:
            try:
                from .shopify_ingest import _synth_gateway_payment

                rebuilt.append(
                    _synth_gateway_payment(
                        gateway_amount,
                        shopify_order_id,
                        datetime.now(timezone.utc).replace(tzinfo=None),
                    )
                )
            except Exception:  # noqa: BLE001 -- payments repair is best-effort
                logger.debug(
                    "[ONLINE_MAP] gateway payment synth skipped", exc_info=True
                )
        if rebuilt != payments_snapshot:
            money["payments"] = rebuilt
    return money


def _sync_existing_order_status(
    db,
    shopify_order_id: str,
    payload: Dict[str, Any],
    verdict: Optional[Dict[str, Any]] = None,
) -> bool:
    """Update an EXISTING IMS order's status fields from a re-ingested Shopify
    payload (orders/updated, orders/paid, orders/cancelled). Does NOT touch money
    lines / the GST invoice (those are immutable once minted) -- only
    payment_status, fulfillment_status, balance_due + amount_paid on a
    paid/partial transition (plus the ingest-synthesized gateway payment row kept
    coherent with amount_paid), shopify_cancelled_at, the totals check on an
    edit before dispatch, and the lifecycle status through the ONE transition
    table (online_order_status.apply_fact, which also stamps cancelled_at on a
    real move to CANCELLED). Returns True on a write.
    `verdict`, when given, gets the table's terminal_withheld -- decided HERE,
    on the doc as it is now, so the pull sweep reports the handler's own
    answer. Fail-soft.

    SF03: False is either "nothing to apply" (no such order, a historical
    import, a stale body) or a FAILURE (the DB unreadable, the status claim
    or the money write not landed). A failure also sets
    ``verdict["sync_failed"]`` so the webhook drain reports it and the inbox
    retries, instead of reading a missed sync as done."""

    def failed(why: str) -> bool:
        if verdict is not None:
            verdict["sync_failed"] = why
        return False

    if db is None or not shopify_order_id:
        return False
    try:
        orders_coll = db.get_collection("orders")
    except Exception:  # noqa: BLE001
        orders_coll = None
    if orders_coll is None:
        return failed("orders collection unavailable")

    try:
        existing = orders_coll.find_one({"shopify_order_id": shopify_order_id})
    except Exception as exc:  # noqa: BLE001
        return failed(f"order read failed: {exc}")
    if not existing:
        return False

    # HISTORICAL import guard: a pre-IMS order imported for customer-360
    # history only (scripts/migrate_bvi_pim.py orders leg; status="HISTORICAL",
    # source="bvi_import") was settled OUTSIDE IMS books and is excluded from
    # every revenue/GST/P&L aggregation BY ITS STATUS. A late Shopify
    # orders/updated webhook (e.g. the owner archiving an old order) must
    # never flip that status to DELIVERED/CONFIRMED -- that would silently
    # start counting the order as IMS revenue.
    # A Shopify TEST order (owner ruling 27) stays TEST: a later fulfil /
    # paid webhook must not lift it into a sale with no invoice.
    if existing.get("historical") or existing.get("source") == "bvi_import" or existing.get("is_test"):
        logger.info(
            "[ONLINE_MAP] skip status sync for HISTORICAL import shopify_order=%s",
            shopify_order_id,
        )
        return False

    if _shopify_payload_stale(existing, payload):
        logger.info(
            "[ONLINE_MAP] skip STALE webhook for shopify_order=%s "
            "(payload updated_at %s < last applied %s)",
            shopify_order_id,
            payload.get("updated_at"),
            existing.get("shopify_updated_at"),
        )
        return False
    try:
        from .shopify_ingest import _to_naive_utc as _parse_dt
    except Exception:  # noqa: BLE001 -- the watermark is best-effort
        _parse_dt = None
    incoming_updated = _parse_dt(payload.get("updated_at")) if _parse_dt else None

    st = _derive_statuses(payload)
    # The lifecycle status is ONE rule (online_order_status): this body states
    # one fact or none, and the transition table decides what it does to the
    # status IMS holds (never backwards; DELIVERED is the courier's; a
    # finished order stays finished).
    from .online_order_status import CANCEL, apply_fact, order_fact
    from .shopify_fulfillment import fulfilment_body_stale

    # The body's fulfilments run on the reconcile's clock, not the order's: a
    # body older than the fulfilment IMS applied (a pulled body, or a retried
    # orders/paid, landing after a fulfillments/update) states no
    # fulfillment_status -- even when its payment or cancel fact still lands.
    ful_stale = fulfilment_body_stale(existing, payload)
    fact = order_fact(payload, ful_stale=ful_stale)

    # LIFECYCLE fields never depend on the payments snapshot (only on the
    # payload + `now`). They are this event's markers (the watermark, and the
    # facts the hourly sweep compares), so they ride the status claim itself
    # (apply_fact `marks`): the status and its markers land together or not at
    # all, and a failed write leaves the sweep something to re-feed. No
    # `cancelled_at`: that lands only with a real move to CANCELLED.
    lifecycle_update: Dict[str, Any] = {
        # NAIVE-UTC DATETIME, matching how ingest stamps order date fields -- an
        # ISO string here would flip backfilled datetime updated_at values back
        # to strings on every status webhook (mixed-type regeneration).
        "updated_at": datetime.now(timezone.utc).replace(tzinfo=None),
    }
    if not ful_stale:
        lifecycle_update["fulfillment_status"] = st["fulfillment_status"]
    # Persist the applied staleness watermark (the payload's own updated_at) so a
    # later STALE re-delivery is detected by the guard above. Lifecycle field --
    # applied before the money leg, even if that leg has to retry/defer.
    if incoming_updated is not None:
        lifecycle_update["shopify_updated_at"] = incoming_updated
    # Shopify's own cancel fact, kept even when the table keeps the status (a
    # DELIVERED order): the hourly sweep reads it, so it feeds the cancel once.
    if st["cancelled"]:
        lifecycle_update["shopify_cancelled_at"] = _norm(payload.get("cancelled_at"))
    # An order edit before dispatch re-reads the totals check
    # (_edit_recheck), as one of this event's markers.
    check = _edit_recheck(existing, payload, fact)
    if check is not None:
        lifecycle_update["shopify_totals_check"] = check

    try:
        moved = apply_fact(
            db,
            existing,
            fact,
            source="ONLINE_MAP",
            extra=(
                {"cancelled_at": _norm(payload.get("cancelled_at"))} if fact == CANCEL else None
            ),
            marks=lifecycle_update,
        )
        if moved["failed"]:
            # Nothing landed -- not the status, not one marker -- so the next
            # sweep (or a replay) sees the same facts still to apply.
            return failed("the status claim did not land")
        if check is not None:
            from .shopify_ingest import _raise_total_mismatch_task

            _raise_total_mismatch_task(db, {**existing, "shopify_totals_check": check})
        # Decided HERE, on the doc as it is now, so the pull sweep reports the
        # handler's own answer (status_skipped_terminal).
        if verdict is not None:
            verdict["terminal_withheld"] = moved["terminal_withheld"]

        # MONEY LEG -- BOUNDED RETRY (money-panel P1 follow-up). The payments
        # array + header write is snapshot-conditional (a concurrent staff
        # add_payment / UPI auto-reconcile must never be clobbered), but
        # `_sync_existing_order_status` runs from live webhook delivery and
        # from NEXUS's hourly pull sweep (which only re-fires when Shopify's
        # facts still differ), and the racing writer (a plain add_payment) has
        # zero knowledge of the Shopify-side gateway money this webhook was
        # about to record. A single miss-and-give-up could therefore leave amount_paid
        # understated by the full gateway-collected amount indefinitely. So: on
        # a snapshot-mismatch miss, re-read the payments array fresh and
        # RECOMPUTE money against the new snapshot (never replay the stale
        # figures), then retry the conditional write -- up to
        # _MONEY_SYNC_MAX_ATTEMPTS times -- before giving up and deferring to
        # whatever comes next (a future webhook or the manual /remap route).
        snapshot_doc = existing
        money_written = False
        for attempt in range(_MONEY_SYNC_MAX_ATTEMPTS):
            if attempt > 0:
                try:
                    snapshot_doc = orders_coll.find_one(
                        {"shopify_order_id": shopify_order_id}
                    )
                except Exception:  # noqa: BLE001
                    snapshot_doc = None
                if not snapshot_doc:
                    break  # order vanished mid-retry -- nothing left to reconcile

            payments_snapshot = [
                p for p in (snapshot_doc.get("payments") or []) if isinstance(p, dict)
            ]
            conditional_set = _recompute_money(snapshot_doc, st, payload, payments_snapshot)
            if not conditional_set:
                # Shopify's lesser money state: nothing to write, nothing to retry.
                logger.info(
                    "[ONLINE_MAP] shopify_order=%s holds %s in IMS -- withheld "
                    "Shopify's %s (lifecycle status still synced)",
                    shopify_order_id,
                    snapshot_doc.get("payment_status"),
                    st["payment_status"],
                )
                money_written = True
                break

            snap_filter: Dict[str, Any] = {"shopify_order_id": shopify_order_id}
            if "payments" in snapshot_doc:
                snap_filter["payments"] = snapshot_doc.get("payments")
            else:
                snap_filter["payments"] = {"$exists": False}
            res = orders_coll.update_one(snap_filter, {"$set": conditional_set})
            if getattr(res, "matched_count", 1):
                money_written = True
                break
            logger.info(
                "[ONLINE_MAP] payments changed concurrently for "
                "shopify_order=%s (attempt %d/%d) -- re-reading and retrying "
                "the money reconciliation against the fresh snapshot",
                shopify_order_id,
                attempt + 1,
                _MONEY_SYNC_MAX_ATTEMPTS,
            )

        if not money_written:
            logger.info(
                "[ONLINE_MAP] money header + gateway row reconciliation "
                "exhausted %d retries for shopify_order=%s -- deferred to the "
                "next webhook",
                _MONEY_SYNC_MAX_ATTEMPTS,
                shopify_order_id,
            )
            # The lifecycle landed; the money did not. The webhook's own
            # retry is that "next webhook" (SF03).
            failed("the payment reconciliation did not land")

        logger.info(
            "[ONLINE_MAP] synced status for shopify_order=%s -> status=%s payment=%s "
            "fulfillment=%s",
            shopify_order_id,
            moved["to"] or existing.get("status"),
            st["payment_status"],
            st["fulfillment_status"],
        )
        return True
    except Exception as exc:  # noqa: BLE001
        logger.debug("[ONLINE_MAP] status sync write failed", exc_info=True)
        return failed(f"status sync write failed: {exc}")


def _customer_link_fields(
    customer_id: Optional[str], *, link_failed: bool = False
) -> Dict[str, Any]:
    """The order's customer linkage for what the mapper resolved (ingest doesn't
    know the IMS customer; left alone it copies the raw Shopify ``customer.id``).

      * customer_id resolved -> the canonical IMS ``customer_id`` so CRM / loyalty
        / AR see the same buyer.
      * customer_id is None (a GUEST: no usable phone AND no email, so NO IMS
        customer was minted) -> NULL ``customer_id`` (never a dangling non-IMS
        reference) and mark the order a guest. The buyer's name/phone remain on
        the order's ``customer_name`` / ``customer_phone`` snapshot, so the sale
        is fully recorded against an unidentified buyer, not a phantom record.

    ``link_failed`` (RUN-01): the buyer HAD a usable phone or an email but no
    customer could be resolved -- ``customer_link_failed`` makes it visible,
    never a silent guest, and marks it for the replay repair."""
    if customer_id:
        return {
            "customer_id": customer_id,
            "is_guest_order": False,
            "customer_link_failed": False,
        }
    return {
        "customer_id": None,
        "is_guest_order": True,
        "customer_link_failed": bool(link_failed),
    }


def _stamp_order_customer(
    db,
    shopify_order_id: str,
    customer_id: Optional[str],
    *,
    only_if_link_failed: bool = False,
) -> Optional[int]:
    """Write the linkage onto an order that already exists: the replay repair
    (``only_if_link_failed`` touches ONLY an order the flag marked, never a
    genuine guest, an already-linked order or an unflagged historical one) and
    the back-catalogue import. A live create needs neither: ingest inserts the
    linkage WITH the order, so no lost write can orphan it.

    Returns the rows changed, or None if the write failed (its outcome is
    unknown; the flag, if it is still there, is what a retry repairs)."""
    if db is None or not shopify_order_id:
        return 0
    try:
        orders_coll = db.get_collection("orders")
        if orders_coll is None:
            return 0
        query: Dict[str, Any] = {"shopify_order_id": shopify_order_id}
        if only_if_link_failed:
            query["customer_link_failed"] = True
        res = orders_coll.update_one(query, {"$set": _customer_link_fields(customer_id)})
        return getattr(res, "modified_count", 0)
    except Exception:  # noqa: BLE001
        logger.debug("[ONLINE_MAP] customer_id stamp failed", exc_info=True)
        return None


def _stored_customer_link(db, shopify_order_id: str) -> Optional[Dict[str, Any]]:
    """What the booked order's row holds now (None: unreadable or no such row)."""
    try:
        return db.get_collection("orders").find_one(
            {"shopify_order_id": shopify_order_id},
            {"customer_id": 1, "customer_link_failed": 1},
        )
    except Exception:  # noqa: BLE001
        logger.debug("[ONLINE_MAP] customer link read failed", exc_info=True)
        return None


# ---------------------------------------------------------------------------
# PUBLIC: map_shopify_order
# ---------------------------------------------------------------------------


def map_shopify_order(
    payload: Dict[str, Any],
    db,
    *,
    webhook_id: Optional[str] = None,
    topic: Optional[str] = None,
    historical: bool = False,
) -> Dict[str, Any]:
    """Idempotently create-or-sync the canonical IMS order for one Shopify order.

    `historical=True` (default False) is the back-catalogue import mode used by
    scripts/import_shopify_order_history.py: the order is booked through the SAME
    ingest create path (so it is shape-identical to a webhook-ingested order) but
    (1) the buyer is only ever MATCHED to an existing customer, never created, and
    (2) ingest fires NO live side effect and lands the order in a terminal status
    with its real Shopify date. The live webhook path (historical=False) is
    unchanged.

    Steps (count-once):
      1. Resolve the online store bucket (settings / primary-store fallback) and
         stamp it on the payload so the shared ingest bills under it.
      2. Pre-pass: resolve each line's variant_id -> catalog_variants -> IMS sku
         (fallback sku-on-line, then title) and stamp it on the line.
      3. Match/create the IMS customer (phone -> email -> minimal create).
      4. Delegate to shopify_ingest.ingest_shopify_order (the ONE create path with
         GST + invoice serial + hard order-id/webhook-id idempotency).
         * created -> stamp the resolved customer_id on the order.
         * duplicate/replayed -> the order already exists; SYNC its status fields
           from this (possibly updated/cancelled) payload instead of re-creating.

    Returns the ingest result dict, augmented:
      {... , "customer_id": <id or None>, "store_id": <the order's shop>,
       "status_synced": <bool, only on a re-ingest>,
       "terminal_withheld": <bool, only on a re-ingest: the transition table
       kept a finished IMS status against a different fact>}.

    NEVER raises -- a bad payload yields {"status": "skipped", "reason": ...}. The
    NEXUS drain loop relies on this.
    """
    try:
        payload = payload if isinstance(payload, dict) else {}

        # ORDER-SHAPE GUARD -- must come before anything reads payload["id"].
        #
        # Delegates to shopify_ingest.order_payload_refusal, the SINGLE
        # classifier both layers share, so the mapper and the ingest layer can
        # never disagree about what is bookable. The full rationale lives with
        # that function; the short version:
        #
        #   - refunds / fulfillments / transactions carry their own "id" PLUS
        #     the parent's "order_id", so `payload["id"]` is a CHILD id;
        #   - CHECKOUTS carry "id" + "line_items" and NO "order_id" at all,
        #     because a checkout PRECEDES the order and has no parent to name
        #     -- which is why a "does it name a parent" test alone was not
        #     enough, and why the guard is now a POSITIVE order-shape test;
        #   - either way, booking one mints a PHANTOM IMS order and burns a
        #     consecutive GST tax invoice serial, and none of the three
        #     downstream idempotency layers fire because that id was never
        #     booked.
        #
        # Reachable from the live webhook path: X-Shopify-Topic is UNSIGNED, so
        # a captured, validly-signed fulfillment/refund/checkout body relabelled
        # as orders/create routes straight here. online_store_orders.py:274-291
        # already guards this for its Re-map queue ("could book a DUPLICATE
        # order + GST invoice under the fulfillment id"); this is that guard on
        # the create path.
        #
        # `booking=` keeps a legitimate status-only sync working: a partial
        # orders/updated body with no line_items cannot create anything, so
        # only the parent-reference rule applies to it.
        from .shopify_ingest import order_payload_refusal

        refusal = order_payload_refusal(
            payload, booking=bool(payload.get("line_items"))
        )
        if refusal:
            logger.warning(
                "[ONLINE_MAP] refusing to book a non-order payload: reason=%s "
                "id=%s parent_order_id=%s",
                refusal,
                _norm(payload.get("id")),
                _norm(payload.get("order_id")),
            )
            return {
                "status": "skipped",
                "reason": refusal,
                # Echo the CHILD's own id too: the parent is empty for a
                # checkout (it has none), so returning only the parent left the
                # operator with a refusal and no identifier to chase.
                "child_id": _norm(payload.get("id")),
                "shopify_order_id": _norm(payload.get("order_id")),
            }

        shopify_order_id = _norm(payload.get("id"))
        # A cancelled / updated webhook for an order we already booked may not carry
        # line_items; in that case we still want to SYNC status. Otherwise (no id, or
        # a create with no lines) there is nothing to do.
        if not shopify_order_id:
            return {"status": "skipped", "reason": "no_shopify_order_id"}

        # (1) store bucket -> stamp on the payload (ingest reads _ims_online_store_id).
        store_id = _resolve_online_store_id(payload, db)
        payload["_ims_online_store_id"] = store_id

        # If this is a status-only re-ingest (no line_items) of an order we already
        # have, sync status and return without touching the create path.
        verdict: Dict[str, Any] = {"terminal_withheld": False}
        if not payload.get("line_items"):
            synced = _sync_existing_order_status(db, shopify_order_id, payload, verdict)
            if verdict.get("sync_failed"):
                return {"status": "error", "error": verdict["sync_failed"],
                        "shopify_order_id": shopify_order_id, "store_id": store_id}
            if synced:
                return {
                    "status": "status_synced",
                    "shopify_order_id": shopify_order_id,
                    "store_id": store_id,
                    "status_synced": True,
                    **verdict,
                }
            return {
                "status": "skipped",
                "reason": "no_line_items",
                "shopify_order_id": shopify_order_id,
                "store_id": store_id,
            }

        # (2) variant -> sku enrichment.
        variant_repo = _get_variant_repo(db)
        filled = _enrich_line_items_with_sku(payload, variant_repo)
        if filled:
            logger.info(
                "[ONLINE_MAP] resolved %d Shopify variant(s) -> IMS sku for order %s",
                filled,
                shopify_order_id,
            )

        # (3) customer resolution. Live path: match-or-create the canonical
        # customer. HISTORICAL path: match an ALREADY-imported customer ONLY (never
        # mint a duplicate) -- the order links to it or is recorded as a guest sale.
        buyer = _extract_buyer(payload)
        if historical:
            customer_id = _match_existing_customer(db, buyer)
        else:
            customer_id = _match_or_create_customer(db, buyer, store_id)
        # A live buyer with a usable phone or an email always resolves to a
        # customer; None here is a FAILURE (RUN-01), flagged on the order, never a
        # silent guest. (A buyer with neither, and a historical unmatched buyer,
        # are legitimate guests.)
        link_failed = bool(
            not customer_id
            and not historical
            and (_normalize_indian_mobile(buyer.get("phone", "")) or _norm(buyer.get("email")))
        )
        # Stamp the resolved IMS customer id so the shared ingest's clinical
        # FLAG & HOLD check matches against THIS customer's prescriptions (the raw
        # Shopify customer id is not the IMS one; without this the Rx-match would
        # miss and over-hold). Absent (guest) -> ingest falls back to the Shopify
        # id, which simply won't match -> the order is flagged for staff to verify.
        if customer_id:
            payload["_ims_customer_id"] = customer_id
        # The linkage rides INTO the order insert (a live create): a follow-up
        # write can fail after the order is booked, and an unflagged row could
        # then never be told from a historical guest the replay must not touch.
        if not historical:
            payload["_ims_customer_link"] = _customer_link_fields(
                customer_id, link_failed=link_failed
            )

        # (4) delegate to the single, idempotent create path.
        # The shared ingest only creates on orders/create | orders/paid. When THIS
        # delivery is an orders/updated / orders/cancelled that still carries
        # line_items for an order we have NOT yet booked (we missed the create
        # webhook), we still want the order created exactly once -- so we normalize
        # the topic to a create for ingest. The real lifecycle status (paid /
        # cancelled / fulfilled) is then applied from the actual payload by the
        # status-sync below, independent of the Shopify topic name.
        from .shopify_ingest import ingest_shopify_order

        ingest_topic = topic
        norm_topic = _norm(topic).lower()
        if norm_topic and norm_topic not in ("orders/create", "orders/paid"):
            ingest_topic = "orders/create"

        result = ingest_shopify_order(
            db, payload, webhook_id=webhook_id, topic=ingest_topic, historical=historical
        )
        result = result if isinstance(result, dict) else {"status": "error"}
        status = result.get("status")

        if status == "created":
            # A HISTORICAL import books on the raw Shopify id (its refund credit
            # notes read the order as inserted) and takes its linkage here.
            if historical:
                _stamp_order_customer(db, shopify_order_id, customer_id)
            # An order first seen through orders/cancelled | fulfilled |
            # updated (the create webhook was missed) gets its real status now,
            # on the drain as on the pull's catch-up: the body's ONE lifecycle
            # fact through the transition table. The "created" result keeps
            # its shape.
            from .online_order_status import order_fact

            if order_fact(payload) is not None:
                _sync_existing_order_status(db, shopify_order_id, payload, verdict)
                if verdict.get("sync_failed"):
                    # Booked, but its lifecycle fact did not land: the webhook's
                    # retry (a replay of the booked order) applies it (SF03).
                    result["sync_failed"] = verdict["sync_failed"]

        # On a duplicate / replayed delivery the order already exists -> SYNC its
        # status from this payload (it may be an orders/updated or orders/paid that
        # advanced financial_status / fulfillment since the first ingest).
        status_synced = False
        if status in ("duplicate", "replayed"):
            status_synced = _sync_existing_order_status(db, shopify_order_id, payload, verdict)
            if customer_id:
                # Replay repair: an order booked while the link FAILED now
                # resolves -> link it (touches only a customer_link_failed order).
                changed = _stamp_order_customer(
                    db, shopify_order_id, customer_id, only_if_link_failed=True
                )
                if changed is None:
                    # Unlinked until proven otherwise; the drain retries it.
                    verdict.setdefault("sync_failed", "customer link repair failed")
                    customer_id, link_failed = None, True
                elif changed:
                    result["customer_link_repaired"] = True
            # A replay answers with what the ROW holds, not the buyer this
            # delivery happened to resolve: an unflagged historical guest stays
            # one, and a repair that did not land is never claimed.
            stored = _stored_customer_link(db, shopify_order_id)
            if stored is not None:
                customer_id = stored.get("customer_id")
                link_failed = bool(stored.get("customer_link_failed"))
            elif not result.get("customer_link_repaired"):
                # The row could not be read and this delivery wrote no link:
                # what it holds is unknown -- never claim the buyer resolved
                # here; the drain retries (an acknowledged repair above IS
                # what the row holds).
                verdict.setdefault("sync_failed", "customer link unreadable")
                customer_id = None

        result["customer_id"] = customer_id
        if link_failed:
            result["customer_link_failed"] = True
        # The booked order's own shop (ingest returns it: since multi-location
        # PR 5 the shipping shop, not the bucket); the bucket only when ingest
        # names none.
        result["store_id"] = result.get("store_id") or store_id
        if status in ("duplicate", "replayed"):
            result["status_synced"] = status_synced
            result.update(verdict)
        return result
    except Exception as exc:  # noqa: BLE001 - the drain loop must never die here
        logger.warning("[ONLINE_MAP] map_shopify_order failed soft: %s", exc)
        return {"status": "skipped", "reason": f"exception:{type(exc).__name__}"}
