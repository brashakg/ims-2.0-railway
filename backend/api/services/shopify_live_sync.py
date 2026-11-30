"""
IMS 2.0 - Shopify LIVE-PRODUCT SYNC  (owner ruling 2026-09-06)
================================================================
"anytime a product that has already been pushed to shopify, edited or changed
in our ims, it should automatically reflect on shopify. if needed a sync
everyday twice should be done. one before store opening around 9 am and next
at 1 am." -- plus "a dedicated button to sync manually whenever needed by
humans" and "a module/section in settings for superadmin to tweak it".

WHAT THIS IS
------------
A scheduled (default 01:00 + 09:00 IST, daily; SUPERADMIN-tunable through the
policy registry) and manually-pressable sweep that re-pushes every catalogue
product that is ALREADY ON SHOPIFY (carries an ``ecom.shopify_product_id``)
and has been edited since (``ecom.locally_modified``).

FIRST PUBLISH TOO (owner ruling 2026-10-20: "SHOULD BE PUSHED BY AUTOMATIC
SYNC TOO" -- overturns the 09-06 "first publish is a human press")
------------------------------------------------------------------------
A queued product with no Shopify gid is now first-published by the same run,
through the SAME door as Online Store > Push all pending: ``queue_order``,
``push_product_docs`` (``shopify_push.product_push_refusal`` first -- brand
gate incl. never_sell_online, first_publish_not_ready, push locks -- then the
engine's photo / price refusals) and at most ``FIRST_PUBLISH_CAP_PER_SYNC``
(100) real sends per scheduled run -- ``PRODUCT_BATCH_CAP`` (25) when the
manual "Sync live products now" button runs it inside its HTTP request. A refused product stays queued and is named in the run's failures;
what the cap leaves is ``awaiting_first_publish`` and goes out next slot.

ONE ENGINE, ONE SELECTION
-------------------------
The push itself is ``shopify_push.push_product`` behind the SAME three gates as
every other push door (IMS_SHOPIFY_WRITES + SHOPIFY_DISPATCH_MODE=live + creds):
DARK => a SIMULATED plan and zero network. The product-sweep core that
``POST /online-store/push/all-pending`` runs lives HERE (``select_dirty_products``
+ ``push_product_docs``) and the router calls it, so the manual sweep and the
scheduled sync cannot drift apart (the repo's dominant defect class is one rule
implemented twice).

THE SETTINGS (policy registry, SUPERADMIN, global scope)
--------------------------------------------------------
  shopify.live_sync.enabled               bool, default True
  shopify.live_sync.slots                 ["HH:MM", ...] IST, default 01:00 + 09:00
  shopify.live_sync.max_products_per_run  int, default 200
Read on EVERY tick through policy_engine.get_policy (no restart).

THE SCHEDULE
------------
The agents scheduler calls ``scheduled_tick`` every POLL_MINUTES, round the
clock, under BOTH scheduler modes (APScheduler interval job / asyncio loop).
Each tick asks "is an IST slot due?": a slot is due from its HH:MM until
SLOT_GRACE_MINUTES later, so a worker that was down at 01:00 sharp catches up
at 01:05 / 01:10 / ... and a slot missed by more than the grace window is
skipped (never run hours late into the trading day).

THE RUN LOCK
------------
One IST slot runs ONCE, however many workers are alive and however many ticks
land inside the grace window. The claim is an atomic upsert on
``online_sync_runs`` keyed by ``lock_key = "<job>:<IST date> <HH:MM>"`` (a
sparse UNIQUE index, see database/connection.ensure_indexes); the loser sees the
existing doc (or a DuplicateKeyError under a true race) and skips.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from ..utils.ist import IST, now_ist
from . import policy_registry as reg
from . import shopify_push

logger = logging.getLogger(__name__)

JOB_ID = "shopify-live-sync"
SCHEDULER_ACTOR = "scheduler:shopify-live-sync"
MANUAL_SLOT = "manual"
# Tick cadence, in both scheduler modes. A slot missed at :00 is caught by the
# next tick inside the grace window; the lock keeps it to one run.
POLL_MINUTES = 5
# How long after its HH:MM a slot stays claimable ("a missed slot runs on the
# next tick within 55 minutes, never twice").
SLOT_GRACE_MINUTES = 55
RUNS_COLLECTION = "online_sync_runs"
# A live listing the product gate refuses (brand off the website, or push-
# locked): named in the run's failures, still live at its last pushed price.
LIVE_NOT_PUSHED = "LIVE_NOT_PUSHED"
# A never-published product the product gate refuses (brand off the website,
# not finished in IMS, push-locked): named in the run's failures, stays queued.
FIRST_PUBLISH_REFUSED = "FIRST_PUBLISH_REFUSED"
# A live listing of a Never-sell-online brand this run did not take down
# (failed, simulated while dark, or past the sweep cap): named every run.
NEVER_SELL_STILL_LIVE = "NEVER_SELL_STILL_LIVE"
# The Never-sell take-down sweep's OWN per-run cap (review of #1252), never
# charged against max_products_per_run: a listing Shopify always refuses (e.g.
# deleted there by hand -- "Product does not exist") is retried every run, and
# charged to the shared limit it would starve the re-push and first-publish
# passes forever. A run makes at most limit + min(this, limit) attempts.
# ponytail: >25 always-refused never-sell listings would starve the sweep's own
# tail; rotate by last attempt if that ever happens.
NEVER_SELL_SWEEP_CAP = 25


# ---------------------------------------------------------------------------
# Shared helpers (moved here from routers/online_store_push.py so the router and
# the scheduled sync run the SAME code; the router re-imports them by name).
# ---------------------------------------------------------------------------


def connected_db():
    """Underlying DB object (real pymongo Database or seeded MockDatabase) when
    connected, else None. Subscript access (db[name]) works on both."""
    try:
        from ..dependencies import get_db

        conn = get_db()
        if conn is not None and getattr(conn, "is_connected", False):
            return conn.db
    except Exception:  # noqa: BLE001
        pass
    return None


def write_push_audit(result: Dict[str, Any], current_user: dict) -> None:
    """Write a chained audit row for a push ATTEMPT (live OR dry-run). Captures
    the mode + entity + target + ok + shopify_id + error so the owner has an
    immutable record of every push. Fail-soft: any audit error is swallowed so it
    can never undo/block the push (mirrors online_store_images._write_audit)."""
    try:
        from ..dependencies import get_audit_repository

        audit = get_audit_repository()
        if audit is None:
            return
        mode = result.get("mode")
        ok = result.get("ok")
        # A failed push (live or dry-run) is a WARNING so it surfaces in the
        # warnings/critical audit views; a clean push is INFO. A push that
        # carries a `code` while ok (PRICE_NOT_SYNCED: live at the OLD price)
        # is something the operator must act on, so it is a WARNING too.
        severity = "INFO" if ok and not result.get("code") else "WARNING"
        audit.create(
            {
                "action": "ONLINE_STORE_PUSH",
                "entity_type": result.get("entity"),
                "entity_id": result.get("target_id"),
                "user_id": current_user.get("user_id"),
                "severity": severity,
                # Stamp `timestamp` (the field the rest of audit_logs + its
                # (action, timestamp) compound index sort on -- see
                # database/connection.ensure_indexes). AuditRepository.create
                # only sets created_at/updated_at, so without this every
                # ONLINE_STORE_PUSH row was invisible to the timestamp-sorted
                # Activity Log views AND forced the history read onto an
                # unindexed created_at sort. Set to the audit-write instant.
                "timestamp": datetime.now(),
                "details": {
                    "mode": mode,
                    "push_action": result.get("action"),
                    "ok": ok,
                    "shopify_id": result.get("shopify_id"),
                    "error": result.get("error"),
                    "reason": result.get("reason"),
                    "code": result.get("code"),
                    # What IMS did to cause an automatic take-down
                    # (deleted / deactivated) -- services/online_delist.
                    "trigger": result.get("trigger"),
                    # The publish side channel keeps the RAW vendor error
                    # (`error` above is the plain-language line).
                    "publication": result.get("publication"),
                    # The price side channel keeps its RAW vendor error the
                    # same way (PRICE_NOT_SYNCED rides `code` + `error`).
                    "variant_prices": result.get("variant_prices"),
                    # ...and the photo side channel (PHOTOS_NOT_SYNCED).
                    "photos": result.get("photos"),
                },
            }
        )
    except Exception:  # noqa: BLE001 -- audit must never break the push
        pass


def all_docs(db, name: str, strict: bool = False) -> List[Dict]:
    """All docs in a collection (Mongo _id stripped). Fail-soft -> [];
    ``strict``: a read error RAISES (for counts, where [] would read as 0)."""
    try:
        rows = list(db[name].find({}, {"_id": 0}))
        for r in rows:
            if isinstance(r, dict):
                r.pop("_id", None)
        return rows
    except Exception:  # noqa: BLE001
        if strict:
            raise
        return []


def variants_for_product(db, product: Dict) -> List[Dict]:
    """All catalog_variants whose parent is this product -- the UNION of the
    parent_product_id and parent_sku links (online_catalog.variant_rows_for_
    product, the ONE reader). It used to fall back from one link to the other,
    which DROPS every sku-linked row of a parent that also has one id-linked
    row: this is the PRICE push, so that size shipped at the parent's price
    forever. Fail-soft -> []."""
    try:
        from .online_catalog import variant_rows_for_product

        return variant_rows_for_product(db, product)
    except Exception:  # noqa: BLE001
        return []


def select_dirty_products(db) -> Tuple[List[Dict], int, int]:
    """The product push queue: every catalog_products doc whose ecom sub-doc is
    dirty (``locally_modified``), MINUS the rows a human took down by hand and
    the ARCHIVED rows.

    TAKEN DOWN BY HAND -> a sweep NEVER puts it back. The take-down writes
    DRAFT and clears the flag, but any catalogue edit re-queues the row and
    the mapper sends everything except ARCHIVED as ACTIVE -- so without this
    the owner pulls a bad listing, someone edits it to fix it, and the next
    sweep (or the 01:00 sync, unattended) re-lists it mid-fix. Only an
    explicit per-product press clears the marker (a successful publish does).

    ARCHIVED -> skipped quietly (owner 2026-10-29; Website 2 2026-10-23 for a
    listing already on the website). The product gate never pushes an
    archived row (shopify_push.product_push_refusal: a re-push would send
    the taken-down listing back as ACTIVE), so queued it was a red line on
    every sync. THE archived rule is product_master._is_archived; the archive
    door also clears the flag of a never-published row
    (catalog._archive_product) and no queueing door flags an archived one,
    this covers rows queued before they did. Its take-down is its own door.
    This looks at the catalog_products twin only; the gate also refuses a
    never-published twin whose SPINE is archived (the twin itself not), so
    that one still queues and is refused there (a red line, not a skip).

    Returns (dirty_docs, taken_down_skipped, archived_skipped)."""
    from . import product_master as pm

    dirty: List[Dict] = []
    taken_down_skipped = 0
    archived_skipped = 0
    for doc in all_docs(db, "catalog_products"):
        ecom = doc.get("ecom")
        if not (ecom and ecom.get("locally_modified")):
            continue
        # A size variant (is_variant_of) owns no listing: it is never a
        # "live" row, never "awaiting first publish", never swept. Its price
        # and stock ride the PARENT's pass. (Needed even though the create
        # door births it clean: a drawer edit or the discount engine's
        # product-level pass can dirty the child twin.)
        if shopify_push.is_variant_of(doc):
            continue
        if ecom.get("taken_down_at"):
            taken_down_skipped += 1
            continue
        if pm._is_archived(doc):
            archived_skipped += 1
            continue
        dirty.append(doc)
    return dirty, taken_down_skipped, archived_skipped


async def push_product_docs(
    db,
    docs: List[Dict],
    *,
    current_user: dict,
    max_results: Optional[int] = None,
    max_sent: Optional[int] = None,
) -> Dict[str, Any]:
    """Push a list of product docs through ``shopify_push.push_product`` (DARK =>
    SIMULATED) with one audit row each. The shared core of the manual sweep and
    the scheduled live sync.

    The block classification is hoisted ONCE for the whole batch (findings
    #17 + #20): a BLOCKED product is excluded (never consumes a slot, never
    writes a junk MODE_BLOCKED audit row); non-blocked rows are pushed with a
    precomputed blocked=False so push_product does not re-scan the block
    config per product. If the block CONFIG is unreadable (verifiable=False)
    we pass blocked=None so push_product FAILS CLOSED per row (finding #18).
    A product push_product would refuse for its BRAND (push-locked, or kept off
    the website in Brand Master -- shopify_push.product_push_refusal) is
    excluded the same way: counted in blocked_skipped, never a slot, so a queue
    of off-brand products can never starve the ones behind it. It stays queued
    and goes out once its brand is ticked. Each refused doc rides back in
    ``refused`` with the gate's reason, so a caller can name a LIVE listing
    that is now frozen at its last pushed price.

    ``max_results`` caps the rows attempted (every result counts);
    ``max_sent`` caps the rows that reached Shopify -- a photo-less or an
    unpriced-size REFUSAL never did, so it does not count against it (the
    press cap semantics).

    Returns {results, blocked_skipped, refused, sent, cap_reached, limit_reached}."""
    from . import online_block

    skus = [d.get("sku") for d in docs if d.get("sku")]
    blocked_set, block_verifiable = online_block.classify_blocked_skus(db, skus)
    precomputed = False if block_verifiable else None

    results: List[Dict[str, Any]] = []
    refused: List[Tuple[Dict, str]] = []
    blocked_skipped = 0
    sent = 0
    cap_reached = False
    limit_reached = False
    for doc in docs:
        if max_results is not None and len(results) >= max_results:
            limit_reached = True
            break
        if max_sent is not None and sent >= max_sent:
            cap_reached = True
            break
        if block_verifiable and doc.get("sku") in blocked_set:
            blocked_skipped += 1
            continue
        refusal = shopify_push.product_push_refusal(db, doc)
        if refusal:
            blocked_skipped += 1
            refused.append((doc, refusal))
            continue
        variants = variants_for_product(db, doc)
        data = (
            await shopify_push.push_product(db, doc, variants, blocked=precomputed)
        ).to_dict()
        write_push_audit(data, current_user)
        results.append(data)
        if data.get("reason") != "no_photo" and data.get("code") != shopify_push.UNPRICED_SIZE:
            sent += 1
    return {
        "results": results,
        "blocked_skipped": blocked_skipped,
        "refused": refused,
        "sent": sent,
        "cap_reached": cap_reached,
        "limit_reached": limit_reached,
    }


# ---------------------------------------------------------------------------
# THE BATCH CAP (owner ruling 2026-08-25 -- "one press, goes live")
# ---------------------------------------------------------------------------
# Pressing publish now puts products in front of customers immediately, so ONE
# wrong press must affect a BOUNDED number of products, not the whole catalogue.
# 25 is the sane default: small enough that a mistake is 25 listings to take
# down one by one (POST /online-store/push/product/{id}/take-down), large enough that
# the current ~59-item catalogue clears in three presses.
#
# This is a HARD SERVER-SIDE cap on the PRODUCT sweep, not a default the caller
# can raise -- the frontend passes limit=100 explicitly, so a default nobody
# reads would cap nothing. It deliberately does NOT clamp the other entities:
# collections / menus / images / the variant-prices resync do not put a new
# listing in front of a customer, and the resync PAGES through the whole mapped
# set (OS-017) -- clamping it would just make that loop run out of pages.
#
# A capped sweep reports limit_reached=True, so the existing "run again to
# continue" cue fires: a press that stopped early must never read as complete.
#
# Lives here, not in the router, so the press and the manual "Sync live
# products now" button (both run INSIDE an HTTP request) read the one number.
PRODUCT_BATCH_CAP = 25
# The SCHEDULED 01:00 / 09:00 IST run's first-publish cap (owner 2026-10-21:
# up to 100 per sync, so the ~433-product backlog clears in ~4 syncs, ~2
# days). Only the scheduler passes it: it runs in the background, not inside
# a request that could time out. Still bounded by max_products_per_run, which
# the live re-push pass draws on first.
FIRST_PUBLISH_CAP_PER_SYNC = 100


def queue_order(doc: Dict) -> tuple:
    """Where one dirty product sits in the press queue: NEVER-PUSHED rows first,
    then the longest-waiting.

    The cap above is a hard 25 and a withheld publish BURNS a slot (it really
    did reach Shopify) *and* is re-queued -- so in natural collection order 25
    permanently-stuck rows (a broken image host, an unpriced tranche) sit at the
    front of EVERY press forever and the photographed, priced products behind
    them never go live, however often the owner presses. That is the "run again
    to continue" lie one layer down: the sentence promises progress a repeat
    press cannot make.

    `ecom.last_pushed_at` is stamped by _writeback_product on every row that
    reached Shopify, and the re-queue preserves it (read-merge-write of the
    whole sub-doc), so ordering by it drifts a stuck row to the BACK after its
    first attempt -- the cap keeps meaning 25 real write attempts and the queue
    drains. Stringified so a legacy ISO-string stamp and a datetime can never
    raise on comparison.
    """
    stamp = (doc.get("ecom") or {}).get("last_pushed_at")
    return (0, "") if not stamp else (1, str(stamp))




# ---------------------------------------------------------------------------
# Settings (read every tick)
# ---------------------------------------------------------------------------


def live_sync_config() -> Dict[str, Any]:
    """{enabled, slots, max_products_per_run} from the policy registry (global
    scope). Fail-soft to the registry defaults: a settings-store hiccup must
    never turn the sync off OR let a corrupt slot list crash the tick."""
    try:
        from . import policy_engine as pe

        enabled = bool(pe.get_policy(reg.LIVE_SYNC_ENABLED_KEY))
        raw_slots = pe.get_policy(reg.LIVE_SYNC_SLOTS_KEY)
        limit = int(pe.get_policy(reg.LIVE_SYNC_MAX_KEY))
    except Exception:  # noqa: BLE001
        enabled, raw_slots, limit = True, list(reg.LIVE_SYNC_DEFAULT_SLOTS), 200
    try:
        slots = reg.validate_live_sync_slots(raw_slots)
    except ValueError:
        logger.warning("[LIVE-SYNC] stored slots %r invalid -- using defaults", raw_slots)
        slots = list(reg.LIVE_SYNC_DEFAULT_SLOTS)
    return {"enabled": enabled, "slots": slots, "max_products_per_run": max(1, limit)}


# ---------------------------------------------------------------------------
# IST slot arithmetic
# ---------------------------------------------------------------------------


def _as_ist(now: Optional[datetime]) -> datetime:
    """``now`` as a tz-aware IST datetime. None -> IST now. A NAIVE instant is
    the UTC box clock (BUG-104: Railway runs UTC), never IST wall-clock."""
    if now is None:
        return now_ist()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(IST)


def _slot_instants(slots: List[str], ist_day) -> List[Tuple[str, datetime]]:
    """(HH:MM, aware IST instant) for every slot on the IST calendar day."""
    out = []
    for face in slots:
        hh, mm = (int(p) for p in face.split(":"))
        out.append((face, datetime(ist_day.year, ist_day.month, ist_day.day, hh, mm, tzinfo=IST)))
    return out


def _slot_key(face: str, at: datetime) -> str:
    return f"{at.date().isoformat()} {face}"


def due_slot(slots: List[str], now: Optional[datetime] = None) -> Optional[str]:
    """The slot key ("YYYY-MM-DD HH:MM", IST) whose grace window ``now`` falls
    inside -- from the slot's HH:MM up to SLOT_GRACE_MINUTES after it -- or
    None. Yesterday's slots are checked too, so a 23:30 slot is still due at
    00:10. Every tick inside the window maps to the SAME key, which is what
    lets a late tick catch a missed slot without ever running it twice."""
    n = _as_ist(now)
    grace = timedelta(minutes=SLOT_GRACE_MINUTES)
    for day in (n.date() - timedelta(days=1), n.date()):
        for face, at in _slot_instants(slots, day):
            if at <= n < at + grace:
                return _slot_key(face, at)
    return None


def next_slot(slots: List[str], now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """The next configured slot strictly after ``now``: aware ISO instant plus a
    human IST label (rendered server-side so no browser clock can mis-state
    it). None when no slots are configured."""
    n = _as_ist(now)
    cands = [
        (face, at)
        for day in (n.date(), n.date() + timedelta(days=1))
        for face, at in _slot_instants(slots, day)
        if at > n
    ]
    if not cands:
        return None
    face, at = min(cands, key=lambda c: c[1])
    return {
        "slot": _slot_key(face, at),
        "at": at.isoformat(),
        "label": at.strftime("%a %d %b %Y, %H:%M IST"),
    }


# ---------------------------------------------------------------------------
# Run ledger + the slot lock
# ---------------------------------------------------------------------------


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _open_run(db, *, trigger: str, actor: str, slot: str) -> Optional[Dict[str, Any]]:
    """Insert the run doc. For a scheduled slot this IS the lock: an atomic
    upsert on the unique ``lock_key``; if a doc for the slot already exists
    (another worker, or an earlier tick this window) the claim is LOST and None
    is returned. Manual runs never lock -- every press is its own run.

    ponytail: under the no-Mongo MockCollection (local dev only) the upsert
    returns the seeded doc instead of None, so a scheduled claim always reads
    as lost there; prod is real Mongo and tests use the strict fake."""
    doc: Dict[str, Any] = {
        "run_id": uuid.uuid4().hex,
        "job": JOB_ID,
        "trigger": trigger,
        "actor": actor,
        "slot": slot,
        "started_at": _utc_now(),
        "finished_at": None,
        "status": "running",
    }
    coll = db[RUNS_COLLECTION]
    if slot == MANUAL_SLOT:
        coll.insert_one(dict(doc))
        return doc
    lock_key = f"{JOB_ID}:{slot}"
    try:
        before = coll.find_one_and_update(
            {"lock_key": lock_key},
            {"$setOnInsert": doc},
            upsert=True,
            return_document=ReturnDocument.BEFORE,
        )
    except DuplicateKeyError:
        # Two workers upserted the same slot in the same instant; the unique
        # index let exactly one in. We are the other one.
        return None
    if before is not None:
        return None
    doc["lock_key"] = lock_key
    return doc


def _iso(value: Any) -> Any:
    """Datetimes -> aware ISO strings. A doc read back from Mongo carries NAIVE
    UTC; stamp the offset so the browser cannot mistake it for local time."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    return value


def _serialise_run(doc: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not doc:
        return None
    run = {k: _iso(v) for k, v in doc.items() if k not in ("_id", "lock_key")}
    if "photo_warnings" not in run and run.get("failures"):
        # A run saved before photo_warnings existed filed a first-pass photo
        # delay under failures: read it as a warning here, the one reader, so
        # no screen re-spells the rule. A row past the retry cap stays failed.
        def _pending(f: Dict[str, Any]) -> bool:
            return f.get("code") == shopify_push.PHOTOS_NOT_SYNCED and "no longer re-queued" not in str(f.get("error") or "")

        run["photo_warnings"] = [f for f in run["failures"] if _pending(f)]
        run["failures"] = [f for f in run["failures"] if not _pending(f)]
    return run


def last_run(db, trigger: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """The most recent run summary (scheduled or manual; ``trigger`` narrows it
    to one, e.g. "scheduled"), JSON-ready. None when nothing has ever run.
    Cursor sort (not find_one(sort=)) so it reads the same on pymongo, the
    strict fake and the no-Mongo MockCollection. Fail-soft."""
    query: Dict[str, Any] = {"job": JOB_ID}
    if trigger:
        query["trigger"] = trigger
    try:
        rows = list(db[RUNS_COLLECTION].find(query).sort([("started_at", -1)]).limit(1))
    except Exception:  # noqa: BLE001
        return None
    return _serialise_run(rows[0]) if rows else None


def status_block(db) -> Dict[str, Any]:
    """What GET /online-store/push/status reports about the live sync: the
    effective settings, the last run and the next scheduled slot."""
    cfg = live_sync_config()
    nxt = next_slot(cfg["slots"]) if cfg["enabled"] else None
    return {
        "enabled": cfg["enabled"],
        "slots": cfg["slots"],
        "max_products_per_run": cfg["max_products_per_run"],
        "last_run": last_run(db) if db is not None else None,
        "next_slot": nxt,
    }


# ---------------------------------------------------------------------------
# THE SYNC
# ---------------------------------------------------------------------------


async def sync_live_products(
    db,
    *,
    trigger: str,
    actor: str,
    slot: str = MANUAL_SLOT,
    limit: Optional[int] = None,
    first_publish_cap: int = PRODUCT_BATCH_CAP,
) -> Optional[Dict[str, Any]]:
    """First take down every listing still live of a Never-sell-online brand
    (owner 2026-10-22; online_delist, at most min(NEVER_SELL_SWEEP_CAP,
    ``limit``) attempts, NOT charged against ``limit``), then
    re-push every product that is already on Shopify AND dirty, then
    FIRST-publish queued gid-less products (owner ruling 2026-10-20) through
    the Push-all door -- at most ``first_publish_cap`` real sends (default
    PRODUCT_BATCH_CAP, the in-request cap; the scheduler passes
    FIRST_PUBLISH_CAP_PER_SYNC), inside what the ``limit`` ceiling has left
    after the live pass -- then run the stock pass (sync_stock_levels)
    over every listing whose per-shop quantity changed. Runs the
    engine behind the same three gates (DARK => SIMULATED, no network), writes
    the per-product audit rows with ``actor`` as user_id, and persists ONE
    run-summary doc in ``online_sync_runs``.

    ``limit`` defaults to the shopify.live_sync.max_products_per_run setting.
    Returns the run summary, or None when a scheduled ``slot`` was already
    claimed (the run-once lock). Idempotent: a LIVE push clears
    ``locally_modified`` in the engine's write-back, so a re-run after a clean
    run selects nothing."""
    if limit is None:
        limit = live_sync_config()["max_products_per_run"]
    run = _open_run(db, trigger=trigger, actor=actor, slot=slot)
    if run is None:
        logger.info("[LIVE-SYNC] slot %s already claimed -- skipping", slot)
        return None

    # NEVER SELL ONLINE FIRST (owner ruling 2026-10-22). Every listing still
    # live of a brand marked Never sell online -- dirty or not -- goes through
    # the one take-down door (online_delist; dark -> SIMULATED, nothing
    # stamped, so it is retried for real once the gates go live). Catches
    # whatever the brand save left (a failed / timed-out take-down). Runs
    # before the dirty selection so a LIVE take-down (taken_down_at) is not
    # also re-pushed. Bounded by its own cap, OUTSIDE the run ceiling, so a
    # listing Shopify always refuses can never starve the passes below; what
    # the cap leaves is named below.
    from . import online_delist

    try:
        never_sell = online_delist.never_sell_live_listings(db)
    except Exception as e:  # noqa: BLE001 -- the run goes on; next run retries
        logger.warning("[LIVE-SYNC] never-sell read failed: %s", e)
        never_sell = []
    never_sell_rows = await online_delist.take_down_listings(
        db, never_sell[: min(NEVER_SELL_SWEEP_CAP, limit)], actor={"user_id": actor}
    )

    dirty, taken_down_skipped, archived_skipped = select_dirty_products(db)
    live = [d for d in dirty if (d.get("ecom") or {}).get("shopify_product_id")]
    mode = shopify_push.push_mode_status(db)["mode"]

    batch = await push_product_docs(
        db, live, current_user={"user_id": actor}, max_results=limit
    )
    pushed_ok = sum(1 for r in batch["results"] if r.get("ok"))

    # FIRST PUBLISH (owner ruling 2026-10-20). The never-pushed rows, in the
    # Push-all queue order, through the Push-all core with the caller's cap:
    # one gate, one engine -- never a second publish path.
    #
    # THE PASS MUST MAKE PROGRESS (review of #1251). Every never-pushed row
    # shares queue_order's key and a photo-less / unpriced refusal writes
    # nothing back, so if those refusals counted against the run ceiling, 200
    # photo-less rows at the front would use it up on every run and the
    # photographed products behind them would never go out. Such a refusal
    # reaches nobody (it returns before any Shopify call), so here the
    # ceiling -- what the live pass left of it -- bounds SENDS only, like the
    # cap: max_sent is the smaller of the two, and max_results is not set.
    # A gate refusal never takes a slot either; both stay queued and named.
    never = sorted(
        (d for d in dirty if not (d.get("ecom") or {}).get("shopify_product_id")),
        key=queue_order,
    )
    room = max(0, limit - len(batch["results"]))
    first = await push_product_docs(
        db,
        never,
        current_user={"user_id": actor},
        max_sent=min(first_publish_cap, room),
    )
    # 4. What the cap / ceiling left UNCHECKED this run (neither pushed nor
    #    refused) -- told apart from the refused rows in the report.
    first_not_checked = len(never) - len(first["results"]) - first["blocked_skipped"]
    first_published = sum(1 for r in first["results"] if r.get("ok"))
    # Only a LIVE success leaves the queue (a SIMULATED plan published
    # nothing); every other row is still waiting for its first publish.
    awaiting_first_publish = len(never) - sum(
        1
        for r in first["results"]
        if r.get("ok") and r.get("mode") == shopify_push.MODE_LIVE
    )

    results = batch["results"] + first["results"]
    refused_no_photo = sum(1 for r in results if r.get("reason") == "no_photo")
    publish_withheld = sum(1 for r in results if r.get("reason") == "publish_withheld")
    # Live, but at the OLD price (ok=True + code): its own count, and it rides
    # the failures list so the last-run panel names the product.
    price_not_synced = sum(
        1 for r in results if r.get("code") == shopify_push.PRICE_NOT_SYNCED
    )
    # Live, but its photos are not IMS's photos in IMS's order: same treatment.
    photos_not_synced = sum(
        1 for r in results if shopify_push.photo_sync_state(r) == "pending"
    )
    photos_failed = sum(1 for r in results if shopify_push.photo_sync_state(r) == "failed")
    # `failed` = did not reach the website. A live product whose photos
    # failed is in pushed_ok and in photos_failed (its own red count), never
    # here -- the same rule as price_not_synced.
    failed = sum(
        1
        for r in results
        if not r.get("ok") and r.get("reason") not in ("no_photo", "publish_withheld")
    )
    by_id = {(d.get("id") or d.get("product_id")): d for d in dirty}
    failures = []
    variant_warnings = []
    for r in results:
        for item in shopify_push.missing_option_holds(r.get("listing")) if r.get("ok") else []:
            variant_warnings.append({
                "product_id": r.get("target_id"),
                "sku": item.get("sku"),
                "code": item.get("code"),
                "reason": item.get("reason"),
                "error": f"{item.get('sku')} left off website page: {item.get('reason')}",
            })
        if shopify_push.only_missing_options(r):
            continue  # Partial success is named by sibling, not a failed lead.
        # Clean, or live with only its photos still attaching (named in
        # photo_warnings below): not a failure row.
        if r.get("ok") and r.get("code") in (None, "", shopify_push.PHOTOS_NOT_SYNCED):
            continue
        doc = by_id.get(r.get("target_id"), {})
        failures.append(
            {
                "product_id": r.get("target_id"),
                "sku": doc.get("sku"),
                "name": doc.get("name") or doc.get("title"),
                "code": r.get("code"),
                "reason": r.get("reason"),
                "error": r.get("error"),
            }
        )

    # Collect independently: a partial variant warning or another failure
    # must not hide this first-pass photo state (or vice versa).
    photo_warnings = []
    for result in results:
        if shopify_push.photo_sync_state(result) != "pending":
            continue
        doc = by_id.get(result.get("target_id"), {})
        photo_warnings.append({
            "product_id": result.get("target_id"), "sku": doc.get("sku"),
            "name": doc.get("name") or doc.get("title"),
            "code": shopify_push.PHOTOS_NOT_SYNCED,
            "error": (result.get("photos") or {}).get("message") or shopify_push._PHOTOS_NOT_SYNCED_MSG,
        })

    # LIVE BUT REFUSED: a listing already on the website whose brand was
    # switched off in Brand Master (or push-locked) is not pushed, so it keeps
    # selling at its last pushed price and title. Name it, never just count it;
    # taking it down stays a human press (Online Store > Take down).
    swept = {f.get("sku") for f in never_sell}
    for f, row in zip(never_sell, never_sell_rows + [None] * len(never_sell)):
        if row is not None and row["ok"] and row["mode"] == shopify_push.MODE_LIVE:
            continue  # taken down this run
        if row is None:
            why = "not reached this run (take-down cap) -- still live; next run takes it down"
        elif not row["ok"]:
            why = "take-down failed (%s) -- still live; retried next run" % row["error"]
        else:
            why = "Shopify writes are off -- would be taken down; still live"
        failures.append(
            {
                "product_id": f.get("id"),
                "sku": f.get("sku"),
                "name": None,
                "code": NEVER_SELL_STILL_LIVE,
                "reason": online_delist.REASON_NEVER_SELL,
                "error": "brand '%s' is Never sell online: %s" % (f.get("brand"), why),
            }
        )
    for doc, refusal in batch["refused"]:
        if doc.get("sku") in swept:
            continue  # named once, above
        failures.append(
            {
                "product_id": doc.get("id") or doc.get("product_id"),
                "sku": doc.get("sku"),
                "name": doc.get("name") or doc.get("title"),
                "code": LIVE_NOT_PUSHED,
                "reason": refusal,
                "error": "%s -- still live on the website at its last pushed price; "
                "take it down (Online Store > Take down) or switch the brand on" % refusal,
            }
        )
    # NOT FIRST-PUBLISHED: the gate's reason, per product; it stays queued.
    for doc, refusal in first["refused"]:
        failures.append(
            {
                "product_id": doc.get("id") or doc.get("product_id"),
                "sku": doc.get("sku"),
                "name": doc.get("name") or doc.get("title"),
                "code": FIRST_PUBLISH_REFUSED,
                "reason": refusal,
                "error": "%s -- not on the website yet; stays queued" % refusal,
            }
        )

    # STOCK, AFTER THE PRODUCT PASS (#1125 folded in): the same
    # sync_stock_levels the manual sweep runs, so quantities are refreshed
    # twice daily too. Its counts ride the run summary (the run ledger IS the
    # record here; the per-product audit rows stay per-product). Fail-soft:
    # the product pushes already happened, a stock error is recorded, never
    # raised.
    try:
        stock = (await shopify_push.sync_stock_levels(db)).to_dict()
    except Exception as e:  # noqa: BLE001
        logger.warning("[LIVE-SYNC] stock pass failed: %s", e)
        stock = {"ok": False, "error": str(e), "payload": {}}
    stock_payload = stock.get("payload") or {}

    # ONE strict read of the listings on the website for the collections,
    # the membership view and the menu (collection_membership.online_facts):
    # the registry makes a collection only where the menu and the view count
    # a product. An unreadable catalogue skips all three (the last
    # collections, view and pushed menu stand) instead of reading as "no
    # products".
    from . import collection_materializer, collection_membership, generated_menu

    unreadable = ""
    try:
        facts = collection_membership.online_facts(db, strict=True)
    except Exception as e:  # noqa: BLE001
        logger.warning("[LIVE-SYNC] listings unreadable, collections and menu skipped: %s", e)
        facts = None
        unreadable = f"listings unreadable, the last collections, view and pushed menu stand: {e}"

    # THE IMS COLLECTIONS (owner 2026-10-19): re-derived from the listings
    # now on the website and the changed ones sent, so a collection appears
    # with its first product without anyone pressing. Fail-soft, like stock.
    if facts is None:
        collections = {"error": unreadable}
    else:
        try:
            collections = await shopify_push.sync_collections(db, facts=facts)
        except Exception as e:  # noqa: BLE001
            logger.warning("[LIVE-SYNC] collections pass failed: %s", e)
            collections = {"error": str(e)}

    # THE MEMBERSHIP VIEW, then THE WEBSITE MENU (owner 2026-10-29): the
    # collection_products cache is refreshed from the one membership rule,
    # and the generated main menu is rebuilt from the collections that now
    # have products and pushed only when it changed. The collections this
    # run just pushed are handed in: Shopify is still counting them, so the
    # menu waits a run rather than trust a zero for them. Fail-soft.
    if facts is None:
        menus = {"menus": [], "error": unreadable}
    else:
        try:
            collection_materializer.materialize_all(db, facts=facts)
        except Exception as e:  # noqa: BLE001
            logger.warning("[LIVE-SYNC] membership view refresh failed: %s", e)
        try:
            menus = await generated_menu.sync_generated_menus(
                db, {"user_id": actor}, facts=facts, fresh=collections.get("pushed") or [])
        except Exception as e:  # noqa: BLE001
            logger.warning("[LIVE-SYNC] menu pass skipped: %s", e)
            menus = {"menus": [], "error": f"menu pass skipped, the last pushed menu stands: {e}"}

    summary = {
        "finished_at": _utc_now(),
        "status": "done",
        "mode": mode,
        "selected": len(live),
        "attempted": len(results),
        "pushed_ok": pushed_ok,
        "failed": failed,
        "photos_failed": photos_failed,
        "photo_warnings": photo_warnings,
        "refused_no_photo": refused_no_photo,
        "publish_withheld": publish_withheld,
        "price_not_synced": price_not_synced,
        "photos_not_synced": photos_not_synced,
        "variant_warnings": variant_warnings,
        "first_publish_queued": len(never),
        "first_published": first_published,
        "first_publish_refused": len(first["refused"]),
        "first_publish_cap": first_publish_cap,
        "first_publish_cap_reached": first["cap_reached"] and room >= first_publish_cap,
        "first_publish_not_checked": first_not_checked,
        "awaiting_first_publish": awaiting_first_publish,
        "taken_down_skipped": taken_down_skipped,
        # Archived, never published: out of the queue, not a refusal.
        "archived_skipped": archived_skipped,
        "blocked_skipped": batch["blocked_skipped"] + first["blocked_skipped"],
        "live_not_pushed": len(batch["refused"]),
        "never_sell_live": len(never_sell),
        "never_sell_taken_down": sum(
            1 for r in never_sell_rows if r["ok"] and r["mode"] == shopify_push.MODE_LIVE
        ),
        "limit": limit,
        # The ceiling (not the cap) stopped the first-publish pass early.
        "limit_reached": batch["limit_reached"]
        or len(never_sell) > len(never_sell_rows)
        or (first["cap_reached"] and room < first_publish_cap),
        "failures": failures,
        "collections": collections,
        "menus": menus,
        "stock": {
            "ok": bool(stock.get("ok")),
            # A pass that counted nothing (an unread catalogue) has no
            # count: None, so the card prints "-", never "0 changed".
            "changed": stock_payload.get("changed"),
            "synced": stock_payload.get("synced"),
            "failed": stock_payload.get("failed"),
            "code": stock.get("code"),
            "error": stock.get("error"),
        },
    }
    try:
        db[RUNS_COLLECTION].update_one({"run_id": run["run_id"]}, {"$set": summary})
    except Exception as e:  # noqa: BLE001 -- the pushes already happened; log, never raise
        logger.warning("[LIVE-SYNC] run summary write failed: %s", e)
    run.update(summary)
    logger.info(
        "[LIVE-SYNC] %s run (%s) mode=%s selected=%s ok=%s failed=%s "
        "refused=%s withheld=%s price_not_synced=%s photos_not_synced=%s "
        "first_published=%s first_publish_refused=%s not_checked=%s "
        "awaiting_first_publish=%s",
        trigger, slot, mode, len(live), pushed_ok, failed,
        refused_no_photo, publish_withheld, price_not_synced, photos_not_synced,
        first_published, len(first["refused"]), first_not_checked,
        awaiting_first_publish,
    )
    return _serialise_run(run)


async def scheduled_tick(now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """What the scheduler calls every POLL_MINUTES. Reads the settings, asks
    whether a slot is due, claims it and runs once. Disabled, no slot due, no
    DB, or slot already claimed -> None. Never raises."""
    try:
        cfg = live_sync_config()
        if not cfg["enabled"]:
            return None
        slot = due_slot(cfg["slots"], now)
        if slot is None:
            return None
        db = connected_db()
        if db is None:
            logger.warning("[LIVE-SYNC] slot %s due but no DB connected -- skipped", slot)
            return None
        return await sync_live_products(
            db,
            trigger="scheduled",
            actor=SCHEDULER_ACTOR,
            slot=slot,
            limit=cfg["max_products_per_run"],
            first_publish_cap=FIRST_PUBLISH_CAP_PER_SYNC,
        )
    except Exception as e:  # noqa: BLE001 -- a scheduler job must never kill the loop
        logger.error("[LIVE-SYNC] scheduled run failed: %s", e, exc_info=True)
        return None
