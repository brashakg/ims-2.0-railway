"""
IMS 2.0 - Shopify REFUND -> GST credit note + restock  (BVI-retirement phase 0)
================================================================================
THE GAP this closes: IMS ingests Shopify ORDERS (shopify_ingest / online_order_
mapper) and mints the GST tax invoice, but NOTHING has ever handled a Shopify
`refunds/create` webhook. BVI handled refunds today; when BVI is retired, a
Shopify refund would silently produce NO GST output-tax reversal (a compliance
gap) and NO stock restock (an oversell / lost-inventory gap). This module fills
that in, REUSING the in-store return machinery rather than reinventing it.

WHAT A SHOPIFY REFUND PRODUCES IN IMS (mirrors an in-store return exactly):
  (a) a GST CREDIT NOTE against the original online order's invoice -- an output
      tax REVERSAL. We do NOT invent GST math: the gross the customer paid for a
      refunded unit is recovered from the ORIGINAL IMS order line via
      returns.py `_priced_return_lines` (the same (taxable_value+tax_amount)/qty
      resolution the till uses), and the tax is backed OUT of that gross with
      returns_engine.gst_breakup_lines PER LINE (exact for mixed GST rates) --
      the identical credit-note reversal an in-store CREDIT_NOTE runs. When a
      customer is resolved, the credit note is recorded to `credit_note_ledger`
      via returns.py `_issue_store_credit` (the SAME ledger the GSTR-1 CDNR
      report reads) UNDER THE ORIGINAL ORDER'S STORE, stamped with the real
      taxable/tax split, so the reversal flows into GST reporting under the right
      GSTIN exactly like a counter credit note.
  (b) a STOCK RESTOCK of the refunded serialized units back to the FULFILLING
      store, reusing returns.py `_restock_good_items` (re-activate the original
      SOLD unit, else mint a fresh AVAILABLE one) -- the same restock path a
      counter return runs. Shopify's per-line restock_type is honoured.

AMOUNT RECONCILIATION: the credit note is computed from the ORIGINAL billed
gross, but Shopify may have refunded a DIFFERENT amount (a partial / goodwill
refund). We read the amount Shopify actually refunded from the payload and, when
it differs from the computed gross beyond a small epsilon, force the review-queue
row to DISCREPANCY and NEVER auto-post -- an accountant reconciles.

STORE CREDIT NEVER EXCEEDS MONEY HELD (_store_credit_allowance): the GST credit
note always reverses the whole refund, but the customer's REDEEMABLE store credit
is only the money IMS actually collected for the order (amount_paid) and has not
already given back -- by this refund's own Shopify transactions (card, UPI, a
manual refund by hand, a gift card), by Shopify's whole-order refund, by an
earlier Shopify refund or a counter return. A never-paid order (COD cancelled
before shipping) gives zero; anything that cannot be read gives zero (fail
closed) and the review row says why in plain words.

IDEMPOTENT on the Shopify refund id (CLAIM-FIRST): the AUTO path INSERTS the
`returns` doc stamped with the refund id (backed by a unique partial index)
BEFORE issuing credit / restock, so a redelivery mid-flight hits the unique index
(-> duplicate) rather than double-crediting. A prior review-queue row also blocks
a replay -- EXCEPT an UNMATCHED row (order arrived after the refund), which stays
reprocessable once the order is ingested.

REFUND POLICY (safe for a LIVE business):
  * DEFAULT = ACCOUNTANT REVIEW QUEUE. We do NOT auto-post financial entries. The
    computed credit note + proposed restock are written to `shopify_refund_review`
    as a PENDING item for an accountant to CONFIRM (see the consumer router
    routers/online_store_refund_reviews.py). Nothing hits the ledger or stock.
  * AUTO (opt-in, DARK by default) = auto-credit-note + auto-restock. Gated behind
    `SHOPIFY_REFUND_AUTO` (env) OR the shopify integration config flag
    `refund_auto`.
  BOTH code paths are built; the default is the queue. See `_refund_auto_enabled`.

FAIL-SOFT, end to end: a bad/partial payload, an unresolved order, or a DB error
yields a logged, structured SKIP/QUEUE result and NEVER raises (the NEXUS drain
loop must keep ticking).

PUBLIC API:
    handle_shopify_refund(db, payload, *, webhook_id=None, topic=None) -> dict
    post_from_review(db, review) -> dict   (used by the accountant consumer route)
"""

from __future__ import annotations

import logging
import math
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from .online_order_status import GOODS_OUT

from .shopify_lookup import find_by_shopify_id

logger = logging.getLogger(__name__)

_REVIEW_COLLECTION = "shopify_refund_review"
_RETURNS_COLLECTION = "returns"

# SF03: how long a claim (a PENDING returns doc, or a re-drive's
# reprocessing_at) may sit unfinished before the run that took it is taken for
# dead and a retry may finish it under the same claim. The inbox drain's lease
# (NexusAgent.WEBHOOK_PROCESSING_LEASE); a live post finishes in seconds.
_CLAIM_STALE_SECONDS = 15 * 60


# A post's `reason` when its credit landed but the return's own record could
# not be saved as finished (status "error": retried, never read as done).
NOT_FINALIZED = "return_not_finalized"
# A post's `reason` when no claim could be saved or read back: nothing booked.
NOT_CLAIMED = "refund_not_claimed"

# What an unfinished refund's review row (and its Confirm answer) says, so
# nobody books the credit by hand or rejects the row meanwhile.
NOT_FINISHED_NOTE = (
    "Not finished yet: this refund's record could not be saved as finished, though its "
    "store credit may already be booked. Nothing is lost and nothing will be booked twice. "
    "Do not book anything by hand. The system finishes it by itself within about half an "
    "hour; you can also confirm it again here after 15 minutes. The row stays open until then."
)
# ... and when IMS cannot tell whether the refund's record (its claim) was
# saved at all: nothing was booked by this press. Only the review door shows
# it (the default, non-AUTO mode), where nothing re-drives a refund that was
# never claimed, so it never promises IMS finishes it by itself (D154(3),
# F-1397-Q): a later Confirm does, once the refund index can be read again.
CLAIM_UNKNOWN_NOTE = (
    "Not finished yet: IMS could not tell whether this refund's record was saved, so nothing "
    "was booked by this press. Do not give the credit by hand: a later Confirm completes it "
    "once IMS can check the refund's record (its refund index) again. Nothing will be booked "
    "twice. Confirm it again here after 15 minutes if the row is still open."
)


def is_unfinished(doc: Optional[Dict[str, Any]]) -> bool:
    """THE definition of an online refund that is unfinished: a post claimed it
    (a first attempt's claim, or a re-drive's re-claim, which puts the return
    back to PENDING too) and it is not yet credited. The tick, the duplicate
    answer, the Reject guard and the counter's refund readers all ask this."""
    return (bool(doc) and isinstance(doc.get("shopify_refund_id"), str)
            and doc.get("status") == "PENDING" and doc.get("credit_note_issued") is not True)


def _claim_touched(doc: Dict[str, Any]) -> str:
    """When the claim was last taken: its insert, or a re-drive's re-claim."""
    return max(str(doc.get("created_at") or ""), str(doc.get("reprocessing_at") or ""))

# How far back the scheduled tick looks for a refund to finish (the loyalty
# sweep's reach): an older claim is history, left to a person's Confirm.
_FINISH_REACH_DAYS = 7
_UNFINISHED_REF = "shopify_refund_unfinished:"


def _stale_cutoff() -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=_CLAIM_STALE_SECONDS)).isoformat()


def _claim(returns_coll, claim_doc: Dict[str, Any]) -> str:
    """Insert the claim-first returns doc. "claimed": this run holds the claim.
    "exists": a returns doc of another run already carries the refund id.
    "none": no claim was saved -- the caller books NOTHING. "unknown": the
    insert's answer was lost and the read-back failed too -- the caller books
    nothing, and says the claim may exist (a stale claim is finished later).

    A write error that is not a duplicate key does not say whether the write
    landed (a lost acknowledgement), so the stored doc decides: this run's own
    return id and claim stamp on it mean the claim is held, and the post goes
    on under it exactly as if the insert had answered."""
    try:
        returns_coll.insert_one(dict(claim_doc))
        return "claimed"
    except Exception as exc:  # noqa: BLE001
        if _is_dup_key(exc):
            return "exists"
        logger.warning("[SHOPIFY_REFUND] claim insert not acknowledged: %s", exc)
    try:
        doc = returns_coll.find_one({"shopify_refund_id": claim_doc["shopify_refund_id"]})
    except Exception as exc:  # noqa: BLE001
        logger.error("[SHOPIFY_REFUND] claim cannot be read back: %s", exc)
        return "unknown"
    if not doc:
        return "none"
    mine = all(doc.get(k) == claim_doc[k] for k in ("return_id", "created_at"))
    return "claimed" if mine else "exists"


def _finalize_landed(returns_coll, refund_id: str, stamp: str) -> bool:
    """True when the finalize write whose answer was lost is on the stored doc
    (its own updated_at stamp). Unreadable -> False (not finished: retried)."""
    try:
        doc = returns_coll.find_one({"shopify_refund_id": refund_id})
    except Exception:  # noqa: BLE001
        return False
    return bool(doc) and doc.get("updated_at") == stamp and doc.get("status") != "PENDING"


def stale_unfinished_claims(db) -> List[Dict[str, Any]]:
    """The unfinished refunds (is_unfinished) whose claim is old enough to be
    claimed again (_claim_stale_refund_for_retry's own staleness) and was taken
    inside the tick's reach. May raise (the tick logs it)."""
    stale = _stale_cutoff()
    reach = (datetime.now(timezone.utc) - timedelta(days=_FINISH_REACH_DAYS)).isoformat()
    docs = db.get_collection(_RETURNS_COLLECTION).find({
        "source": "shopify", "status": "PENDING", "credit_note_issued": {"$ne": True}})
    return [d for d in docs if is_unfinished(d) and reach <= _claim_touched(d) < stale]


def raise_unfinished_task(claim: Dict[str, Any]) -> None:
    """The visible exception (owner 2026-11-07) for a refund the scheduled tick
    could not finish. ONE task per refund, ever (its id is the refund's): a
    person who closed it is not told again every tick. Fail-soft."""
    try:
        from ..dependencies import get_task_repository
        from .task_triggers import _person_holding, create_system_task

        refund_id = claim.get("shopify_refund_id")
        ref = claim.get("order_number") or claim.get("order_id")
        # To a person who can open Online Refunds (the books are the
        # accountant's; an admin when nobody holds that role).
        holder = (_person_holding("ACCOUNTANT", None, any_store=True)
                  or _person_holding("ADMIN", None, any_store=True))
        create_system_task(
            get_task_repository(),
            title=f"Shopify refund on order {ref}: not finished - do not book it by hand",
            description=(
                f"Shopify refund {refund_id} on order {ref} was confirmed but its record could "
                "not be saved as finished; its store credit may already be booked. The system "
                "tries again every few minutes, books nothing twice and closes this task itself "
                "once the refund is finished. Do not book the credit by hand and do not reject "
                "the refund. If Online Refunds shows it, you can also press Confirm there again. "
                "If this task stays open for a day, tell support."
            ),
            priority="P1",
            category="Accounts",
            store_id=claim.get("store_id"),
            dedupe_ref=f"{_UNFINISHED_REF}{refund_id}",
            assigned_to=holder,
            task_id=f"TSK-REFUND-{refund_id}",
            extra={"link": "/online-store/refund-reviews",
                   "payload": {"order_id": claim.get("order_id"), "return_id": claim.get("return_id"),
                               "refund_id": refund_id}},
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("[SHOPIFY_REFUND] unfinished-refund task not raised for %s: %s",
                     claim.get("shopify_refund_id"), exc)


def _close_unfinished_task(refund_id: str) -> None:
    """The refund is finished: its open task, if any, closes. Fail-soft."""
    try:
        from ..dependencies import get_task_repository
        from .task_triggers import active_tasks

        repo = get_task_repository()
        if repo is None:
            return
        for task in active_tasks(repo, f"{_UNFINISHED_REF}{refund_id}"):
            repo.complete_task(task["task_id"], notes="The refund was finished; nothing was booked twice.")
    except Exception as exc:  # noqa: BLE001
        logger.error("[SHOPIFY_REFUND] unfinished-refund task not closed for %s: %s", refund_id, exc)


def _unfinished_claim(db, refund_id: str) -> Optional[Dict[str, Any]]:
    """The refund's returns doc when it is unfinished (is_unfinished), else
    None. A read that fails RAISES (decisions D13 and D118; find_by_shopify_id,
    the lookup _refund_already_processed uses, also raises when the database
    is not connected): no answer is never "nobody holds it" -- the caller
    answers an error that is retried (CLAIM_UNREADABLE), never "duplicate"."""
    doc = find_by_shopify_id(db, _RETURNS_COLLECTION, "shopify_refund_id", refund_id)
    return doc if is_unfinished(doc) else None


def _finish_points_step(db, refund_id: str) -> None:
    """A refund already credited is finished EXCEPT, perhaps, its points step:
    the post stores that obligation with its claim, before anything posts
    (loyalty_reversal_failed), and clears it once the points are back. The
    refund sent again (a webhook redelivery, a second Confirm) runs that one
    step through the loyalty sweep's own per-return rule -- never a second
    credit note or restock. A return made before the flag existed carries
    none and is left alone. Never raises."""
    try:
        coll = db.get_collection(_RETURNS_COLLECTION)
        doc = coll.find_one({"shopify_refund_id": refund_id, "status": "COMPLETED",
                             "loyalty_reversal_failed": True,
                             "loyalty_exception_closed": {"$ne": True}})
        if doc:
            from ..routers.loyalty import settle_return_points

            settle_return_points(coll, doc)
    except Exception as exc:  # noqa: BLE001
        logger.error("[SHOPIFY_REFUND] refund=%s points step not finished (the sweep retries): %s",
                     refund_id, exc)


# Decision D103(1): the order-history import (shopify_ingest) claims a refund
# with the same returns doc a live door does, written UNFINISHED and stamped
# finished once its credit-note ledger row is stored. While it is unfinished
# the refund is the import's: a live door (the webhook, the status sweep, the
# accountant's Confirm) books nothing for it, never re-claims it and never
# answers a silent "duplicate" -- it says the import holds it. The next
# import run finishes it.
_IMPORT_SOURCE = "shopify_order_history"
HELD_BY_IMPORT = "held_by_import"
HELD_BY_IMPORT_TEXT = (
    "The order-history import has claimed this refund and has not finished booking it, "
    "so nothing was booked here (no credit note, no restock, no store credit). The import "
    "must be run again to finish it (ask support); it books this refund once."
)


# Decision D119: an OLDER worker (the code before this claim existed) takes a
# PENDING claim over as a dead run's once it is 15 minutes old by its
# `created_at` -- and the import's claim is dated with the refund's own
# historical date, so it is "stale" the moment it is stored. That worker then
# books a credit note under the claim's return id and the import a second one
# under its own key. The import's unfinished claim therefore carries a
# `reprocessing_at` that never ages: every leg of the old takeover needs it
# absent or older than the cutoff, so an old worker reads the claim as held
# by a run still at work (it books nothing), and still reads the refund as
# claimed, never as absent. Removed when the claim is stamped finished. This
# version's own doors never look at it (they stop at the claim's `source`).
IMPORT_CLAIM_MARKER = "9999-12-31T23:59:59+00:00"

# Decision D118: a live door reads a refund's claim strictly. A read that
# fails is answered as an error the caller retries (the webhook's inbox row is
# recorded failed, the accountant's row stays open) -- never "duplicate".
CLAIM_UNREADABLE = "claim_unreadable"
CLAIM_UNREADABLE_TEXT = (
    "This refund's record could not be read just now, so nothing was booked here "
    "(no credit note, no restock, no store credit)."
)


def _claim_unreadable(refund_id: str, **extra: Any) -> Dict[str, Any]:
    """The answer of a live door whose read of the refund's claim failed."""
    return {"status": "error", "reason": CLAIM_UNREADABLE, "error": CLAIM_UNREADABLE_TEXT,
            "refund_id": refund_id, "credit_note_issued": False,
            "store_credit_reason": CLAIM_UNREADABLE_TEXT, **extra}


# Decision D125: a live door never books without its claim. NOT_CLAIMED (its
# `reason`, defined above with the claim's own rule `_claim`) is its answer
# when no claim could be saved or read back: an error the caller retries (the
# webhook's inbox row is recorded failed, the accountant's row stays open),
# with nothing booked.
NOT_CLAIMED_TEXT = (
    "This refund's record could not be saved just now, so nothing was booked here "
    "(no credit note, no restock, no store credit)."
)
CLAIM_UNKNOWN_TEXT = (
    "IMS could not tell whether this refund's record was saved, so nothing was booked here "
    "(no credit note, no restock, no store credit). Do not give the credit by hand: confirm "
    "it again after 15 minutes if the row is still open."
)


def import_holds(db, refund_id: str) -> bool:
    """True while the order-history import's claim of this refund is
    unfinished (_unfinished_claim, source shopify_order_history). A read
    that fails RAISES (decision D118)."""
    return (_unfinished_claim(db, refund_id) or {}).get("source") == _IMPORT_SOURCE


def _raise_s34_task(order: Dict[str, Any], return_id: Optional[str], refund_id: Any, why: str) -> None:
    """The CA's task for a Shopify refund past the credit-note window. Fail-soft."""
    try:
        from ..dependencies import get_task_repository
        from .task_triggers import create_system_task

        ref = order.get("order_number") or order.get("order_id")
        create_system_task(
            get_task_repository(),
            title=f"Shopify refund on order {ref}: past the credit-note deadline - for the CA",
            description=(f"{why} The refund was recorded with NO credit note (any store credit is "
                         f"booked as a plain adjustment). Return {return_id}, Shopify refund {refund_id}."),
            priority="P2",
            category="Accounts",
            store_id=order.get("store_id"),
            dedupe_ref=f"shopify_refund_s34:{refund_id}",
            extra={"payload": {"order_id": order.get("order_id"), "return_id": return_id}},
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("[SHOPIFY_REFUND] section 34 task not raised for %s: %s", refund_id, exc)


def _raise_unreadable_date_task(order: Dict[str, Any], refund_id: Any) -> None:
    """An admin's task to fix an order whose invoice date cannot be read (its
    Shopify refund posts no credit until it is). Deduped per order. Fail-soft."""
    try:
        from ..dependencies import get_task_repository
        from .task_triggers import create_system_task

        ref = order.get("order_number") or order.get("order_id")
        create_system_task(
            get_task_repository(),
            title=f"Order {ref}: invoice date cannot be read - fix it",
            description=(f"Shopify refund {refund_id} on order {ref} posted no store credit: the order's "
                         "invoice date cannot be read, so its credit-note deadline (section 34) cannot be "
                         "checked. Correct the order's invoice date, then confirm the refund again."),
            priority="P2",
            category="Accounts",
            store_id=order.get("store_id"),
            dedupe_ref=f"order_invoice_date_unreadable:{order.get('order_id')}",
            extra={"payload": {"order_id": order.get("order_id"), "refund_id": refund_id}},
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("[SHOPIFY_REFUND] unreadable-date task not raised for %s: %s", refund_id, exc)


def _posted_credit(db, return_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """The credit-note ledger row an earlier attempt of this return already
    wrote (its ref is the return id), so a re-drive never posts it twice.
    RAISES when the ledger cannot be read (decision D13): "could not check" is
    not "the dead run posted nothing" -- a None here sends the re-drive on to
    post (or to finalize CREDIT_FAILED), and past the section 34 window that
    second row is ADJUSTED while the old one stays ISSUED."""
    if not return_id:
        return None
    ledger = db.get_collection("credit_note_ledger")
    from . import store_credit_ledger as scl

    row = ledger.find_one({"ref": return_id, "type": scl.CREDIT_NOTE_TYPE}) if ledger is not None else None
    if row:
        row = dict(row)
        row.pop("_id", None)
    return row


def _credit_row_written(db, return_id: Optional[str]) -> bool:
    """A live (not VOID) credit ledger row of this return exists, or the
    ledger cannot be read: its balance move may have landed. Never raises."""
    try:
        return db.get_collection("credit_note_ledger").find_one(
            {"ref": return_id, "type": {"$ne": "VOID"}}) is not None
    except Exception:  # noqa: BLE001 -- unreadable is no answer, never "nothing"
        return True


# Rupee tolerance when reconciling the computed credit-note gross against what
# Shopify actually refunded. Absorbs GST rounding dust (a paisa or two on a
# multi-line refund) while still catching a real mismatch (a Rs 200 goodwill
# refund vs a Rs 7,000 computed credit note).
_AMOUNT_EPS = 1.0

# Shopify per-line restock intent -> should this returned unit go back on the
# shelf. "no_restock" is an explicit hold; everything else (return / cancel /
# legacy_restock) restocks. Absent -> defer to the refund-level `restock` flag.
_RESTOCK_TYPES_ON = {"return", "cancel", "legacy_restock"}

# A refund transaction in these states moved no money. Any other state (success,
# pending) means Shopify sent -- or is sending -- that money back.
_TXN_NO_MONEY = {"failure", "error"}


def _norm(value: Any) -> str:
    return str(value or "").strip()


def _f(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _is_dup_key(exc: Exception) -> bool:
    """True when an insert failed on a unique index (pymongo DuplicateKeyError or
    the in-memory test emulator's equivalent). Portable across both."""
    name = type(exc).__name__
    if name == "DuplicateKeyError":
        return True
    msg = str(exc).lower()
    return "e11000" in msg or "duplicate key" in msg


def _ensure_unique_refund_index(db, collection: str, strict: bool = False) -> None:
    """Lazily create a UNIQUE PARTIAL index on `<collection>.shopify_refund_id`
    (only over docs that carry a string refund id -- legacy / in-store rows with
    no refund id are unaffected). Built the same idempotent way webhooks.py builds
    uniq_webhook_event_id. Fail-soft: never raises -- unless ``strict`` (the
    order-history import, PR #1423 review F-1423-G, and the live refund doors'
    claim, F-1423-L): a claim of a refund is only a claim while this index
    holds, so an index that cannot be confirmed RAISES and nothing is booked."""
    if db is None:
        if strict:
            raise RuntimeError("no database")
        return
    try:
        coll = db.get_collection(collection)
        if coll is None:
            if strict:
                raise RuntimeError(f"no {collection} collection")
            return
        coll.create_index(
            "shopify_refund_id",
            unique=True,
            partialFilterExpression={"shopify_refund_id": {"$type": "string"}},
            name="uniq_shopify_refund_id",
        )
    except Exception:  # noqa: BLE001 -- index build must never break the drain
        if strict:
            raise
        logger.debug("[SHOPIFY_REFUND] index build skipped for %s", collection, exc_info=True)


def _claim_stale_refund_for_retry(returns_coll, refund_id: str, now: str,
                                  also_set: Optional[Dict[str, Any]] = None):
    """The claim-first insert hit the unique index -- a `returns` doc ALREADY
    carries this refund id. Decide ATOMICALLY whether that is a genuine duplicate
    (a credit note was already issued -> the caller must NOT re-issue) or a STALE
    claim from an earlier attempt that never managed to issue the credit note (e.g.
    a guest / no-customer online order finalized CREDIT_FAILED) and is therefore
    safe to re-process.

    Atomicity: find_one_and_update with the filter
    {shopify_refund_id, credit_note_issued != True, reprocessing_at == null,
    status != PENDING} flips reprocessing_at for the FIRST caller only; a second
    concurrent retry then no longer matches (reprocessing_at is set, or
    credit_note_issued has since become True) and gets None -> it CANNOT also
    re-issue. Single-winner => no double credit note on concurrent redeliveries.
    The `status != PENDING` leg is what closes the concurrent FIRST-EVER race: a
    brand-new claim is inserted as PENDING and only leaves PENDING once finalized,
    so a racing first-delivery loser can never re-claim the winner's still-in-flight
    PENDING doc (it would only ever match a FINALIZED, never-credited row). The
    marker is cleared on finalize.

    Returns the existing doc when THIS caller won the right to re-process a
    never-credited row (the caller falls through to the credit-issue + finalize
    path, which update_one's this same doc); returns None for a TRUE duplicate -- a
    credit note really exists, OR another worker is mid-reprocess. A read or
    write that fails RAISES (decision D118): None means "a duplicate" to the
    caller, and no answer is not that one. Never the order-history import's
    claim (decision D103(1)).

    `also_set` rides on the winning claim's own write (the points-step marker a
    re-drive owes, see _post_locked): durable before anything posts.

    The winning write also puts the return back to PENDING -- the SAME
    in-flight state a first attempt's claim is in -- so a re-drive that stops
    part-way is unfinished by the one rule (is_unfinished): the tick finishes
    it, Reject is refused, the sweep leaves it; its finalize sets the status."""
    # SF03: a claim whose run stopped is re-claimable once STALE -- a PENDING
    # doc older than _CLAIM_STALE_SECONDS (the first run died between its claim
    # and its finalize) or a re-drive's reprocessing_at that old. A fresh one
    # is still in flight and stays untouchable. The re-drive then checks the
    # ledger for a credit note the dead run already posted (_posted_credit)
    # and books restock per order line (_restock_booked), so neither leg posts
    # twice.
    stale = _stale_cutoff()
    fou = getattr(returns_coll, "find_one_and_update", None)
    if callable(fou):
        # Never the order-history import's claim (decision D103(1)): it is
        # finished by the import under its own ledger key, not re-driven here.
        base = {"shopify_refund_id": refund_id, "credit_note_issued": {"$ne": True},
                "source": {"$ne": _IMPORT_SOURCE}}
        for extra in (
            # Only re-claim a FINALIZED row -- never an in-flight brand-new
            # PENDING claim (closes the concurrent first-ever double-issue).
            {"reprocessing_at": None, "status": {"$ne": "PENDING"}},
            # A PENDING claim whose first run is dead.
            {"reprocessing_at": None, "status": "PENDING", "created_at": {"$lt": stale}},
            # A re-drive that took the claim and died.
            {"reprocessing_at": {"$lt": stale}},
        ):
            won = fou({**base, **extra},
                      {"$set": {"reprocessing_at": now, "status": "PENDING", **(also_set or {})}})
            if won is not None:
                return won
        return None
    # No find_one_and_update (mock / no-DB path): best-effort NON-atomic decision.
    # Still honest -- only re-process when the row was demonstrably never credited.
    existing = returns_coll.find_one({"shopify_refund_id": refund_id})
    if (
        existing
        and existing.get("credit_note_issued") is not True
        and existing.get("source") != _IMPORT_SOURCE
        and (existing.get("status") != "PENDING" or str(existing.get("created_at") or "") < stale)
    ):
        return existing
    return None


def _refund_auto_enabled(db) -> bool:
    """Full auto-credit-note + auto-restock posture. DEFAULT OFF (safe for a live
    business -- do NOT auto-post financial entries). Turned ON only by an explicit
    opt-in: the `SHOPIFY_REFUND_AUTO` env flag, OR the shopify integration config
    flag `refund_auto`. Anything else -> False (route to the accountant queue).
    Fail-soft: any read error -> False (the safe default)."""
    raw = (os.getenv("SHOPIFY_REFUND_AUTO") or "").strip().lower()
    if raw in ("1", "on", "true", "yes"):
        return True
    if raw in ("0", "off", "false", "no"):
        return False
    # Env unset -> consult the shopify integration config flag.
    if db is not None:
        try:
            integ = db.get_collection("integrations")
            if integ is not None:
                doc = integ.find_one({"type": "shopify"})
                cfg = (doc or {}).get("config") or {}
                val = cfg.get("refund_auto")
                if isinstance(val, bool):
                    return val
                if isinstance(val, str):
                    return val.strip().lower() in ("1", "on", "true", "yes")
        except Exception:  # noqa: BLE001 -- config read must never raise
            logger.debug("[SHOPIFY_REFUND] refund_auto config read failed", exc_info=True)
    return False


def _find_ims_order(db, shopify_order_id: str) -> Optional[Dict[str, Any]]:
    """The canonical IMS order minted for this Shopify order (shopify_ingest),
    or None when there is none. A lookup that FAILS raises (L1-F29: an
    outage is not "order not found") - the handler's own except turns it
    into a failed, retried inbox row."""
    return find_by_shopify_id(db, "orders", "shopify_order_id", shopify_order_id)


def _hist_refund_ref(refund_id: str) -> str:
    """The ledger ref our Shopify order-history import books a refund's credit
    note under (shopify_ingest): its own booking marker."""
    return f"SHOPIFY-HIST-REFUND-{refund_id}"


def hist_return_id(ref: Any) -> Optional[str]:
    """The returns record ('RET-HIST-<refund id>') that an order-history
    import ledger row -- named by its ``ref``, _hist_refund_ref -- is the
    credit note of; None for any other row (decision D117: the GST returns
    count the pair once, reports.gst_itc._ledger_row_return_ids)."""
    prefix, ref = _hist_refund_ref(""), str(ref or "")
    return f"RET-HIST-{ref[len(prefix):]}" if ref.startswith(prefix) and ref != prefix else None


def _refund_already_processed(db, refund_id: str, strict: bool = False) -> bool:
    """THE "is this refund booked" rule -- the webhook, the status sweep and the
    order-history import all ask it, so a re-delivered webhook or a re-fed
    refund never double-credits or double-restocks. True when a prior `returns`
    credit-note doc, the history import's ledger row (its ref, written before its
    returns stamp, which may not land) OR a prior review-queue row (ANY status
    EXCEPT UNMATCHED) already carries this refund id.

    An UNMATCHED review row is DELIBERATELY not treated as processed: it means
    the refund arrived before its order was ingested, so once the order exists a
    redelivery (or a re-drive) must be able to reprocess it.

    FAIL CLOSED (audit L1-F29, decisions D13 and D118): a read that FAILED --
    or a database that is not connected -- is NOT "not booked yet". It RAISES
    (find_by_shopify_id, the lookup every Shopify handler shares), so the
    caller books nothing and the refund stays retryable: the webhook's inbox
    row is recorded failed and retried, the sweep reports status_failed and
    asks again next hour, the history import counts a failed booking its next
    run heals. A refund is money: a late credit note is recoverable, a second
    one is not. ``strict`` is kept for its callers: every door reads strictly
    now."""
    del strict  # every read is strict (L1-F29); kept for the import's call
    if db is None or not refund_id:
        return False
    if find_by_shopify_id(db, _RETURNS_COLLECTION, "shopify_refund_id", refund_id):
        return True
    if find_by_shopify_id(db, "credit_note_ledger", "ref", _hist_refund_ref(refund_id)):
        return True
    row = find_by_shopify_id(db, _REVIEW_COLLECTION, "shopify_refund_id", refund_id)
    return row is not None and _norm(row.get("status")).upper() != "UNMATCHED"


def _supersede_unmatched(db, refund_id: str) -> None:
    """Delete any stale UNMATCHED review row for this refund id once its order is
    ingested and we are about to (re)process it, so a resolved refund never leaves
    a dangling UNMATCHED row alongside the new PENDING / posted one. Fail-soft."""
    if db is None or not refund_id:
        return
    try:
        coll = db.get_collection(_REVIEW_COLLECTION)
        if coll is None:
            return
        if hasattr(coll, "delete_many"):
            coll.delete_many({"shopify_refund_id": refund_id, "status": "UNMATCHED"})
        elif hasattr(coll, "delete_one"):
            coll.delete_one({"shopify_refund_id": refund_id, "status": "UNMATCHED"})
    except Exception:  # noqa: BLE001
        logger.debug("[SHOPIFY_REFUND] supersede UNMATCHED failed", exc_info=True)


def _proposed_restock_store_for_order(order: Dict[str, Any]) -> Optional[str]:
    """A DISPLAY HINT for the accountant review row: roughly where the refunded
    units are expected to go back.

    NOT the routing decision. Routing is owned by ONE place -- the F9 guard in
    returns._restock_good_items -- which resolves the physical store per UNIT
    from the fulfilment breakdown. This function must never be used to pre-
    resolve a store and hand it to _restock_good_items: `fulfillment_stores` is
    a SORTED SET (shopify_ingest.py:1736), i.e. ALPHABETICAL, not the shop that
    shipped a given line, so pre-resolving would book every unit of a two-shop
    order to the alphabetically-first shop AND would short-circuit the guard's
    per-unit narrowing entirely (the guard only narrows when it is the one that
    redirected).

    Deliberately returns None rather than falling back to the order's own
    `store_id`: on an online order that is the stockless online bucket, and
    showing "restock into BV-ONLINE-01" on the review screen is a lie. Every
    candidate is filtered the same way, since a stamp written by a pre-fix
    claim could itself name an online store."""
    from .stores_util import is_online_store

    def _physical(value) -> Optional[str]:
        sid = _norm(value)
        if not sid or is_online_store(None, sid):
            return None
        return sid

    stores = order.get("fulfillment_stores")
    if isinstance(stores, list):
        for candidate in stores:
            hit = _physical(candidate)
            if hit:
                return hit
    breakdown = order.get("fulfillment_breakdown")
    if isinstance(breakdown, list):
        for row in breakdown:
            if isinstance(row, dict):
                hit = _physical(row.get("store_id"))
                if hit:
                    return hit
    return None


def _line_restock_flag(refund_line: Dict[str, Any], refund_level_default: bool) -> bool:
    """Honour Shopify's per-line restock intent. `restock_type` "no_restock" is an
    explicit hold; return/cancel/legacy_restock restock; absent -> the refund's
    top-level `restock` flag (default True)."""
    rt = _norm(refund_line.get("restock_type")).lower()
    if rt == "no_restock":
        return False
    if rt in _RESTOCK_TYPES_ON:
        return True
    return refund_level_default


def _match_ims_item(
    refund_line: Dict[str, Any], order_items: List[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """Resolve the ORIGINAL IMS order line a Shopify refund line refers to.

    Match order (most-specific first): the Shopify line-item id
    (shopify_line_item_id), then the Shopify variant id (shopify_variant_id),
    then the sku. Returns the matched IMS order item dict, or None."""
    li = refund_line.get("line_item") if isinstance(refund_line.get("line_item"), dict) else {}
    shop_line_id = _norm(refund_line.get("line_item_id")) or _norm(li.get("id"))
    variant_id = _norm(li.get("variant_id"))
    sku = _norm(li.get("sku"))

    if shop_line_id:
        for it in order_items:
            if _norm(it.get("shopify_line_item_id")) == shop_line_id:
                return it
    if variant_id:
        for it in order_items:
            if _norm(it.get("shopify_variant_id")) == variant_id:
                return it
    if sku:
        for it in order_items:
            if _norm(it.get("sku")) == sku:
                return it
    return None


def _ims_cancel_door_ran(order: Dict[str, Any]) -> bool:
    """True when staff cancelled the order through the IMS cancel door
    (routers/orders/cancel.py): its claim stamps `cancelled_by`, its release
    stamps `cancel_stock_released` (the retry door on a Shopify-cancelled order
    stamps only the latter). That door already put every SOLD unit of the order
    back -- and owns the retry of any it could not -- so a refund restock now
    finds no SOLD unit and MINTS a phantom second one; and the refund money may
    already have been settled at the counter."""
    return bool(order.get("cancelled_by")) or "cancel_stock_released" in order


def _cap_restock_to_returnable(
    lines: List[Any], order: Dict[str, Any], refund_id: str
) -> Tuple[List[Any], bool, bool]:
    """Restock only a unit that is really out with the buyer: first the
    counter return door's own answer (_cap_restock_to_unreturned), then the
    order's own SOLD units (_cap_restock_to_sold_units). The webhook's
    proposal, the post (AUTO or the accountant's confirm) and Goods back all
    ask it. Returns (lines, overlapped, unknown): unknown = either answer
    could not be read."""
    lines, overlapped, unread = _cap_restock_to_unreturned(lines, order, refund_id)
    lines, unknown = _cap_restock_to_sold_units(lines, order)
    return lines, overlapped, unknown or unread


def _split_restock(line: Any, keep: float) -> List[Any]:
    """A restock line capped at `keep` units: the part within the cap restocks,
    the rest is proposed with restock=False."""
    if keep >= line.return_qty:
        return [line]
    head = [line.model_copy(update={"return_qty": keep})] if keep > 0 else []
    return head + [line.model_copy(update={"return_qty": line.return_qty - keep, "restock": False})]


def _cap_restock_to_sold_units(
    lines: List[Any], order: Dict[str, Any]
) -> Tuple[List[Any], bool]:
    """Restock no more units of an IMS product (summed over the refund's
    lines) than the order still holds SOLD in stock. An oversold or
    under-claimed line (no unit was ever taken for it) has nothing to put
    back: the restock would find no SOLD unit and MINT a phantom. A HISTORICAL
    order (our own Shopify order-history import) never claimed stock rows, so
    it keeps the restock it proposes.

    An unreadable stock answer is NO answer, never 0: the line is left as it
    is and `unknown` comes back True. The proposal keeps its restock for the
    post to ask again; the post restocks nothing and leaves the restock OPEN
    (applied=False, a task, the /returns/{id}/restock retry). Counting it 0
    finalized "applied" with the unit still SOLD and no way back."""
    if order.get("historical"):
        return lines, False
    sold: Dict[str, Optional[float]] = {}
    out: List[Any] = []
    unknown = False
    for line in lines:
        if not line.restock:
            out.append(line)
            continue
        pid = line.product_id or ""
        if pid not in sold:
            sold[pid] = _sold_units(order.get("order_id"), pid)
        left = sold[pid]
        if left is None:
            unknown = True
            out.append(line)
            continue
        keep = max(0.0, min(line.return_qty, left))
        sold[pid] = left - keep
        out.extend(_split_restock(line, keep))
    return out, unknown


def _sold_units(order_id: Any, product_id: str) -> Optional[float]:
    """How many stock units of `product_id` this order still holds SOLD; None
    when the stock cannot be read. Read through the returns router's own
    repository accessor, on its collection: the real repository's find_many
    swallows a read error into [] -- a Mongo blip counted 0 SOLD, capped the
    restock to nothing and finalized it "applied" with the unit still SOLD
    (task_triggers.active_tasks reads its collection for the same reason; a
    fake repo without one keeps find_many)."""
    if not order_id or not product_id:
        return 0.0
    try:
        from ..routers import returns as _r

        repo = _r.get_stock_repository()
        if repo is None:
            return None
        return float(len(_r._find_stock(
            repo, {"order_id": order_id, "product_id": product_id, "status": "SOLD"})))
    except Exception:  # noqa: BLE001 -- no answer: the caller keeps the restock open
        logger.warning("[SHOPIFY_REFUND] SOLD-unit read failed for order=%s", order_id,
                       exc_info=True)
        return None


def _cap_restock_to_unreturned(
    lines: List[Any], order: Dict[str, Any], refund_id: str
) -> Tuple[List[Any], bool, bool]:
    """Restock no more units of an order line than are still out with the
    buyer, by the counter return door's own answer: the line's purchased qty
    less returns._units_already_back (every OTHER return doc of the order and
    what this refund's own doc says its restock already put back -- or the
    line's returned_qty, which every restock of a Shopify refund books). A
    unit a counter return or another door already took back is on the shelf
    again -- restocking it finds no SOLD unit and MINTS a phantom (on a
    historical order: a second stock-in task for one frame). This refund
    restocks no more of a line than its own units on it (every one of its
    lines on that order line, held or not) less what its restock already put
    back there (_restock_booked's mark, or its own doc) -- never a unit it
    did not refund, never one twice, and the rest whenever a door asks (the
    held unit the customer brings back, one a partial restock missed). A
    restock line over the cap splits: the part still returnable restocks, the
    rest does not. Returns (lines, overlapped, unknown): overlapped = IMS
    already booked a return for some of these units, so the counter may
    already have refunded their money. Never raises -- an unreadable answer
    (the return docs, or any error) is NO answer, never nothing back: the
    lines come back as they are with unknown=True, as _cap_restock_to_sold_units
    does -- a refund confirmed before the marks has only its doc to say it
    restocked."""
    try:
        from ..routers.returns import (
            _line_purchased_qty,
            _order_line_index,
            _resolve_original_line,
            _units_already_back,
        )

        idx = _order_line_index(order)
        pairs = [(line, _resolve_original_line(line, idx)) for line in lines]
        left: Dict[int, float] = {}
        mine: Dict[int, float] = {}
        out: List[Any] = []
        overlapped = False
        for line, orig in pairs:
            if orig is None:
                out.append(line)
                continue
            key = id(orig)
            if key not in left:
                got = _units_already_back(order.get("order_id"), orig,
                                          own_shopify_refund_id=refund_id)
                if got is None:
                    return lines, False, True
                back, own = got
                units = sum(ln.return_qty for ln, o in pairs if o is orig)
                left[key] = _line_purchased_qty(orig) - back
                mine[key] = units - own
                overlapped = overlapped or units - own > left[key]
            keep = max(0.0, min(line.return_qty, left[key]))
            left[key] -= keep
            if not line.restock:
                out.append(line)
                continue
            keep = max(0.0, min(keep, mine[key]))
            mine[key] -= keep
            out.extend(_split_restock(line, keep))
        return out, overlapped, False
    except Exception:  # noqa: BLE001
        logger.warning("[SHOPIFY_REFUND] returnable-qty cap failed", exc_info=True)
        return lines, False, True


def _counter_handover(order: Dict[str, Any]) -> bool:
    """A person handed the order over at the counter: DELIVERED by a user
    (the counter door stamps its user; the courier legs stamp "system:") on
    an order that went by NO parcel -- no AWB the courier legs track (a
    Shiprocket booking's or a Shopify fulfilment's) and no Shopify shipment
    status. Only then does the customer hold every unit, whatever Shopify
    says it fulfilled. A parcel the counter marked delivered follows the
    courier rule: a unit Shopify never fulfilled never left the shelf."""
    from .shopify_fulfillment import tracked_awbs

    by = str(order.get("status_updated_by") or "")
    return (str(order.get("status") or "").strip().upper() == "DELIVERED"
            and bool(by) and not by.startswith("system:")
            and not tracked_awbs(order) and not order.get("shipment_status"))


def _never_shipped(payload: Dict[str, Any], order: Dict[str, Any]) -> bool:
    """Every line of this refund is a Shopify "cancel" (a quantity Shopify
    never fulfilled) on an order not handed over at the counter: the units
    never left the shelf, and the confirm puts them back (a historical
    order's: books them and raises the stock-in task)."""
    rows = [rl for rl in payload.get("refund_line_items") or []
            if isinstance(rl, dict) and _f(rl.get("quantity")) > 0]
    return bool(rows) and not _counter_handover(order) and all(
        _norm(rl.get("restock_type")).lower() == "cancel" for rl in rows)


def _money_set(row: Dict[str, Any], *keys: str) -> float:
    """The first of `keys` present on a Shopify money row, as a positive
    amount: a MoneyBag (`<key>` -> shop_money.amount) or a plain figure.
    Shopify signs adjustments negative."""
    for key in keys:
        val = row.get(key)
        if isinstance(val, dict):
            val = (val.get("shop_money") or {}).get("amount")
        if val not in (None, ""):
            return abs(_f(val))
    return 0.0


def _shipping_refunded(payload: Dict[str, Any]) -> float:
    """The shipping money this refund gives back, tax included: Shopify's
    refund_shipping_lines (subtotal + tax), else its order_adjustments of kind
    shipping_refund (amount + the tax added to it). One source, never both:
    Shopify may report the same money in each."""
    rows = [r for r in payload.get("refund_shipping_lines") or [] if isinstance(r, dict)]
    if rows:
        return round(sum(
            _money_set(r, "subtotal_amount_set", "subtotal", "amount")
            + _money_set(r, "total_tax_amount_set", "total_tax", "tax_amount")
            for r in rows), 2)
    return round(sum(
        _money_set(a, "amount_set", "amount") + _money_set(a, "tax_amount_set", "tax_amount")
        for a in payload.get("order_adjustments") or []
        if isinstance(a, dict) and _norm(a.get("kind")).lower() == "shipping_refund"), 2)


def _shipping_return_line(payload: Dict[str, Any], order_items: List[Dict[str, Any]]) -> Any:
    """The refund's shipping as a return line on the order's SHIPPING item
    (Website 1 bills shipping on the invoice, so its refund is credited like
    any line, at that line's own rate). The share returned is the refunded
    amount over the billed shipping, never above all of it. None when the
    refund gives no shipping back or the order billed none (then the money
    is a goodwill amount: MONEY_ONLY). ponytail: two partial shipping refunds
    above the billed shipping are not capped across refunds; the amount
    reconciliation (DISCREPANCY) catches that."""
    from ..routers.returns import ReturnLine

    refunded = _shipping_refunded(payload)
    ship = next((i for i in order_items if i.get("item_type") == "SHIPPING"), None)
    if refunded <= 0 or ship is None:
        return None
    billed = _f(ship.get("taxable_value")) + _f(ship.get("tax_amount"))
    if billed <= 0:
        return None
    share = 1.0 if refunded >= billed - 0.01 else round(refunded / billed, 6)
    return ReturnLine(
        order_item_id=_norm(ship.get("item_id")) or None,
        product_name=_norm(ship.get("product_name")),
        return_qty=share,
        unit_price=0.0,  # _priced_return_lines prices it from the billed line
        condition="GOOD",
        restock=False,
        reason="Shopify shipping refund",
    )


def _build_return_lines(
    payload: Dict[str, Any], order: Dict[str, Any]
) -> List[Any]:
    """Map Shopify refund_line_items -> IMS return lines (pydantic ReturnLine),
    each matched to its original IMS order line so the SHARED return machinery
    resolves the billed gross + GST rate + restock decision. Lines that can't be
    matched to an order line are skipped (logged). Never raises. An order the
    IMS cancel door already released restocks nothing (_ims_cancel_door_ran) --
    on the AUTO post AND on the accountant's confirm of the proposed restock."""
    from ..routers.returns import ReturnLine

    order_items = [i for i in (order.get("items") or []) if isinstance(i, dict)]
    refund_level_restock = bool(payload.get("restock", True))
    door_released = _ims_cancel_door_ran(order)
    # A Shopify "cancel" line is a quantity Shopify never fulfilled. On an
    # order handed over at the counter the customer has it anyway (owner
    # ruling 2026-09-28): the line restocks nothing, and Goods back on the
    # review row restocks it if it comes back. On an order that went by
    # parcel it never left the shelf and restocks as Shopify says.
    handed_over = _counter_handover(order)
    lines: List[Any] = []
    for rl in payload.get("refund_line_items") or []:
        if not isinstance(rl, dict):
            continue
        qty = _f(rl.get("quantity"))
        if qty <= 0:
            continue
        ims_item = _match_ims_item(rl, order_items)
        if ims_item is None:
            logger.info(
                "[SHOPIFY_REFUND] refund line did not match any IMS order line "
                "(order=%s) -- skipped", order.get("order_id")
            )
            continue
        # order_item_id -> the IMS line's item_id so _priced_return_lines recovers
        # the billed gross + rate BY ITEM (never by product_id). product_id -> the
        # IMS product id so the restock claims the right serialized units (the
        # Shopify product_id is not the IMS one).
        ims_product_id = _norm(ims_item.get("ims_product_id")) or _norm(
            ims_item.get("product_id")
        )
        lines.append(
            ReturnLine(
                order_item_id=_norm(ims_item.get("item_id")) or None,
                product_id=ims_product_id or None,
                product_name=_norm(ims_item.get("product_name")),
                sku=_norm(ims_item.get("sku")),
                return_qty=qty,
                # Placeholder: _priced_return_lines OVERRIDES this with the GST-
                # inclusive gross recovered from the ORIGINAL IMS order line (the
                # tax reversal), so the till-supplied price is never trusted here.
                unit_price=0.0,
                condition="GOOD",
                restock=(
                    _line_restock_flag(rl, refund_level_restock)
                    and not door_released
                    and not (handed_over and _norm(rl.get("restock_type")).lower() == "cancel")
                ),
                reason="Shopify refund",
            )
        )
    shipping = _shipping_return_line(payload, order_items)
    if shipping is not None:
        lines.append(shipping)
    return lines


def _return_lines_from_proposed(proposed: List[Dict[str, Any]]) -> List[Any]:
    """Rebuild ReturnLine objects from a review row's stored `proposed_restock`
    (a list of ReturnLine model_dumps), so the accountant CONFIRM path posts the
    exact restock the webhook proposed. Never raises -- a bad row is skipped."""
    from ..routers.returns import ReturnLine

    out: List[Any] = []
    fields = set(getattr(ReturnLine, "model_fields", {}).keys())
    for d in proposed or []:
        if not isinstance(d, dict):
            continue
        try:
            out.append(ReturnLine(**{k: v for k, v in d.items() if k in fields}))
        except Exception:  # noqa: BLE001
            logger.debug("[SHOPIFY_REFUND] could not rebuild ReturnLine", exc_info=True)
    return out


def _shopify_refunded_amount(payload: Dict[str, Any]) -> Optional[float]:
    """The amount Shopify ACTUALLY refunded, read from the payload:
      1. sum of `transactions` with kind=='refund' and status=='success';
      2. fallback: sum of `refund_line_items` (subtotal + total_tax) plus the
         shipping it gives back (_shipping_refunded).
    Returns None when neither is derivable (the caller then cannot reconcile and
    does not force a discrepancy on missing data)."""
    if not isinstance(payload, dict):
        return None
    txns = payload.get("transactions")
    if isinstance(txns, list) and txns:
        total = 0.0
        found = False
        for t in txns:
            if not isinstance(t, dict):
                continue
            if _norm(t.get("kind")).lower() != "refund":
                continue
            status = _norm(t.get("status")).lower()
            if status and status != "success":
                continue
            total += _f(t.get("amount"))
            found = True
        if found:
            return round(total, 2)
    total = _shipping_refunded(payload)
    found = total > 0
    for rli in payload.get("refund_line_items") or []:
        if isinstance(rli, dict):
            total += _f(rli.get("subtotal")) + _f(rli.get("total_tax"))
            found = True
    return round(total, 2) if found else None


def _money_back_on_shopify(payload: Dict[str, Any]) -> Tuple[float, float]:
    """(total, pending): the money THIS refund sends back outside IMS store
    credit -- every refund transaction Shopify reports that did not fail, on
    ANY gateway (card / UPI, a "manual" refund paid back by hand, a gift card)
    -- and the part of it still pending. Pending money is on its way back, so
    it blocks credit like sent money; it is only never CALLED refunded. No
    transactions = no money moved (Shopify recorded the refund only)."""
    total = pending = 0.0
    txns = payload.get("transactions") if isinstance(payload, dict) else None
    for t in txns if isinstance(txns, list) else []:
        status = _norm((t or {}).get("status")).lower() if isinstance(t, dict) else ""
        if (isinstance(t, dict) and _norm(t.get("kind")).lower() == "refund"
                and status not in _TXN_NO_MONEY):
            total += _f(t.get("amount"))
            if status == "pending":
                pending += _f(t.get("amount"))
    return round(total, 2), round(pending, 2)


# A counter return doc in these states moved no money.
_RETURN_NO_MONEY = {"CANCELLED", "VOID", "VOIDED", "REJECTED", "FAILED"}


def _ref_tokens(text: Any) -> set:
    """The words of a free-text ledger ref / reason, normalised so a person's
    ' #onl-5001 goodwill' names order ONL-5001: upper case, '#' dropped,
    split on anything that is not a letter, digit, '-', '/' or '_'."""
    return {t for t in re.split(r"[^A-Z0-9/_-]+", str(text or "").upper().replace("#", "")) if t}


# A credit-note ledger ref minted by a door (a return, the history import):
# never a hand credit.
_DOOR_REFS = ("RET-", "SHOPIFY-HIST-REFUND-")


def _given_back_elsewhere(db, order: Dict[str, Any], refund_id: str) -> Optional[Dict[str, float]]:
    """What was already given back on this order by every OTHER refund or
    return IMS knows of. None when it cannot be read. Returns
    {"given": all of it, "shopify_back": the part Shopify sent back,
    "untied_hand": hand credit on the customer that names no order}.

      * a counter return: its net refund. Its doc is written once, COMPLETED,
        after its money moved, so every doc counts but a cancelled one. Its
        store credit is booked a moment BEFORE the doc, on a ledger row that
        names the order (order_id) -- the ledger leg below counts it then.
      * each other Shopify refund (its returns doc, else its review row --
        rejected, money-only or not: Shopify's money moved either way): what
        Shopify sent back plus the store credit IMS gave for it.
      * a store-credit ledger row tied to the order -- stamped with its
        order_id, or a ref / reason naming the order, its number or one of
        its returns (normalised: '#onl-5001' names ONL-5001) -- that no returns
        doc above accounts for: ADJUSTED rows signed (a reversal nets), other
        rows by their balance move. A hand credit on the customer that names
        no order is not subtracted (it may be for another order) but its
        total comes back as untied_hand, for the reviewer to check."""
    order_id = order.get("order_id")
    customer_id = _norm(order.get("customer_id"))
    total = shopify_back = untied = 0.0
    seen = {refund_id}
    return_ids = set()
    doc_entries = set()
    own_return = None
    completed = set()
    try:
        for doc in db.get_collection(_RETURNS_COLLECTION).find({"order_id": order_id}):
            return_ids.add(_norm(doc.get("return_id")))
            if _norm(doc.get("status")).upper() == "COMPLETED":
                completed.add(_norm(doc.get("return_id")))
            # The doc's OWN credit row is counted through the doc below.
            own_entry = _norm((doc.get("credit_entry") or {}).get("entry_id"))
            if own_entry:
                doc_entries.add(own_entry)
            rid = _norm(doc.get("shopify_refund_id"))
            if rid == refund_id:
                # THIS refund's own doc: a re-drive of a run that died after
                # booking its credit -- that credit is this refund's, never
                # money given back by another. Matched EXACTLY, as
                # _posted_credit finds it (a hand credit typed like it is not it).
                own_return = _norm(doc.get("return_id"))
            if rid:
                if rid in seen:
                    continue
                seen.add(rid)
                credit = _f((doc.get("credit_entry") or {}).get("delta"))
                if doc.get("money_back") is not None:
                    back = _f(doc.get("money_back"))
                    # Its points-paid share went back as points (review 11-09).
                    total += back + credit + _f(doc.get("points_paid_share"))
                    shopify_back += back
                    continue
                # A doc whose refund was queued before this rule (a live post
                # -- confirmed before or after the fix -- or the order-history
                # import's RET-HIST doc with no refunded amount): its refunded
                # amount may be the line total, not money moved -- the larger
                # of the two, never their sum (no double count).
                back = doc.get("shopify_refunded_amount")
                if back is None and doc.get("settled_externally"):
                    back = doc.get("net_refund")
                total += max(_f(back), credit)
                shopify_back += _f(back)
            elif _norm(doc.get("status")).upper() not in _RETURN_NO_MONEY:
                total += _f(doc.get("net_refund"))
        # A counter return whose money went out but whose doc is not
        # COMPLETED yet: its KEPT refund hold is its record (the same rule as
        # returns._live_refund_holds) -- counted at its amount, and its own
        # credit line through it, never twice.
        # A door's hold (online post, admin note, advance refund) is never its
        # record: its own doc or ledger row counts it, and while it is live it
        # refuses every other pricer -- counted here it would count twice
        # once a failed release left it kept (internal review of D79).
        for hrid, hold in (order.get("refund_holds") or {}).items():
            if (hold or {}).get("kept") and not (hold or {}).get("door") and _norm(hrid) not in completed:
                total += _f((hold or {}).get("amount"))
                doc_entries.add(_norm(f"{hrid}:credit"))
        for row in db.get_collection(_REVIEW_COLLECTION).find({"order_id": order_id}):
            rid = _norm(row.get("shopify_refund_id"))
            if rid and rid not in seen:
                seen.add(rid)
                cn = row.get("credit_note") or {}
                back = cn.get("money_back")
                back = _f(cn.get("shopify_refunded_amount") if back is None else back)
                total += back
                shopify_back += back
        keys = {_norm(k).upper().replace("#", "") for k in (
            order_id, order.get("order_number"), *return_ids)} - {""}
        flt = ({"$or": [{"order_id": order_id}, {"customer_id": customer_id}]}
               if customer_id else {"order_id": order_id})
        for row in db.get_collection("credit_note_ledger").find(flt):
            if _norm(row.get("source")).upper() == "UNBILLED_GIVE_BACK":
                continue  # a till payment that never reached a bill, given back: not a refund (review 21)
            kind = _norm(row.get("type")).upper()
            if kind == "ISSUING":
                # In flight: its balance may already have moved -- counted as
                # given (fail safe) under the type it becomes.
                kind = _norm(row.get("final_type")).upper()
            delta = _f(row.get("delta"))
            ref = _norm(row.get("ref")).upper()
            tied = (row.get("order_id") == order_id
                    or bool(keys & (_ref_tokens(row.get("ref")) | _ref_tokens(row.get("reason")))))
            if not tied:
                # Hand credit that names no order: a door's own row (an
                # advance refund, a referral reward) or one tied to another
                # order never is.
                if (delta > 0 and not row.get("order_id")
                        and _norm(row.get("source")).upper() not in ("ADVANCE_REFUND", "REFERRAL_REWARD")
                        and (kind == "ADJUSTED" or (kind == "ISSUED" and not ref.startswith(_DOOR_REFS)))):
                    untied += delta
            elif (kind in ("ADJUSTED", "ISSUED") and _norm(row.get("entry_id")) not in doc_entries
                  and not (own_return and _norm(row.get("ref")) == own_return
                           and row.get("order_id") == order_id)):
                # A doc's own credit (ISSUED, or ADJUSTED past section 34) is
                # counted through the doc above, never twice.
                total += delta
    except Exception:  # noqa: BLE001 -- unreadable is no answer, never "nothing"
        logger.warning("[SHOPIFY_REFUND] earlier refunds unreadable for order=%s", order_id,
                       exc_info=True)
        return None
    return {"given": round(max(total, 0.0), 2), "shopify_back": round(shopify_back, 2),
            "untied_hand": round(untied, 2)}


def _shopify_said(money_back: float, pending: float) -> str:
    sent = round(money_back - pending, 2)
    parts = []
    if sent > 0:
        parts.append(f"Shopify records Rs {sent:.2f} already refunded "
                     "(card/UPI, or marked as paid back by hand)")
    if pending > 0:
        parts.append(f"{'and has' if parts else 'Shopify has'} a refund of "
                     f"Rs {pending:.2f} pending")
    return " ".join(parts)


def _already_back_value(order: Dict[str, Any], lines: List[Dict[str, Any]], refund_id: str) -> Optional[float]:
    """The part of this refund's lines (priced: unit_price, return_qty) whose
    units the counter or another refund already took back -- the line's
    purchased qty less every OTHER door's units (returns._units_already_back,
    the counter's own quantity rule). A unit is paid for once, whichever door
    takes it first: the bill's total alone let a counter return and an online
    refund of the SAME line each pay for it (#1397 round 7). None: unreadable."""
    kept = _unreturned_lines(order, lines, refund_id)
    if kept is None:
        return None
    worth = lambda ls: sum(_f(ln.get("return_qty")) * _f(ln.get("unit_price")) for ln in ls)  # noqa: E731
    return round(worth(lines or []) - worth(kept), 2)


def _unreturned_lines(order: Dict[str, Any], lines: List[Dict[str, Any]],
                      refund_id: str) -> Optional[List[Dict[str, Any]]]:
    """This refund's priced lines cut to the units no other door took back
    (_already_back_value's rule, line by line): the lines its credit note may
    file. A line no order line names stays whole. None: unreadable."""
    from types import SimpleNamespace

    from ..routers.returns import (
        _line_purchased_qty,
        _order_line_index,
        _resolve_original_line,
        _units_already_back,
    )

    idx = _order_line_index(order)
    left: Dict[int, float] = {}
    kept: List[Dict[str, Any]] = []
    for ln in lines or []:
        qty = _f(ln.get("return_qty"))
        orig = _resolve_original_line(
            SimpleNamespace(order_item_id=ln.get("order_item_id"), product_id=ln.get("product_id")), idx)
        if orig is None:
            kept.append(ln)  # a line no order line names: the bill's cap only
            continue
        if id(orig) not in left:
            got = _units_already_back(order.get("order_id"), orig, own_shopify_refund_id=refund_id)
            if got is None:
                return None
            left[id(orig)] = _line_purchased_qty(orig) - (got[0] - got[1])
        out = max(0.0, min(qty, left[id(orig)]))
        left[id(orig)] -= out
        if out >= qty:
            kept.append(ln)
        elif out > 0:
            kept.append({**ln, "return_qty": int(out) if float(out).is_integer() else out})
    return kept


def _store_credit_allowance(
    db, order_id: Any, refund_id: str, gross: float, money_back: Optional[float],
    pending: float = 0.0, lines: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[Optional[float], str, Optional[str], bool, float]:
    """THE rule for the redeemable store credit a Shopify refund may give: the
    refund less what Shopify itself sends back for it, and never more than the
    money the customer actually paid for the order (amount_paid: the gateway
    and the till) less everything already given back. Asked when the review
    row is written (to show the reviewer) and again at the post (AUTO or
    Confirm, under the order's credit lock), which books it.

    POINTS (owner 2026-11-08 / 2026-11-09, review 11-09): the part of this
    refund the customer paid with loyalty points (returns._points_paid_share,
    the counter's one rule) comes back AS POINTS, never as store credit -- it
    is the fifth answer, given back by the post (loyalty.restore_return_points).

    LINES (#1397 round 7): ``lines`` (the refund's priced lines) are capped per
    order line too -- a unit the counter or another refund already took back
    is never paid for again (_already_back_value).

    Returns (credit, why, settlement, ask_a_person, points): settlement labels a
    credit cut below the note on its ledger row (EXTERNAL: Shopify paid it
    back; NOT_COLLECTED: never paid or cannot tell; ALREADY_RETURNED;
    PARTIAL), None for the full refund. ask_a_person: Shopify says money of
    this order went back that no IMS record explains (a money-only refund
    from before money-only refunds were recorded) -- AUTO never posts it. Fail CLOSED: 0 for anything missing; credit None when a read
    failed just now -- the post then issues nothing and the row stays open."""
    gross = round(_f(gross), 2)
    if money_back is None:
        return 0.0, ("This refund was queued before IMS checked what Shopify paid back, "
                     "so no store credit is given. Give credit by hand only if it is owed."
                     ), "NOT_COLLECTED", False, 0.0
    said = _shopify_said(money_back, pending)
    rest = round(gross - money_back, 2)
    if rest <= 0:
        return 0.0, f"{said}, so no store credit is given.", "EXTERNAL", False, 0.0
    try:
        order = db.get_collection("orders").find_one({"order_id": order_id}) if order_id else None
    except Exception:  # noqa: BLE001
        logger.warning("[SHOPIFY_REFUND] order unreadable for store credit order=%s", order_id,
                       exc_info=True)
        return None, ("IMS could not read this order just now, so no store credit is given "
                      "yet."), None, False, 0.0
    back_note = ""
    if lines and order:
        cut = _already_back_value(order, lines, refund_id)
        if cut is None:
            return None, ("IMS could not read this order's earlier returns just now, so no store "
                          "credit is given yet."), None, False, 0.0
        if cut > 0:
            back_note = (f"Rs {cut:.2f} of this refund is for items the counter or another refund "
                         "already took back, so it is not paid again. ")
            gross = round(max(gross - cut, 0.0), 2)
            rest = round(gross - money_back, 2)
            if rest <= 0:
                return 0.0, f"{back_note}No store credit is given.", "ALREADY_RETURNED", False, 0.0
    # THE refundable ceiling: what was paid, and never above Shopify's own
    # total on a MISMATCH order (returns.refundable_ceiling).
    from ..routers.returns import refundable_ceiling

    from ..routers.returns import CeilingUnreadable

    try:
        # This door's given-back total counts the credit notes itself.
        paid = (refundable_ceiling(order, include_credit_notes=False)
                if (order or {}).get("amount_paid") is not None else None)
    except CeilingUnreadable:
        paid = 0.0
    paid = _f(paid, float("nan")) if paid is not None else float("nan")
    if not math.isfinite(paid):
        return 0.0, ("IMS cannot tell how much was paid for this order, so no store credit "
                     "is given. Check the payment and give credit by hand only if it is owed."
                     ), "NOT_COLLECTED", False, 0.0
    if paid <= 0:
        return 0.0, ("This order was never paid, so there is nothing to give back. "
                     "No store credit is given."), "NOT_COLLECTED", False, 0.0
    if _norm(order.get("payment_status")).upper() == "REFUNDED":
        return 0.0, ("Shopify shows this whole order already refunded, so no store credit "
                     "is given."), "EXTERNAL", False, 0.0
    back = _given_back_elsewhere(db, order, refund_id)
    if back is None:
        return None, ("IMS could not read this order's earlier refunds just now, so no store "
                      "credit is given yet."), None, False, 0.0
    held = round(paid - back["given"] - money_back, 2)
    if held <= 0:
        return 0.0, ("Everything paid for this order has already been given back, so no "
                     "store credit is given."), "ALREADY_RETURNED", False, 0.0
    from fastapi import HTTPException

    from ..routers.returns import _points_paid_share

    try:
        # This refund's own claim (a retry) is this refund, never an earlier one.
        share = _points_paid_share(order, order.get("order_id"), gross, strict=True, own_refund=refund_id)
    except HTTPException:
        return None, ("IMS could not read the loyalty points paid on this order just now, so no "
                      "store credit is given yet."), None, False, 0.0
    # Money Shopify sent back covers this refund first; only what is left of
    # the points part comes back as points.
    points = round(max(0.0, min(share, rest, held)), 2)
    points_note = ""
    if points > 0:
        from ..routers.loyalty import points_waived
        from ..routers.returns import POINTS_WAIVED_NOTE

        # D28: on a bill whose points an admin closed, nothing promises points.
        points_note = (f" Rs {points:.2f} of this refund was paid with loyalty points; " + (
            f"{POINTS_WAIVED_NOTE}, and it is not given as store credit." if points_waived(order_id)
            else "it goes back as points, not store credit."))
    rest, held = round(rest - points, 2), round(held - points, 2)
    if rest <= 0 or held <= 0:
        return 0.0, f"{back_note}{said + '; ' if said else ''}No store credit is given.{points_note}", "PARTIAL", False, points
    lead = f"{said}; " if said else ""
    if held < rest:
        credit, why, label = held, (
            f"{lead}only Rs {held:.2f} of this order's payment has not been given back, so "
            f"the store credit is Rs {held:.2f}, not Rs {rest:.2f}."), "PARTIAL"
    elif money_back > 0:
        credit, why, label = rest, f"{said}, so the store credit is the rest, Rs {rest:.2f}.", "PARTIAL"
    else:
        credit, why, label = rest, f"Rs {rest:.2f} goes to the customer as store credit.", None
    # Shopify says part of this order went back but IMS holds no record of
    # any Shopify money back on it: the refund was money-only and predates
    # money-only rows. A person checks before any credit.
    unexplained = (_norm(order.get("payment_status")).upper() == "PARTIAL_REFUND"
                   and back["shopify_back"] + money_back <= 0)
    # Or a hand credit on the customer that names no order: it may be this
    # refund paid already. Either way AUTO never posts it.
    ask = unexplained or back["untied_hand"] > 0
    if unexplained:
        why += (" Check first: Shopify shows money of this order already refunded, but IMS "
                "has no record of that refund, so this credit may pay the customer twice.")
    if back["untied_hand"] > 0:
        why += (f" Also check: this customer has Rs {back['untied_hand']:.2f} of store credit "
                "added by hand that IMS cannot tie to an order -- make sure it was not for "
                "this one.")
    if points > 0:
        why += points_note
        label = "PARTIAL"
    if back_note:
        why, label = back_note + why, label or "PARTIAL"
    return credit, why, label, ask, points


def _lock_order_credit(db, order_id: Any) -> Tuple[bool, Optional[str]]:
    """Take the order's store-credit lock (a lease on the order doc), so two
    refunds of one order confirmed at the same moment never both book credit
    on the same "still held" answer. (True, token) taken; (True, None) no such
    order (nothing to give, nothing to race); (False, None) another post holds
    it or the order cannot be read -- the caller books nothing and retries.
    A lease older than _CLAIM_STALE_SECONDS is a dead run's and is taken over."""
    if not order_id:
        return True, None
    token = f"{datetime.now(timezone.utc).isoformat()}:{uuid.uuid4().hex[:8]}"
    try:
        coll = db.get_collection("orders")
        for held in (None, {"$lt": _stale_cutoff()}):
            res = coll.update_one({"order_id": order_id, "refund_credit_lock": held},
                                  {"$set": {"refund_credit_lock": token}})
            if getattr(res, "modified_count", 0):
                return True, token
        return (False, None) if coll.find_one({"order_id": order_id}) else (True, None)
    except Exception:  # noqa: BLE001
        logger.warning("[SHOPIFY_REFUND] credit lock unreadable for order=%s", order_id,
                       exc_info=True)
        return False, None


def _unlock_order_credit(db, order_id: Any, token: Optional[str]) -> None:
    if not token:
        return
    try:
        db.get_collection("orders").update_one(
            {"order_id": order_id, "refund_credit_lock": token},
            {"$set": {"refund_credit_lock": None}})
    except Exception:  # noqa: BLE001 -- a lease left behind expires on its own
        logger.warning("[SHOPIFY_REFUND] credit lock not released for order=%s", order_id,
                       exc_info=True)


def _hold_order_for_online(db, order_id: Any, refund_id: str, amount: float) -> bool:
    """The online post's entry in the bill's refund holds (returns.take_bill_hold,
    the one reservation every door takes): "shopify:<refund id>", taken under
    the credit lock BEFORE the allowance is read, living as long as the lock.
    False -- another door or a counter return of the bill is mid-write, or the
    bill cannot be read: book nothing, retried."""
    from ..routers.returns import ONLINE_HOLD_PREFIX, take_bill_hold

    return take_bill_hold(db.get_collection("orders"), order_id, f"{ONLINE_HOLD_PREFIX}{refund_id}",
                          _f(amount), door="online", ttl=_CLAIM_STALE_SECONDS)


def _fence_online_hold(db, order_id: Any, refund_id: str) -> bool:
    """This post's hold is still its own and live, and is now kept until the
    post ends (returns.fence_bill_hold, D79). False (or unreadable): book
    nothing, retried."""
    from ..routers.returns import ONLINE_HOLD_PREFIX, fence_bill_hold

    try:
        return fence_bill_hold(db.get_collection("orders"), order_id, f"{ONLINE_HOLD_PREFIX}{refund_id}")
    except Exception:  # noqa: BLE001 -- unknown: book nothing
        logger.warning("[SHOPIFY_REFUND] hold of refund=%s on order=%s could not be fenced", refund_id,
                       order_id, exc_info=True)
        return False


def _release_online_hold(db, order_id: Any, refund_id: str) -> None:
    """Drop this post's hold (its claim, once written, counts itself)."""
    from ..routers.returns import ONLINE_HOLD_PREFIX, drop_bill_hold

    drop_bill_hold(db.get_collection("orders"), order_id, f"{ONLINE_HOLD_PREFIX}{refund_id}")


def _system_user(store_id: Optional[str]) -> Dict[str, Any]:
    """A synthetic actor for the reused return helpers (they read user_id +
    active_store_id off a current_user dict)."""
    return {
        "user_id": "SYSTEM_SHOPIFY_REFUND",
        "username": "shopify-refund",
        "full_name": "Shopify Refund (system)",
        "active_store_id": store_id,
    }


def handle_shopify_refund(
    db,
    payload: Dict[str, Any],
    *,
    webhook_id: Optional[str] = None,
    topic: Optional[str] = None,
) -> Dict[str, Any]:
    """Turn a verified Shopify `refunds/create` webhook into a GST credit note +
    stock restock (AUTO), or an accountant review-queue item (DEFAULT).

    Idempotent on the Shopify refund id. NEVER raises (the NEXUS drain loop
    relies on this). Returns a structured result dict:
      {"status": "queued"|"credited"|"credit_failed"|"duplicate"|"simulated"|
                 "skipped"|"order_not_found", "refund_id": <str>, ...}
    """
    try:
        payload = payload if isinstance(payload, dict) else {}
        refund_id = _norm(payload.get("id"))
        shopify_order_id = _norm(payload.get("order_id"))
        if not refund_id:
            return {"status": "skipped", "reason": "no_refund_id"}

        # No DB -> SIMULATE (compute nothing, persist nothing). Keeps the contract
        # identical whether or not Mongo is reachable.
        if db is None:
            return {"status": "simulated", "refund_id": refund_id}

        # Idempotency: a re-delivered refund webhook must not double-credit /
        # double-restock (UNMATCHED rows stay reprocessable -- see the guard).
        if _refund_already_processed(db, refund_id):
            # SF03: a returns doc claimed and never finalized is NOT done. A
            # fresh one is still being posted (or its run just died): report
            # a failure so the inbox retries later. A stale one falls through:
            # the post re-claims it (_claim_stale_refund_for_retry) and finishes
            # it without posting either leg twice.
            # Decision D118: the claim is read strictly -- a read that fails
            # is an error the inbox retries, never "duplicate".
            try:
                unfinished = _unfinished_claim(db, refund_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[SHOPIFY_REFUND] refund=%s: its claim could not be read (%s) "
                               "-- nothing booked, retried", refund_id, exc)
                return _claim_unreadable(refund_id, shopify_order_id=shopify_order_id)
            if unfinished is None:
                _finish_points_step(db, refund_id)
                return {
                    "status": "duplicate",
                    "refund_id": refund_id,
                    "shopify_order_id": shopify_order_id,
                }
            if unfinished.get("source") == _IMPORT_SOURCE:
                # Decision D103(1): the import's claim, not finished -- left
                # to the next import run, and said so (the inbox row fails
                # and is retried; never a silent duplicate, never booked here).
                return {
                    "status": "error",
                    "reason": HELD_BY_IMPORT,
                    "error": HELD_BY_IMPORT_TEXT,
                    "refund_id": refund_id,
                    "shopify_order_id": shopify_order_id,
                }
            if _claim_touched(unfinished) >= _stale_cutoff():
                return {
                    "status": "error",
                    "error": "refund claim not finalized yet",
                    "refund_id": refund_id,
                    "shopify_order_id": shopify_order_id,
                }

        order = _find_ims_order(db, shopify_order_id)
        if not order:
            # Fail-soft: never crash on an unmatched refund. Record it in the
            # review queue as UNMATCHED so a live business never silently loses a
            # refund (an accountant investigates), then return. The row stays
            # reprocessable once the order is ingested.
            queued = _queue_review(
                db,
                refund_id=refund_id,
                shopify_order_id=shopify_order_id,
                order=None,
                credit_note=None,
                restock_lines=[],
                restock_store=None,
                status="UNMATCHED",
                note="No IMS order found for this Shopify order id.",
            )
            if queued["status"] == "error":
                return queued
            logger.warning(
                "[SHOPIFY_REFUND] no IMS order for shopify_order_id=%s refund=%s "
                "-- queued UNMATCHED",
                shopify_order_id,
                refund_id,
            )
            return {
                "status": "order_not_found",
                "refund_id": refund_id,
                "shopify_order_id": shopify_order_id,
            }

        # HISTORICAL import guard: skip ONLY a pre-IMS customer-360 import
        # (scripts/migrate_bvi_pim.py orders leg; source=bvi_import, status
        # HISTORICAL) -- that order was settled OUTSIDE IMS books and carries NO
        # IMS revenue/output-GST, so a credit note would reverse tax that was never
        # output.
        #
        # Our OWN Shopify order-history import (import_source=shopify_order_history)
        # is DIFFERENT: it books real IMS revenue + output GST (status DELIVERED /
        # REFUNDED). A real refund webhook against one of those MUST still produce a
        # GST credit note. Every refund PRESENT in the order payload at import time
        # was already credited (a `returns` doc stamped with its refund id makes
        # _refund_already_processed above catch it as a duplicate); only a NEW, later
        # refund -- absent at import -- reaches here, and it should be booked (via
        # the accountant review queue by default), NOT permanently skipped.
        if order.get("source") == "bvi_import" or (
            order.get("historical")
            and order.get("import_source") != "shopify_order_history"
        ):
            logger.info(
                "[SHOPIFY_REFUND] skip refund for pre-IMS customer-360 import order=%s",
                order.get("order_id"),
            )
            return {
                "status": "skipped",
                "reason": "historical_import_order",
                "refund_id": refund_id,
            }

        # A Shopify TEST order (owner ruling 27) was never invoiced, never on
        # a return and claimed no stock: its refund books nothing.
        if _is_test_order(order):
            logger.info("[SHOPIFY_REFUND] skip refund for test order=%s", order.get("order_id"))
            return {"status": "skipped", "reason": "test_order", "refund_id": refund_id}

        # The money this refund sends back on Shopify (any gateway, "manual"
        # included), asked before the line mapping: a refund that moved money
        # with no line IMS can map (a goodwill custom amount; shipping on an
        # order whose invoice billed none) books nothing, but it is still money
        # given back on this order -- recorded as a MONEY_ONLY review row, so
        # the store-credit rule (_given_back_elsewhere) counts it. Shipping the
        # invoice billed maps to its SHIPPING line and is credited.
        money_back, money_pending = _money_back_on_shopify(payload)
        return_lines = _build_return_lines(payload, order)
        if not return_lines and money_back > 0:
            _supersede_unmatched(db, refund_id)
            said = _shopify_said(money_back, money_pending)
            over = ""
            back = _given_back_elsewhere(db, order, refund_id)
            paid = _f(order.get("amount_paid"), float("nan"))
            if back is not None and math.isfinite(paid):
                total_back = round(back["given"] + money_back, 2)
                if total_back > paid + 0.01:
                    over = (f" Check: the total given back on this order, Rs {total_back:.2f}, "
                            f"exceeds what was paid (Rs {paid:.2f}) -- a possible double refund.")
            return _queue_review(
                db,
                refund_id=refund_id,
                shopify_order_id=shopify_order_id,
                order=order,
                credit_note={
                    "gross_refund": 0.0,
                    "net_refund": 0.0,
                    "money_back": money_back,
                    "money_pending": money_pending,
                    "settled_externally": True,
                    "store_credit": 0.0,
                    "store_credit_reason": f"{said}, so no store credit is given.",
                    "shopify_refunded_amount": _shopify_refunded_amount(payload),
                    "lines": [],
                },
                restock_lines=[],
                restock_store=None,
                status="MONEY_ONLY",
                note=(f"{said} on this order with no line IMS can match (a goodwill amount, "
                      "or shipping the invoice never billed). Nothing is booked in IMS: no "
                      "credit note, no stock, "
                      "no store credit. It counts as money already given back on this order."
                      f"{over}"),
            )
        if not return_lines:
            return {
                "status": "skipped",
                "reason": "no_mappable_refund_lines",
                "refund_id": refund_id,
                "shopify_order_id": shopify_order_id,
            }
        # An unreadable SOLD answer keeps the proposal's restock: the post asks again.
        return_lines, counter_returned, _ = _cap_restock_to_returnable(
            return_lines, order, refund_id
        )

        # --- GST credit note math: REUSE the in-store return machinery ----------
        # _priced_return_lines recovers the GST-INCLUSIVE gross the customer paid
        # for each refunded unit from the ORIGINAL IMS order line; returned_value
        # sums it; gst_breakup_lines backs the tax OUT of EACH line at ITS OWN
        # rate (exact for mixed GST rates -- the dominant-rate shortcut mis-taxed a
        # mixed refund by hundreds of rupees). No new GST math is introduced here.
        from ..routers.returns import _priced_return_lines
        from . import returns_engine as engine

        priced = _priced_return_lines(return_lines, order)
        gross_refund = engine.returned_value(priced)
        gst_view = engine.gst_breakup_lines(priced)
        # DISPLAY HINT ONLY -- the real routing is done by the F9 guard inside
        # _restock_good_items (see _proposed_restock_store_for_order).
        restock_store = _proposed_restock_store_for_order(order)

        # AMOUNT RECONCILIATION: what Shopify actually refunded may differ from the
        # billed gross (a partial / goodwill refund). Never auto-post a mismatch.
        shopify_refunded = _shopify_refunded_amount(payload)
        discrepancy = (
            shopify_refunded is not None
            and gross_refund > 0
            and abs(shopify_refunded - gross_refund) > _AMOUNT_EPS
        )

        # The money this refund already sent back on Shopify (any gateway,
        # "manual" included), PERSISTED on the credit note so the confirm asks
        # the same store-credit rule (_store_credit_allowance) against it. The
        # allowance here is what the reviewer is shown; the post asks again.
        settled_externally = money_back > 0
        store_credit, credit_why, _, ask_a_person, _points = _store_credit_allowance(
            db, order.get("order_id"), refund_id, gross_refund, money_back, money_pending, lines=priced)

        credit_note = {
            "gross_refund": gross_refund,
            "net_refund": gross_refund,  # no online restocking fee
            "gst_breakup": gst_view,
            "shopify_refunded_amount": shopify_refunded,
            "money_back": money_back,
            "money_pending": money_pending,
            "settled_externally": settled_externally,
            "store_credit": store_credit,
            "store_credit_reason": credit_why,
            "lines": priced,
        }

        # We are about to (re)process this refund now that its order exists ->
        # supersede any stale UNMATCHED review row for it.
        _supersede_unmatched(db, refund_id)

        if discrepancy:
            # Never auto-post a mismatched amount; route to the accountant to
            # reconcile (applies in BOTH queue and auto postures).
            return _queue_review(
                db,
                refund_id=refund_id,
                shopify_order_id=shopify_order_id,
                order=order,
                credit_note=credit_note,
                restock_lines=return_lines,
                restock_store=restock_store,
                status="DISCREPANCY",
                note=(
                    f"Shopify's refund is for Rs {shopify_refunded} but the computed "
                    f"credit note is Rs {gross_refund} -- accountant must reconcile. "
                    f"{credit_why}"
                ),
            )

        door_cancelled = _ims_cancel_door_ran(order)
        if door_cancelled:
            note = (
                "Cancelled in IMS before this Shopify refund: its units are "
                "already back on the shelf (no restock) -- confirm the credit "
                "note only if the counter did not settle this money."
            )
        elif counter_returned:
            note = (
                "IMS already booked a return for some of these units (no second "
                "restock for them) -- confirm the credit note only if the counter "
                "did not already refund this money."
            )
        else:
            note = "Awaiting accountant confirmation (SHOPIFY_REFUND_AUTO off)."
        # Goods out with the courier or the customer: a person decides, even
        # under AUTO -- the units are not on any shelf to put back yet. Not the
        # status alone: an orders/updated (refunded / cancelled) drained before
        # this refund moves SHIPPED on to REFUNDED / CANCELLED, while Shopify's
        # own fulfillment_status (and any parcel) still says the goods left.
        # A shipping-only refund returns no goods (its line has no product).
        goods_out = any(ln.product_id for ln in return_lines) and bool(
            str(order.get("status") or "").strip().upper() in GOODS_OUT
            or str(order.get("fulfillment_status") or "").strip().upper() in ("FULFILLED", "PARTIAL")
            or order.get("awb")
            or order.get("shopify_fulfillment_id")
        )
        # Only a refund transaction proves Shopify sent the money back.
        not_counter = ("never a counter return -- Shopify already refunded this money"
                       if money_back > 0 else
                       "never a counter return -- the money is settled on this review")
        if goods_out and not (door_cancelled or counter_returned):
            note = (
                # A historical order is never restocked (owner 2026-10-01).
                "Shopify cancelled units it never shipped. This order predates IMS "
                "stock: Confirm books them and raises a task for the shop's store "
                f"manager to add the frame(s) through stock-in ({not_counter})."
                if _never_shipped(payload, order) and order.get("historical") else
                "Shopify cancelled units it never shipped: they never left the "
                f"shelf, and Confirm puts them back in stock ({not_counter})."
                if _never_shipped(payload, order) else
                "Goods are with the courier or the customer: when they physically "
                f"come back, press Goods back here ({not_counter})."
            )
        note = f"{note} {credit_why}"
        # Store credit cut below the refund with no Shopify money moved (never
        # paid, part paid, already given back, unknown): a person sees why,
        # even under AUTO.
        credit_cut = (ask_a_person
                      or store_credit != max(0.0, round(gross_refund - money_back, 2)))
        if (door_cancelled or counter_returned or goods_out or credit_cut
                or not _refund_auto_enabled(db)):
            # DEFAULT: accountant review queue. NO ledger, NO stock movement.
            # An order staff cancelled, or took a return of, in IMS is queued
            # even under AUTO: the counter may already have settled this money.
            return _queue_review(
                db,
                refund_id=refund_id,
                shopify_order_id=shopify_order_id,
                order=order,
                credit_note=credit_note,
                restock_lines=return_lines,
                restock_store=restock_store,
                status="PENDING",
                note=note,
            )

        # AUTO: post the credit note + restock automatically (opt-in only).
        # settled_externally was computed above (shared with the queue path).
        result = _post_credit_and_restock(
            db,
            refund_id=refund_id,
            order=order,
            return_lines=return_lines,
            credit_note=credit_note,
            restock_store=restock_store,
            settled_externally=settled_externally,
            expect_store_credit=store_credit,
        )

        if result.get("status") == "review":
            # The credit moved between the queue-time answer and the post (a
            # counter return, another refund): nothing booked -- a person
            # confirms the new figure.
            credit_note.update(store_credit=result.get("store_credit"),
                               store_credit_reason=result.get("store_credit_reason"))
            return _queue_review(
                db,
                refund_id=refund_id,
                shopify_order_id=shopify_order_id,
                order=order,
                credit_note=credit_note,
                restock_lines=return_lines,
                restock_store=restock_store,
                status="PENDING",
                note=("The store credit changed while this refund was posting, so nothing "
                      f"was booked automatically. {result.get('store_credit_reason') or ''}"
                      ).strip(),
            )
        if result.get("status") == ALREADY_RETURNED:
            # Every unit was already taken back elsewhere, so nothing is booked
            # -- but the money Shopify sent back for it left the business: the
            # review row is its record (every bill cap counts it) and a person
            # sees it (D62).
            return _queue_review(
                db,
                refund_id=refund_id,
                shopify_order_id=shopify_order_id,
                order=order,
                credit_note=credit_note,
                restock_lines=return_lines,
                restock_store=restock_store,
                status="PENDING",
                note=ALREADY_RETURNED_NOTE,
            )
        if result.get("status") == "credit_failed":
            # A credit note SHOULD have issued but didn't (guest / no customer /
            # ledger failure). Do NOT leave it silently COMPLETED -- give the
            # accountant a surface (the returns doc already keeps the refund id).
            queue_status = "NO_CUSTOMER" if not result.get("customer_id") else "CREDIT_FAILED"
            queued = _queue_review(
                db,
                refund_id=refund_id,
                shopify_order_id=shopify_order_id,
                order=order,
                credit_note=credit_note,
                restock_lines=return_lines,
                restock_store=restock_store,
                status=queue_status,
                note=(
                    (result.get("store_credit_reason") or "")
                    if result.get("reason") in ("order_busy", HELD_BY_IMPORT) else
                    "AUTO restock done but the credit note could not be issued "
                    "(no customer on the order, a ledger error, or the order could "
                    "not be read) -- an accountant must confirm it again. "
                    f"{result.get('store_credit_reason') or ''}"
                ).strip(),
            )
            if queued["status"] == "error":
                return queued  # no row saved: the inbox retries it
            result["queue_status"] = queue_status
        if result.get("reason") == NOT_FINALIZED:
            # Unfinished: the inbox retries it, and it gets a review row too,
            # so the scheduled tick (finish_unfinished_refunds) or a person
            # can finish it once the inbox has given up.
            _queue_review(
                db,
                refund_id=refund_id,
                shopify_order_id=shopify_order_id,
                order=order,
                credit_note=credit_note,
                restock_lines=return_lines,
                restock_store=restock_store,
                status="CREDIT_FAILED",
                note=NOT_FINISHED_NOTE,
            )
        elif result.get("status") == "credited":
            _close_open_review(db, refund_id, result)
        result.setdefault("shopify_order_id", _norm(order.get("shopify_order_id")))
        return result
    except Exception as exc:  # noqa: BLE001 -- the drain loop must never die here
        logger.warning("[SHOPIFY_REFUND] handle_shopify_refund failed soft: %s", exc)
        return {"status": "skipped", "reason": f"exception:{type(exc).__name__}"}


def _close_open_review(db, refund_id: str, result: Dict[str, Any]) -> None:
    """AUTO just finished a refund whose earlier unfinished attempt left a
    review row open (the only way AUTO posts beside a row): the row closes
    with it, so nobody is asked to confirm a finished refund. Fail-soft."""
    try:
        now = datetime.now(timezone.utc).isoformat()
        db.get_collection(_REVIEW_COLLECTION).update_one(
            {"shopify_refund_id": refund_id, "resolved": {"$ne": True}},
            {"$set": {"status": "POSTED", "resolved": True, "resolved_by": "SYSTEM_SHOPIFY_REFUND",
                      "resolved_at": now, "updated_at": now, "return_id": result.get("return_id"),
                      "post_result": "credited",
                      "note": f"Posted. {result.get('store_credit_reason') or ''}".strip()}})
    except Exception as exc:  # noqa: BLE001
        logger.warning("[SHOPIFY_REFUND] refund=%s open review row not closed: %s", refund_id, exc)


def _mark_order(db, order_id: Optional[str]) -> None:
    """THE refund/return mark on the order (online_fulfillment_route
    .mark_refund_or_return). Fail-soft."""
    try:
        from .online_fulfillment_route import mark_refund_or_return

        mark_refund_or_return(db, order_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[SHOPIFY_REFUND] order refund mark skipped: %s", exc)


def _queue_review(
    db,
    *,
    refund_id: str,
    shopify_order_id: str,
    order: Optional[Dict[str, Any]],
    credit_note: Optional[Dict[str, Any]],
    restock_lines: List[Any],
    restock_store: Optional[str],
    status: str,
    note: str,
) -> Dict[str, Any]:
    """Persist the proposed credit note + restock to `shopify_refund_review` for
    an accountant to confirm (routers/online_store_refund_reviews.py). NO
    financial entry, NO stock movement. Unique on the refund id (a duplicate
    insert is a no-op). Fail-soft."""
    _ensure_unique_refund_index(db, _REVIEW_COLLECTION)
    now = datetime.now(timezone.utc).isoformat()
    doc = {
        "review_id": str(uuid.uuid4()),
        "shopify_refund_id": refund_id,
        "shopify_order_id": shopify_order_id,
        "order_id": (order or {}).get("order_id"),
        "order_number": (order or {}).get("order_number"),
        "invoice_number": (order or {}).get("invoice_number"),
        "customer_id": (order or {}).get("customer_id"),
        "customer_name": (order or {}).get("customer_name"),
        "store_id": (order or {}).get("store_id"),
        "restock_store_id": restock_store,
        "credit_note": credit_note,
        "gross_refund": (credit_note or {}).get("gross_refund"),
        "shopify_refunded_amount": (credit_note or {}).get("shopify_refunded_amount"),
        "proposed_restock": [
            r.model_dump() if hasattr(r, "model_dump") else r for r in restock_lines
        ],
        "status": status,
        "note": note,
        "resolved": False,
        "created_at": now,
        "updated_at": now,
    }
    # The order's refund mark FIRST (multi-location PR 5): a Re-map running
    # on another worker never moves its claims under a queued credit note.
    _mark_order(db, (order or {}).get("order_id"))
    try:
        coll = db.get_collection(_REVIEW_COLLECTION)
        if coll is not None:
            coll.insert_one(dict(doc))
    except Exception as exc:  # noqa: BLE001
        if _is_dup_key(exc):
            logger.info(
                "[SHOPIFY_REFUND] review row for refund=%s already exists -- no-op",
                refund_id,
            )
        else:
            # No record of this refund was saved (D62: every refund leaves one):
            # a failure, so the inbox retries it -- never read as done. A write
            # that landed anyway is found by the retry (_refund_already_processed).
            logger.error("[SHOPIFY_REFUND] review-queue write failed: %s", exc)
            return {"status": "error", "reason": "review_not_saved",
                    "error": "the refund's review row could not be saved",
                    "refund_id": refund_id, "shopify_order_id": shopify_order_id}
    logger.info(
        "[SHOPIFY_REFUND] refund=%s order=%s queued for accountant review "
        "(status=%s, gross=%s)",
        refund_id,
        (order or {}).get("order_id"),
        status,
        (credit_note or {}).get("gross_refund"),
    )
    return {
        "status": "queued",
        "queue_status": status,
        "refund_id": refund_id,
        "shopify_order_id": shopify_order_id,
        "order_id": (order or {}).get("order_id"),
        "gross_refund": (credit_note or {}).get("gross_refund"),
        "gst_breakup": (credit_note or {}).get("gst_breakup"),
        "shopify_refunded_amount": (credit_note or {}).get("shopify_refunded_amount"),
        "restock_store_id": restock_store,
    }


ALREADY_RETURNED = "already_returned"
ALREADY_RETURNED_NOTE = (
    "Every item of this refund was already taken back and refunded at the counter (or by another "
    "refund), with its own credit note. No second credit note is filed: press Reject. If Shopify "
    "also sent money back for it, recover that by hand.")


def _note_for_unreturned(db, order_id: str, refund_id: str,
                         credit_note: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The credit note this refund may file: only its units no other door
    already took back (_unreturned_lines), priced again -- a unit the counter
    or another refund took back has its own note, so its output tax is never
    reversed twice (D62). The same note when nothing was cut; a note with no
    lines and gross 0 when everything was; None when it cannot be read."""
    lines = credit_note.get("lines")
    if not lines or _f(credit_note.get("gross_refund")) <= 0 or not order_id:
        return credit_note
    try:
        order = db.get_collection("orders").find_one({"order_id": order_id})
    except Exception:  # noqa: BLE001
        return None
    kept = _unreturned_lines(order, lines, refund_id) if order else None
    if kept is None:
        return None
    if kept == lines:
        return credit_note
    from . import returns_engine as engine

    gross = engine.returned_value(kept)
    return {**credit_note, "lines": kept, "gross_refund": gross, "net_refund": gross,
            "gst_breakup": engine.gst_breakup_lines(kept),
            "already_back": round(_f(credit_note.get("gross_refund")) - gross, 2)}


def _post_credit_and_restock(
    db,
    *,
    refund_id: str,
    order: Dict[str, Any],
    return_lines: List[Any],
    credit_note: Dict[str, Any],
    restock_store: Optional[str],
    settled_externally: bool = False,
    restock_unverified: bool = False,
    expect_store_credit: Optional[float] = None,
) -> Dict[str, Any]:
    """The post under the order's store-credit lock (_lock_order_credit): the
    allowance (_store_credit_allowance) is asked and booked inside it, so a
    second refund of the order posting at the same moment waits (it books
    nothing: credit_failed, retried) instead of booking on a stale answer.
    `expect_store_credit` (AUTO): the credit the webhook just computed -- a
    different answer now books nothing ("review": a person confirms it)."""
    order_id = _norm(order.get("order_id"))
    locked, token = _lock_order_credit(db, order_id)
    busy = {"status": "credit_failed", "reason": "order_busy", "refund_id": refund_id,
            "order_id": order_id, "customer_id": _norm(order.get("customer_id")) or None,
            "credit_note_issued": False,
            "store_credit_reason": ("Another refund or return of this order was being posted at "
                                    "the same moment, so nothing was booked (no credit "
                                    "note, no restock). Confirm it again here.")}
    if not locked:
        return busy
    held = False
    try:
        # One reservation with the counter (_hold_order_for_online): taken
        # BEFORE the allowance is read, released only after the claim is
        # written (or nothing was booked).
        held = token is None or _hold_order_for_online(
            db, order_id, refund_id, _f(credit_note.get("gross_refund")))
        if not held:
            return busy
        def ask(note: Dict[str, Any]):
            return _store_credit_allowance(
                db, order_id, refund_id, _f(note.get("gross_refund")),
                note.get("money_back"), _f(note.get("money_pending")), lines=note.get("lines"))

        allowance = ask(credit_note)
        # A full credit (no settlement label) had nothing cut: skip the read.
        if allowance[0] is not None and allowance[2] is not None:
            note = _note_for_unreturned(db, order_id, refund_id, credit_note)
            if note is None:
                allowance = (None, ("IMS could not read this order's earlier returns just now, so "
                                    "nothing is booked yet."), None, False, 0.0)
            elif note is not credit_note and note["gross_refund"] <= 0.01:
                # Every unit of this refund was already returned (and its GST
                # reversed) at the counter or by another refund: a second credit
                # note would reverse that output tax again (#1397 round 8). Book
                # nothing; the reviewer rejects the row.
                return {"status": ALREADY_RETURNED, "refund_id": refund_id, "order_id": order_id,
                        "customer_id": _norm(order.get("customer_id")) or None,
                        "credit_note_issued": False, "store_credit_reason": ALREADY_RETURNED_NOTE}
            elif note is not credit_note:
                # Some units were taken back elsewhere: the note files only the
                # rest (D62), and the credit is asked on what it files.
                credit_note = note
                allowance = ask(note)
                if allowance[0] is not None:
                    allowance = (allowance[0], (
                        f"This credit note covers only the items not already taken back (Rs "
                        f"{note['gross_refund']:.2f}); Rs {note['already_back']:.2f} of this refund was "
                        "already credited, with its own credit note, at the counter or by another refund. "
                        f"{allowance[1]}"), allowance[2], allowance[3], allowance[4])
        if expect_store_credit is not None and allowance[0] != expect_store_credit:
            return {"status": "review", "refund_id": refund_id, "order_id": order_id,
                    "store_credit": allowance[0], "store_credit_reason": allowance[1]}
        # D79: the fence before the first write -- a post that stalled until its
        # hold aged out or another door took the bill over books nothing.
        if token is not None and not _fence_online_hold(db, order_id, refund_id):
            return busy
        return _post_locked(
            db, refund_id=refund_id, order=order, return_lines=return_lines,
            credit_note=credit_note, restock_store=restock_store,
            settled_externally=settled_externally, restock_unverified=restock_unverified,
            allowance=allowance)
    finally:
        if held and token:
            _release_online_hold(db, order_id, refund_id)
        _unlock_order_credit(db, order_id, token)


def _post_locked(
    db,
    *,
    refund_id: str,
    order: Dict[str, Any],
    return_lines: List[Any],
    credit_note: Dict[str, Any],
    restock_store: Optional[str],
    settled_externally: bool,
    restock_unverified: bool,
    allowance: Tuple[Optional[float], str, Optional[str], bool, float],
) -> Dict[str, Any]:
    """Post the GST credit note to `credit_note_ledger` (via the SAME returns.py
    `_issue_store_credit` an in-store CREDIT_NOTE uses, so the output-tax reversal
    flows into the GSTR-1 CDNR report) + restock the refunded units (via the SAME
    returns.py `_restock_good_items`).

    CLAIM-FIRST idempotency: the `returns` doc (stamped with the refund id) is
    INSERTED as PENDING -- backed by a unique partial index -- BEFORE any credit /
    restock. A redelivery mid-flight then hits the unique index (DuplicateKeyError
    -> "duplicate") instead of double-posting. The doc is updated to COMPLETED (or
    CREDIT_FAILED) once the credit + restock finish.

    GST: the credit note is booked UNDER THE ORIGINAL ORDER'S STORE (the online
    billing store / GSTIN, not the physical restock store) and stamped with the
    real taxable/tax split. The customer's redeemable store credit is the
    allowance asked HERE, at post time (_store_credit_allowance): never more
    than the money collected and not already given back -- a card refund, a
    never-paid order write the CDNR row with a zero balance move. A read that
    failed just now issues nothing (credit_failed: the row stays open).

    Shared by the AUTO webhook path and the accountant CONFIRM route. Fully
    fail-soft. Returns {"status": "credited"|"credit_failed"|"duplicate", ...},
    or "error" with a reason: NOT_CLAIMED (no claim could be saved: nothing
    booked) or NOT_FINALIZED (booked, the return's record not saved as
    finished: retried under the same claim)."""
    order_id = _norm(order.get("order_id"))
    customer_id = _norm(order.get("customer_id")) or None
    billing_store = _norm(order.get("store_id")) or None
    gross_refund = _f(credit_note.get("gross_refund"))
    gst_view = credit_note.get("gst_breakup") or {}

    if allowance[0] is None:
        # D38: the figures this post needs (the order, its earlier refunds, the
        # loyalty points paid) could not be read just now. Book nothing, claim
        # nothing, finalize nothing: a stored claim keeps its own figures and
        # stays for the next try. A refund already credited is still answered
        # as the duplicate it is (below, through the claim).
        try:
            doc = db.get_collection(_RETURNS_COLLECTION).find_one({"shopify_refund_id": refund_id})
        except Exception:  # noqa: BLE001
            doc = False  # unknown
        if not (doc and doc.get("credit_note_issued") is True):
            base = {"refund_id": refund_id, "order_id": order_id, "customer_id": customer_id,
                    "credit_note_issued": False, "store_credit_reason": allowance[1]}
            if doc is False:
                return {**base, "status": "error", "reason": NOT_CLAIMED, "claim_unknown": True,
                        "error": "the refund's record could not be read"}
            if is_unfinished(doc):
                return {**base, "status": "error", "reason": NOT_FINALIZED,
                        "error": "refund claim not finalized yet", "return_id": doc.get("return_id")}
            return {**base, "status": "credit_failed", "reason": "figures_unreadable"}

    try:
        from ..routers.returns import generate_return_id

        return_id = generate_return_id()
    except Exception:  # noqa: BLE001
        return_id = f"RET-{refund_id}"

    # (0) CLAIM-FIRST: insert the PENDING returns doc stamped with the refund id
    #     BEFORE any side effect, so a concurrent / replayed delivery is blocked.
    #     The order's refund mark before that (multi-location PR 5: Re-map).
    _mark_order(db, order_id)
    # F-1423-L (D104, D131(1)): the claim is only a claim while the unique
    # index holds -- checked STRICTLY, with the import's own helper. Not
    # confirmed: nothing is booked; the caller retries (the webhook's inbox
    # row fails, the Confirm says it could not tell and to confirm again).
    try:
        _ensure_unique_refund_index(db, _RETURNS_COLLECTION, strict=True)
    except Exception as exc:  # noqa: BLE001
        logger.error("[SHOPIFY_REFUND] refund=%s order=%s: uniq_shopify_refund_id could not be "
                     "confirmed (%s) -- nothing booked, retried", refund_id, order_id, exc)
        return {"status": "error", "reason": NOT_CLAIMED, "error": CLAIM_UNKNOWN_TEXT,
                "refund_id": refund_id, "order_id": order_id, "customer_id": customer_id,
                "credit_note_issued": False, "store_credit_reason": CLAIM_UNKNOWN_TEXT,
                "claim_unknown": True}
    now = datetime.now(timezone.utc).isoformat()
    # The points step is OWED once this refund is credited. Its marker (the
    # flag the loyalty sweep reads on a COMPLETED return) is written with the
    # CLAIM -- before the credit, the finalize and the points step -- and is
    # cleared only once the points are settled (c). A worker that dies before
    # the points step, or a failure whose own note cannot be written, still
    # leaves the sweep its row. Only a refund posted from now on carries it.
    points_marker = ({"loyalty_reversal_failed": True}
                     if _f(allowance[4]) > 0 and customer_id else {})
    claim_doc = {
        "return_id": return_id,
        "shopify_refund_id": refund_id,
        "order_id": order_id,
        "historical": bool(order.get("historical")),
        "order_number": order.get("order_number"),
        "customer_id": customer_id,
        "customer_name": order.get("customer_name"),
        "store_id": billing_store,
        # PROPOSAL only. The authoritative `restock_store_id` is written by the
        # finalize $set below, from the guard's actual answer -- never from this
        # pre-guard hint (which used to be able to name the stockless online
        # store and was then never corrected).
        "proposed_restock_store_id": restock_store,
        "restock_store_id": None,
        "restock_store_ids": [],
        "return_type": "CREDIT_NOTE",
        "source": "shopify",
        "channel": "ONLINE",
        "items": credit_note.get("lines", []),
        "returned_value": gross_refund,
        "gross_refund": gross_refund,
        "restocking_fee": 0.0,
        "net_refund": gross_refund,
        "gst_breakup": gst_view,
        "shopify_refunded_amount": credit_note.get("shopify_refunded_amount"),
        # Known now: a claim still in flight counts its Shopify money exactly
        # (its credit row, once booked, is counted by its order_id).
        "money_back": credit_note.get("money_back"),
        # The part paid with loyalty points: given back as points, never as
        # store credit (the allowance's fifth answer). Later refunds and
        # returns of the bill read it (_points_paid_share, _given_back_elsewhere).
        "points_paid_share": _f(allowance[4]),
        "settled_externally": bool(settled_externally),
        "status": "PENDING",
        "reason_summary": "Shopify refund",
        "created_by": "SYSTEM_SHOPIFY_REFUND",
        "created_at": now,
        **points_marker,
    }
    returns_coll = None
    # The already-finalized doc when this call is a RE-drive of a never-credited
    # refund (e.g. a guest confirm that finished CREDIT_FAILED). Its restock may
    # already have happened -- re-running it would mint a SECOND set of units.
    prior_doc: Optional[Dict[str, Any]] = None
    try:
        returns_coll = db.get_collection(_RETURNS_COLLECTION)
    except Exception:  # noqa: BLE001
        returns_coll = None
    held = _claim(returns_coll, claim_doc) if returns_coll is not None else "none"
    if held in ("none", "unknown"):
        # Decision D125: CLAIM-FIRST means it. With no claim nothing is booked:
        # a credit note posted without one had no returns doc to finish, to
        # re-drive or to carry its points step, and for a refund another run
        # holds (the order-history import, a second delivery) it was a second
        # reversal of the same tax. "unknown": the claim may have landed -- if
        # so it is finished later (the tick, or the same Confirm once stale),
        # so nobody books by hand.
        logger.error("[SHOPIFY_REFUND] refund=%s order=%s: no claim held (%s) -- nothing booked",
                     refund_id, order_id, held)
        why = CLAIM_UNKNOWN_TEXT if held == "unknown" else NOT_CLAIMED_TEXT
        return {
            "status": "error",
            "reason": NOT_CLAIMED,
            "error": why,
            "refund_id": refund_id,
            "order_id": order_id,
            "customer_id": customer_id,
            "credit_note_issued": False,
            "store_credit_reason": why,
            **({"claim_unknown": True} if held == "unknown" else {}),
        }
    if held == "exists":
        # A returns doc already carries this refund id. Do NOT blindly call
        # it a duplicate: it may be a STALE claim from an earlier attempt
        # that never issued the credit note (e.g. a no-customer online
        # order that finalized CREDIT_FAILED). Atomically claim the retry --
        # only when the existing row was never credited AND no other worker
        # is mid-reprocess -- so a genuinely-posted refund is still a true
        # duplicate but an unposted one gets re-driven (not silently
        # swallowed while the GST reversal is lost).
        # Decision D118: whose claim it is, is read strictly -- a
        # read that fails is an error the caller retries (nothing
        # was booked), never "duplicate".
        try:
            existing = _claim_stale_refund_for_retry(returns_coll, refund_id, now, points_marker)
            held_by_import = existing is None and import_holds(db, refund_id)
        except Exception as read_exc:  # noqa: BLE001
            logger.warning("[SHOPIFY_REFUND] refund=%s: its claim could not be read (%s) "
                           "-- nothing booked, retried", refund_id, read_exc)
            return _claim_unreadable(refund_id, order_id=order_id, customer_id=customer_id)
        prior_doc = existing
        if held_by_import:
            # Decision D103(1): held by the order-history import and
            # not finished. Nothing is booked here and it is not a
            # duplicate: the row stays open, the next import run
            # finishes the refund, and a Confirm after that reads it
            # as posted.
            logger.info("[SHOPIFY_REFUND] refund=%s held by the order-history import "
                        "(unfinished) -- nothing booked", refund_id)
            return {
                "status": "credit_failed",
                "reason": HELD_BY_IMPORT,
                "refund_id": refund_id,
                "order_id": order_id,
                "customer_id": customer_id,
                "credit_note_issued": False,
                "store_credit_reason": HELD_BY_IMPORT_TEXT,
            }
        if existing is None:
            logger.info(
                "[SHOPIFY_REFUND] refund=%s already credited -- duplicate", refund_id
            )
            _finish_points_step(db, refund_id)
            return {
                "status": "duplicate",
                "refund_id": refund_id,
                "order_id": order_id,
            }
        logger.info(
            "[SHOPIFY_REFUND] refund=%s re-attempting previously-unposted refund",
            refund_id,
        )
        # A re-drive is the same return: its credit ref, its blocked
        # task and its retry door name the doc's id, never a new one.
        return_id = existing.get("return_id") or return_id

    # (a) GST credit note -> credit_note_ledger (the CDNR source). Booked under the
    #     BILLING store with the real GST split; card refunds skip the balance bump.
    #     A re-drive first looks for the note an earlier attempt of this return
    #     already posted (SF03: a run that died after posting it): never twice.
    # The credit's balance move may have landed but could not be confirmed
    # (CreditNotConfirmed; or the ledger cannot be read; or no credit came back
    # while a ledger row of this return exists): the refund is UNFINISHED,
    # never "not issued" -- see below.
    credit_unclear = False
    try:
        credit_entry = _posted_credit(db, return_id) if prior_doc is not None else None
    except Exception as exc:  # noqa: BLE001 -- an earlier attempt's note may be there
        logger.error("[SHOPIFY_REFUND] refund=%s: its earlier credit note cannot be read: %s", refund_id, exc)
        credit_entry, credit_unclear = None, True
    money_back = credit_note.get("money_back")
    store_credit, credit_why, settlement, _, points_share = allowance
    if prior_doc is not None and prior_doc.get("points_paid_share") is not None:
        # D38: ONE source of the points share -- the one stored with the
        # claim. A re-drive never lowers, zeroes or recalculates it.
        points_share = _f(prior_doc.get("points_paid_share"))
    s34_unreadable = False
    try:
        from ..routers.returns import S34_UNREADABLE, _credit_note_window_closed, _issue_store_credit

        # Section 34 (THE rule, every credit-note door): past the window the
        # money Shopify sent back is recorded with NO credit note -- store
        # credit, if any, as ADJUSTED -- and the CA gets a task. The REAL
        # order's dates decide (this door's order carries none of them); an
        # unreadable date refuses the credit (CREDIT_FAILED, retried), it is
        # never read as "past the deadline".
        s34_closed = None
        s34_unreadable = False
        if credit_entry is None and not credit_unclear:
            try:
                _dated = db.get_collection("orders").find_one(
                    {"order_id": order_id}, {"invoice_date": 1, "created_at": 1}) or {}
            except Exception:  # noqa: BLE001
                _dated = {"created_at": "unreadable"}
            s34_closed = _credit_note_window_closed({**order, **{k: _dated[k] for k in ("invoice_date", "created_at")
                                                                 if _dated.get(k)}})
            if s34_closed == S34_UNREADABLE:
                s34_closed, s34_unreadable = None, True
                logger.error("[SHOPIFY_REFUND] refund=%s order=%s: the invoice date cannot be read; "
                             "no credit posted (section 34 unchecked)", refund_id, order_id)
                _raise_unreadable_date_task(order, refund_id)
        if s34_closed:
            _raise_s34_task(order, return_id, refund_id, s34_closed)
            # The return doc files no tax reversal either (GSTR reads its breakup).
            gst_view = {**gst_view, "taxable": 0.0, "tax": 0.0, "by_rate": {}, "section34_closed": True}
        if (credit_entry is None and not credit_unclear and customer_id and gross_refund > 0
                and store_credit is not None and not s34_unreadable):
            credit_entry = _issue_store_credit(
                customer_id,
                gross_refund,
                reason=f"Shopify refund {refund_id} for order {order_id}",
                ref=return_id,
                current_user=_system_user(billing_store),
                gross=gross_refund,
                restocking_fee=0.0,
                taxable=gst_view.get("taxable"),
                tax=gst_view.get("tax"),
                gst_rate=gst_view.get("gst_rate"),
                balance_delta=store_credit,
                settlement=settlement,
                # Ties the credit to its order the moment it lands (the
                # store-credit rule's ledger leg).
                order_id=order_id or None,
                # GSTR-1 CDNR head consistency: reverse under the SAME head the
                # parent online order filed under (its persisted interstate
                # flag); absent -> the CDNR state-compare fallback unchanged.
                interstate=(
                    order.get("interstate")
                    if isinstance(order.get("interstate"), bool)
                    else None
                ),
                credit_note=not s34_closed,
            )
    except Exception as exc:  # noqa: BLE001
        credit_unclear = credit_unclear or type(exc).__name__ == "CreditNotConfirmed"
        logger.warning("[SHOPIFY_REFUND] credit note post failed: %s", exc)
    if not credit_unclear and credit_entry is None and gross_refund > 0:
        # No credit came back -- a None answer or any other error: "not
        # issued" only if no ledger row of this return exists. A live row (a
        # lost acknowledgement, a row the door could not read or resume) or an
        # unreadable ledger means its balance move or its GST reversal may be
        # on the books -- the counter door's rule (returns.py, "one owner per
        # outcome").
        credit_unclear = _credit_row_written(db, return_id)

    if credit_unclear:
        # The store credit may already be on the customer's balance: its
        # ledger row stays ISSUING and the ten-minute reconciler settles it.
        # Finalizing CREDIT_FAILED here read as "not issued" (no tick, no
        # task, no points, Reject allowed, a hand credit invited) while the
        # reconciler made the credit real behind it. The claim stays in
        # flight instead (PENDING: is_unfinished): the answer and the row say
        # "not finished", Reject is refused, and the tick re-drives it once
        # stale -- resuming the SAME ledger row by its ref, or issuing afresh
        # if the reconciler voided it. Nothing else (restock, finalize,
        # points) runs now.
        logger.error("[SHOPIFY_REFUND] refund=%s order=%s: store credit not confirmed -- left unfinished",
                     refund_id, order_id)
        return {"status": "error", "reason": NOT_FINALIZED, "error": "store credit not confirmed yet",
                "refund_id": refund_id, "order_id": order_id, "return_id": return_id,
                "customer_id": customer_id, "credit_note_issued": False}

    # (b) Restock the refunded serialized units back to the fulfilling store --
    # unless the IMS cancel door already put them back. Asked HERE, at post
    # time, because the door can run AFTER the refund was queued (staff cancel
    # while the accountant's review row still proposes the restock): the SOLD
    # unit is gone by the confirm, and the restock would mint a phantom.
    # Likewise a counter return taken after the refund was queued: its unit is
    # on the shelf again (the returnable-qty answer, asked again now).
    if _ims_cancel_door_ran(order):
        return_lines = [line.model_copy(update={"restock": False}) for line in return_lines]
    # What this post asks to put back, before the cap: the stock step settles
    # another run's booking of these lines first (restock_refund), and only
    # then caps -- a booking left by a post that died is no unit back.
    asked_lines = list(return_lines)
    return_lines, _, unknown = _cap_restock_to_returnable(return_lines, order, refund_id)
    # An unreadable SOLD answer: restock nothing now and keep the restock OPEN
    # (applied=False, a task, the /returns/{id}/restock retry) -- the same
    # posture as an order that cannot be read.
    unread = ("the order" if restock_unverified
              else "this order's SOLD units or its earlier returns")
    restock_unverified = restock_unverified or unknown
    restock_result: Dict[str, Any] = {
        "restocked": [],
        "restock_stock_ids": [],
        "applied": False,
        "skipped": [],
        "restock_store_id": None,
        "restock_store_ids": [],
        "restock_store_redirected_from": None,
        "restock_store_reason": None,
    }
    # IDEMPOTENT RESTOCK. This call can be a RE-drive of a refund that already
    # finalized without a credit note (a guest confirm -> CREDIT_FAILED, which is
    # confirmable again). The credit note must be retried; the RESTOCK must NOT
    # -- re-running it mints a SECOND set of units, so two physical frames end up
    # as four AVAILABLE rows across live shelves.
    prior_restocked = bool((prior_doc or {}).get("restock_applied"))
    if prior_restocked:
        logger.info(
            "[SHOPIFY_REFUND] refund=%s already restocked on an earlier attempt "
            "-- re-driving the credit note ONLY (no second restock)",
            refund_id,
        )
        # Its rows and stock ids stay: the finalize merges the prior doc's.
        restock_result = {
            "restocked": [],
            "restock_stock_ids": [],
            "applied": True,
            "skipped": [],
            "restock_store_id": (prior_doc or {}).get("restock_store_id"),
            "restock_store_ids": (prior_doc or {}).get("restock_store_ids", []),
            "restock_store_redirected_from": (prior_doc or {}).get(
                "restock_store_redirected_from"
            ),
            "restock_store_reason": (prior_doc or {}).get("restock_store_reason"),
        }
    elif restock_unverified and any(line.restock for line in return_lines):
        # We could not read the real order (or its SOLD units), so we do NOT
        # know which shop shipped which unit, or whether it is still out. There is no safe fallback -- a single-store guess strands
        # the other shop's real unit SOLD forever and mints a phantom on a live
        # shelf, while reporting success. Restock NOTHING, fail loud, and let the
        # blocked units surface as a task + the /returns/{id}/restock retry.
        # The credit note (the money + GST leg) still posts below.
        from ..routers.returns import (
            _RESTOCK_ROUTE_UNRESOLVED,
            _raise_restock_blocked_task,
            _restock_intent_rows,
        )

        logger.error(
            "[SHOPIFY_REFUND] restock BLOCKED for refund=%s order=%s: the order "
            "or its SOLD units could not be read, so where each unit goes is unknown. "
            "Nothing restocked (a single-store guess would strand one shop's "
            "unit and mint a phantom on another). Credit note still posted.",
            refund_id,
            order_id,
        )
        units = [
            {
                "product_id": getattr(line, "product_id", None),
                "sku": getattr(line, "sku", ""),
                "product_name": getattr(line, "product_name", ""),
            }
            for line in return_lines
            if line.restock
        ]
        restock_result = {
            "restocked": _restock_intent_rows(units),
            "restock_stock_ids": [],
            "applied": False,
            "skipped": [],
            "restock_store_id": None,
            "restock_store_ids": [],
            "restock_store_redirected_from": billing_store,
            "restock_store_reason": _RESTOCK_ROUTE_UNRESOLVED,
        }
        _raise_restock_blocked_task(
            return_id or refund_id, order_id, billing_store, units, None, unread=unread,
            historical=None if unread == "the order" else bool(order.get("historical")),
            order_number=order.get("order_number"), refund_id=refund_id,
        )
    else:
        slot_index_missing = False
        try:
            from ..routers.returns import _restock_good_items

            # Hand the guard the ORDER's own store (the ONLINE billing bucket)
            # and the VERIFIED order dict, and let the SINGLE F9 router decide
            # where each unit goes. Pre-resolving a physical store here (what
            # this door used to do) made is_online_store False, so the guard
            # short-circuited "already physical" and its per-unit narrowing
            # NEVER ran on the dominant automated door -- booking every unit of
            # a two-shop order to the alphabetically-first shop.
            # Booked on the order lines first (_restock_booked): Goods back or
            # the retry door may run for this refund too, before or after.
            # None: one of them just put the units back -- nothing to restock.
            restock_result = restock_refund(order, asked_lines, refund_id, return_id or refund_id,
                                            lambda ls, keys: _restock_good_items(
                ls,
                billing_store,
                return_id or refund_id,
                order_id=order_id,
                user_id="SYSTEM_SHOPIFY_REFUND",
                slot_keys=keys,
                # No human counter on this door (it runs as SYSTEM), and the
                # stored review-row proposal is NOT a routing signal: it is
                # derived from the same stamps as tier-1, so it is either
                # redundant or -- when the stamps are missing -- baseless. The
                # counter door still supplies the operator's real store here.
                processing_store_id=None,
                order=order,
            )) or {**restock_result, "applied": True}
        except ReturnSlotIndexMissing:
            # D82(2): nothing booked, nothing written. The money part of the
            # refund stands; the restock stays open and its task says why.
            slot_index_missing = True
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[SHOPIFY_REFUND] restock failed (recorded, not applied): %s", exc
            )
        # Restock OPEN is one rule: applied=False, a task, the retry --
        # whether the booking or a stock write raised (its claims are
        # released) or _restock_good_items answered soft (a stock read or
        # write it could not make, no stock repository, a mint that failed):
        # AUTO never leaves a unit SOLD with nobody told. Deduped on the
        # return: a route with no physical shop already raised its own.
        from ..routers.returns import _raise_restock_blocked_task

        if not restock_result.get("applied"):
            _raise_restock_blocked_task(
                return_id or refund_id, order_id, billing_store,
                [{"product_id": line.product_id, "sku": getattr(line, "sku", ""),
                  "product_name": getattr(line, "product_name", "")}
                 for line in return_lines if line.restock],
                None, unread=("or write this order's stock records safely (the database check that keeps "
                              "one returned piece to one stock record is not installed - tell head office)"
                              if slot_index_missing else "or write this order's stock records"),
                historical=bool(order.get("historical")),
                order_number=order.get("order_number"), refund_id=refund_id,
            )

    # Finalize: a credit note that SHOULD have issued (gross>0) but didn't must NOT
    # be marked COMPLETED (finding #6) -> CREDIT_FAILED, so the accountant gets a
    # surface while the refund id stays consumed (idempotency preserved).
    credit_ok = bool(credit_entry)
    result_status = "credited"
    final_status = "COMPLETED"
    if gross_refund > 0 and not credit_ok:
        result_status = "credit_failed"
        final_status = "CREDIT_FAILED"
    from ..routers.returns import S34_UNREADABLE as _S34_UNREADABLE

    fail_reason = _S34_UNREADABLE if s34_unreadable and not credit_ok else None

    restock_applied = bool(restock_result.get("applied"))
    # A re-drive MERGES its restock into the doc's: an earlier attempt's units
    # stay on it (overwritten, they vanished from the doc that counts this
    # refund's restock, and the next door restocked them again).
    from ..routers.returns import _merge_restocked

    restocked = _merge_restocked((prior_doc or {}).get("restocked"),
                                 restock_result.get("restocked", []))
    stock_ids = list(dict.fromkeys([*((prior_doc or {}).get("restock_stock_ids") or []),
                                    *restock_result.get("restock_stock_ids", [])]))
    update_fields = {
        "status": final_status,
        "credit_amount": gross_refund if credit_ok else None,
        "credit_entry": credit_entry,
        # Zeroed past the section 34 window: the doc files no tax reversal.
        "gst_breakup": gst_view,
        "credit_note_issued": credit_ok,
        "settled_externally": bool(settled_externally),
        "money_back": money_back,
        "points_paid_share": _f(points_share),
        "store_credit_reason": credit_why,
        "restocked": restocked,
        "restock_applied": restock_applied,
        "restock_stock_ids": stock_ids,
        # The guard's ACTUAL routing answer overwrites the pre-guard proposal,
        # so the returns doc can never claim units went to a store they did not
        # (this door previously wrote the proposal once and never corrected it).
        "restock_store_id": restock_result.get("restock_store_id"),
        "restock_store_ids": restock_result.get("restock_store_ids", []),
        "restock_store_redirected_from": restock_result.get(
            "restock_store_redirected_from"
        ),
        "restock_store_reason": restock_result.get("restock_store_reason"),
        # Release the retry claim so a legitimate later retry of a still-uncredited
        # row can re-claim it; a genuinely credited row is already guarded by
        # credit_note_issued=True, so clearing this here is safe either way.
        "reprocessing_at": None,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    finalized = True
    try:
        returns_coll.update_one(
            {"shopify_refund_id": refund_id}, {"$set": update_fields}
        )
    except Exception as exc:  # noqa: BLE001
        # The same rule as the claim: an error does not say the write did not
        # land, so the stored doc decides (this very write's own stamp on it).
        finalized = _finalize_landed(returns_coll, refund_id, update_fields["updated_at"])
        logger.error("[SHOPIFY_REFUND] returns doc finalize not acknowledged (landed=%s): %s",
                     finalized, exc)
    if finalized and not restock_applied and any(getattr(ln, "restock", False) for ln in asked_lines):
        _mark_step_started(returns_coll, refund_id)
    if finalized and credit_ok and prior_doc is not None:
        _close_unfinished_task(refund_id)

    # (c) The points-paid part goes back AS POINTS, once the refund is booked
    #     (a CREDIT_FAILED post is re-driven under the same return id, so the
    #     restore -- keyed on it -- runs exactly once). Not restored now: the
    #     doc stays flagged (points_marker, written with the claim) and the
    #     scheduled loyalty sweep finishes it. The flag only goes DOWN here.
    points_restored = 0
    if credit_ok and _f(points_share) > 0 and customer_id:
        from ..routers.loyalty import restore_return_points

        restored = restore_return_points(return_id, order_id, customer_id, _f(points_share))
        points_restored = int(restored.get("redeemed_restored") or 0)
        if restored.get("ok") and returns_coll is not None:
            try:
                returns_coll.update_one({"shopify_refund_id": refund_id}, {"$set": {
                    "loyalty_reversal_failed": False}})
            except Exception as exc:  # noqa: BLE001
                # Still flagged: the sweep runs the restore again (it moves
                # nothing twice) and clears it.
                logger.error("[SHOPIFY_REFUND] refund=%s points flag not cleared: %s", refund_id, exc)

    if not finalized:
        # The return still reads PENDING (its credit posted, or not). Answering
        # "credited" closed the review row (or the inbox row) on a return no
        # sweep, resend or second Confirm finishes -- its points step with it.
        # A failure keeps that row open: the same refund sent again re-claims
        # this return once the claim is stale (_claim_stale_refund_for_retry),
        # finds the credit already posted (_posted_credit), books restock per
        # order line and finalizes it -- nothing twice.
        result_status, fail_reason = "error", NOT_FINALIZED

    logger.info(
        "[SHOPIFY_REFUND] AUTO-posted refund=%s order=%s credit=%s tax=%s "
        "credit_issued=%s settled_externally=%s restock_applied=%s",
        refund_id,
        order_id,
        gross_refund,
        gst_view.get("tax"),
        credit_ok,
        settled_externally,
        restock_applied,
    )
    return {
        "status": result_status,
        **({"reason": fail_reason} if fail_reason else {}),
        # What the inbox drain logs for a failure (nexus._raise_if_failed).
        **({"error": "refund claim not finalized yet"} if fail_reason == NOT_FINALIZED else {}),
        "refund_id": refund_id,
        "shopify_order_id": _norm(order.get("shopify_order_id")),
        "order_id": order_id,
        "return_id": return_id,
        "customer_id": customer_id,
        "gross_refund": gross_refund,
        "gst_breakup": gst_view,
        "credit_note_issued": credit_ok,
        "settled_externally": bool(settled_externally),
        # The redeemable part the customer got (the ledger row's balance move).
        "store_credit": _f((credit_entry or {}).get("delta")),
        "store_credit_reason": credit_why,
        "points_paid_share": _f(points_share),
        "points_restored": points_restored,
        "restock_applied": restock_applied,
        # Where the units ACTUALLY landed (None when the restock was blocked or
        # a split sent them to several shops -- see restock_store_ids).
        "restock_store_id": restock_result.get("restock_store_id"),
        "restock_store_ids": restock_result.get("restock_store_ids", []),
        "restock_store_reason": restock_result.get("restock_store_reason"),
        # Empty with restock_applied=True: nothing was put back (the goods are
        # still out) -- the screen says so and points at Goods back.
        "restock_stock_ids": stock_ids,
        # A historical order: booked, and a task hands the frames to stock-in.
        "stock_in_task": restock_result.get("stock_in_task"),
        "stock_in_store_id": restock_result.get("stock_in_store_id"),
        # Its restock left open is never "put back" by a re-run: the screen says so.
        "historical": bool(order.get("historical")),
    }


def _is_test_order(order: Dict[str, Any]) -> bool:
    """A Shopify test checkout (owner ruling 27) -- never a sale."""
    return bool(order.get("is_test")) or str(order.get("status") or "").upper() == "TEST"


_FULFILMENT_CONTEXT_KEYS = (
    "fulfillment_stores",
    "fulfillment_breakdown",
    "fulfillment_route",
    "channel",
    "interstate",
    # The IMS cancel door's stamps (_ims_cancel_door_ran): a door that ran
    # after the review row was queued means the units are already back.
    "cancelled_by",
    "cancel_stock_released",
    # The order lines, for the returnable-qty cap (_cap_restock_to_returnable):
    # a counter return taken after the row was queued put its unit back too.
    "items",
    # The SOLD-unit cap's exemption (_cap_restock_to_sold_units).
    "historical",
    # A Shopify test order (ruling 27): post_from_review refuses it.
    "is_test",
    # The order staff can look up: _stock_in_task names it on every door.
    "order_number",
)


def _merge_fulfilment_context(order: Dict[str, Any]) -> bool:
    """Copy the REAL order's fulfilment stamps onto a rebuilt order dict.

    `fulfillment_stores` / `fulfillment_breakdown` are the ONLY record of which
    physical shop shipped each unit, and the restock router needs them to send
    each returned unit back to the shop it left. A review row does not store
    them, so a dict rebuilt from the row must be topped up here.

    Mutates ``order``. Returns True only when the real order was actually READ
    -- i.e. the routing evidence is VERIFIED.

    Returning a bool is load-bearing, not cosmetic. This used to return the
    (untouched) dict on failure, and because that dict is non-None it SUPPRESSED
    the router's own re-load at returns.py `if order is None` -- so an
    unreadable order silently fell through to a single-store fallback and landed
    every unit of a multi-shop order on one shop: the other shop's real unit
    stranded SOLD forever and a phantom minted on a live shelf, reported as a
    success. The caller MUST NOT restock against an unverified order; there is
    no safe fallback here, only a guess that looks like an answer."""
    if not order.get("order_id"):
        return False
    try:
        from ..routers.returns import _load_order_for_restock

        real = _load_order_for_restock(order.get("order_id"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[SHOPIFY_REFUND] fulfilment-context load failed: %s", exc)
        real = None
    if not isinstance(real, dict):
        return False
    for key in _FULFILMENT_CONTEXT_KEYS:
        if real.get(key) is not None and order.get(key) is None:
            order[key] = real[key]
    return True


def post_from_review(db, review: Dict[str, Any]) -> Dict[str, Any]:
    """Post the credit note + restock from a STORED `shopify_refund_review` row
    (the accountant CONFIRM action). Rebuilds the order context + ReturnLine list
    from the row and calls the SAME `_post_credit_and_restock` the AUTO path uses,
    so a confirmed refund books identically. NEVER raises; returns the post
    result. The caller (the consumer router) stamps the review row status."""
    if not isinstance(review, dict):
        return {"status": "skipped", "reason": "bad_review"}
    refund_id = _norm(review.get("shopify_refund_id"))
    credit_note = review.get("credit_note") or {}
    if not refund_id or not credit_note:
        return {"status": "skipped", "reason": "no_credit_note", "refund_id": refund_id}

    order = {
        "order_id": review.get("order_id"),
        "order_number": review.get("order_number"),
        "customer_id": review.get("customer_id"),
        "customer_name": review.get("customer_name"),
        "store_id": review.get("store_id"),
        "shopify_order_id": review.get("shopify_order_id"),
    }
    # SHOPIFY_REFUND_AUTO is OFF by default, so THIS is the door every live
    # refund walks through. The rebuilt dict above carries no fulfilment stamps,
    # and handing a NON-None order to _restock_good_items suppresses its own
    # re-load -- which killed per-unit routing on exactly the path that runs:
    # every confirm fell through to the alphabetically-first fallback store,
    # stranding the other shop's real unit SOLD forever and minting a phantom on
    # a live physical shelf. Merge the REAL order's fulfilment stamps back on.
    # A review row with no order_id cannot be verified at all. Today that shape
    # is kept out by the _CONFIRMABLE allow-list in
    # routers/online_store_refund_reviews.py (an UNMATCHED row is not
    # confirmable) -- a guard in a DIFFERENT file with nothing linking the two.
    # _merge_fulfilment_context returning False covers it here as well, so this
    # function is safe on its own terms.
    verified = _merge_fulfilment_context(order)
    if _is_test_order(order):
        return {"status": "skipped", "reason": "test_order", "refund_id": refund_id}
    return_lines = _return_lines_from_proposed(review.get("proposed_restock") or [])
    settled_externally = bool(
        review.get("settled_externally") or credit_note.get("settled_externally")
    )
    return _post_credit_and_restock(
        db,
        refund_id=refund_id,
        order=order,
        return_lines=return_lines,
        credit_note=credit_note,
        # Display hint only (see _proposed_restock_store_for_order). Rows
        # written before the rename carry it under the old key.
        restock_store=(
            review.get("proposed_restock_store_id")
            or review.get("restock_store_id")
        ),
        settled_externally=settled_externally,
        # Could not read the real order -> we do NOT know which shop shipped
        # which unit. Refuse to restock rather than guess; the credit note still
        # posts and the blocked units become a visible, retryable task.
        restock_unverified=not verified,
    )


_Held = List[Tuple[Dict[str, Any], float, str, str]]


def _mark_step_started(returns_coll: Any, refund_id: str) -> None:
    """D130(1): a confirm / AUTO post that says the goods are back STARTED
    this record's stock step. Left open (a unit write failed, the stock or
    the order unreadable, the slot index missing), the record carries a
    start like any stopped step -- a token and its start, no closing stamp
    -- so the hourly sweep finishes it (returns._stock_step_stopped) and a
    run that still cannot place it keeps one task open (D130(2)). Only when
    no claim is on the record: a running Update stock keeps its own.
    Fail-soft: the record's blocked task still names the re-run."""
    try:
        returns_coll.update_one(
            {"shopify_refund_id": refund_id, "restock_applied": {"$ne": True}, "restock_claim": None},
            {"$set": {"restock_claim": f"post:{uuid.uuid4().hex}", "restock_in_progress": False,
                      "restock_started_at": datetime.now(timezone.utc).isoformat()}})
    except Exception as exc:  # noqa: BLE001
        logger.warning("[SHOPIFY_REFUND] refund=%s stock step start not recorded: %s", refund_id, exc)


class ReturnSlotIndexMissing(RuntimeError):
    """D82(2): the unique return-slot indexes are not on the stock (or cannot
    be read): no Shopify refund door places a unit."""


class StockUnreadable(RuntimeError):
    """A Shopify refund door could not read what is still out (the caps):
    nothing is booked or placed on a guess."""


class SlotConflict(RuntimeError):
    """A booking was refused because another run's booking of this refund
    named one of its slots in the meantime: plan again (restock_refund)."""


def restock_refund(
    order: Dict[str, Any], lines: List[Any], refund_id: str, return_id: str,
    restock: Callable[[List[Any], Optional[List[str]]], Dict[str, Any]],
    processing_store_id: Optional[str] = None,
    owner: Optional[str] = None,
    before_booking: Optional[Callable[[Optional[List[str]]], None]] = None,
) -> Optional[Dict[str, Any]]:
    """THE stock step of a Shopify refund, for every door that runs it (D129):
    the confirm / AUTO post and its re-drive, Goods back, and the record's
    claimed step ('Update stock', 'Retry stock step', the hourly sweep:
    returns._retry_claimed). Every run has an owner (`owner`: the record
    claim's token; a door with none gets a fresh id) and books each piece
    under a token naming that run, the order line, the refund and the return
    SLOT of each piece (booking_token): the booking IS its intent, written in
    the same write that counts it on the line, so no slot is ever chosen and
    not yet reserved.

    1. settle_bookings: every booking of this refund ANOTHER run left on
       these lines with a piece whose slot no stock row holds -- a run that
       died, stalled, or is still between its booking and its unit write --
       is TAKEN OVER (its token replaced by one of this run's, same units,
       same slots): this run places those pieces on those SAME slots, so a
       late write of the other run hits a used slot and is credited, and its
       un-booking finds its token gone. On a historical order the booking
       stays and its stock-in task is raised under that run's fixed id.
    2. The rest is capped on the lines as they now stand
       (_cap_restock_to_returnable; StockUnreadable when unreadable).
    3. New pieces get the lowest free slots that no stock row holds and no
       booking of this refund names (returns._return_slot_keys `reserved`).
    4. `before_booking(slot_keys)` (the claimed step renews its claim:
       _ClaimLost books nothing), then the new pieces are booked -- refused
       while any booking of this refund names one of their slots
       (SlotConflict: planned again) -- and every piece is placed
       (_restock_booked; `restock` is the door's returns._restock_good_items
       call, given the lines and their slots in plan order).

    None: nothing of this refund was left to put back (another door booked
    it). D82(2): ReturnSlotIndexMissing before anything is written."""
    from ..routers import returns as _r

    owner = owner or uuid.uuid4().hex
    historical = bool(order.get("historical"))
    if not historical and not _r._return_slot_index_ok():
        raise ReturnSlotIndexMissing(refund_id)
    for _attempt in range(3):
        slot_keys: Optional[List[str]] = None
        try:
            # Read the lines as they stand now (a run refused on a slot reads
            # them again: the booking that refused it is on them).
            adopted = settle_bookings(_with_fresh_lines(order), lines, refund_id, return_id, owner)
            order = _with_fresh_lines(order)
            others = _others_booked(order, refund_id, owner)
            capped, _, unknown = _cap_restock_to_returnable(lines, order, refund_id)
            if not historical and not unknown:
                stock_repo = _r.get_stock_repository()
                if stock_repo is not None:
                    units = _r.restock_engine.plan_restock([ln.model_dump() for ln in capped]).get("units", [])
                    slot_keys = _r._return_slot_keys(stock_repo, return_id, "back", units, None, None,
                                                     _slots_named(order, refund_id))
        except Exception as exc:  # noqa: BLE001 -- no answer: nothing is placed on a guess
            logger.warning("[SHOPIFY_REFUND] stock step of refund=%s could not read its bookings or slots: %s",
                           refund_id, exc)
            raise StockUnreadable(refund_id) from exc
        if unknown:
            raise StockUnreadable(refund_id)
        if before_booking is not None:
            before_booking(slot_keys)
        try:
            out = _restock_booked(order, capped, refund_id, lambda ls, keys=None: restock(ls, keys),
                                  processing_store_id=processing_store_id,
                                  owner=owner, slot_keys=slot_keys, adopted=adopted)
        except SlotConflict:
            continue
        if out is not None:
            # A booking of another run still on the lines after the settle (a
            # landed one): what this run's 'applied' may rest on.
            out["booked_before"] = others
        return out
    raise StockUnreadable(refund_id)


def _with_fresh_lines(order: Dict[str, Any]) -> Dict[str, Any]:
    """The order with its lines (and their bookings) read again: a settle or
    a concurrent door may have changed them. A removed line the caller had
    merged in (returns._with_removed_lines) stays merged. RAISES when the
    order cannot be read (nothing is placed on a guess)."""
    from ..routers import returns as _r

    coll = _r._orders_coll()
    if coll is None or not order.get("order_id"):
        return order
    fresh = coll.find_one({"order_id": order.get("order_id")}, {"items": 1, "removed_lines": 1})
    if not fresh:
        return order
    ids = {str(it.get("item_id")) for it in order.get("items") or [] if isinstance(it, dict)}
    merged = [it for it in fresh.get("removed_lines") or []
              if isinstance(it, dict) and str(it.get("item_id")) in ids]
    return {**order, "items": [*(fresh.get("items") or []), *merged]}


def _refund_tokens(order: Dict[str, Any], refund_id: str) -> List[Tuple[Dict[str, Any], str, Tuple]]:
    """(order line, token, parsed) of every booking_token of this refund on
    the order's lines."""
    out = []
    for it in order.get("items") or []:
        for token in (it.get("claim_tokens") or []) if isinstance(it, dict) else []:
            got = parse_booking_token(token)
            if got is not None and got[3] == refund_id:
                out.append((it, str(token), got))
    return out


def _slots_named(order: Dict[str, Any], refund_id: str) -> set:
    """Every slot a booking of this refund names: no new piece takes one."""
    return {k for _it, _t, got in _refund_tokens(order, refund_id) for k in got[4]}


def _others_booked(order: Dict[str, Any], refund_id: str, owner: str) -> bool:
    """Some unit of this refund is booked on these lines by another run (or
    by a booking with no run): this run did not land it."""
    mine = sum(got[1] for _it, _t, got in _refund_tokens(order, refund_id) if got[0] == owner)
    total = sum(_f((it.get("restocked_refunds") or {}).get(refund_id))
                for it in order.get("items") or [] if isinstance(it, dict))
    return total > mine + 1e-9


_Adopted = List[Tuple[Any, Tuple[Dict[str, Any], float, str, str], List[str]]]


def settle_bookings(order: Dict[str, Any], lines: List[Any], refund_id: str, return_id: str,
                    owner: str) -> _Adopted:
    """D122(3), D129: what this run takes over of the bookings ANOTHER run of
    this refund's stock step left on the lines it restocks. The other run may
    have died, stalled, or still be running between its booking and its unit
    write -- the slots make all three safe:

    * every slot of its booking held by a stock row (now or in its history):
      the pieces landed -- the booking stays the other run's;
    * a slot no row holds: the booking is TAKEN OVER whole (_adopt: its token
      replaced by this run's, the same units and slots, one write; the line's
      counts never move) and this run places its pieces on those SAME slots.
      A held slot among them is credited, never placed twice; a late write
      of the other run hits a used slot and is credited; its un-booking finds
      its token gone and takes nothing back;
    * a HISTORICAL order has no stock rows: its booking IS the piece and its
      stock-in task the one thing behind it. A run's bookings with no task
      get that task raised here, once for the run's units, under that run's
      own ref and fixed id (stock_in_task_id), so the run, if it wakes, finds
      it or is refused by the database: one task per booking, never two
      (D129(1)). The booking stays.

    Bookings of THIS run (an earlier attempt of it that was refused on a
    slot) are its own to place. Returns [(line to place, held row, slots)].
    RAISES when the stock, the tasks or a line cannot be read or written:
    nothing is placed on a guess."""
    from ..routers import returns as _r

    historical = bool(order.get("historical"))
    stock_repo = None if historical else _r.get_stock_repository()
    idx = _r._order_line_index(order)
    adopted: _Adopted = []
    tasks_owed: Dict[str, List[Any]] = {}
    seen: set = set()
    for ln in lines:
        orig = _r._resolve_original_line(ln, idx)
        if orig is None or not ln.restock or id(orig) in seen:
            continue
        seen.add(id(orig))
        pid = str(ln.product_id or "")
        for token in list(orig.get("claim_tokens") or []):
            got = parse_booking_token(token)
            if got is None or got[3] != refund_id:
                continue
            run, qty, _line, _refund, slots = got
            if historical:
                if run != owner:
                    row = tasks_owed.setdefault(run, [0.0, set()])
                    row[0] += qty
                    row[1].add(str(ln.sku or ln.product_id))
                continue
            if getattr(stock_repo, "collection", None) is None or len(slots) != int(qty):
                # No slot to read (a stock store with no collection), or a
                # token that names none: no answer -- left as it is.
                continue
            if run != owner:
                if all(_r._slot_holder(stock_repo, k) is not None for k in slots):
                    continue  # landed
                token = _adopt(order, orig, str(token), owner, qty, refund_id, slots)
                if token is None:
                    continue  # taken back or taken over meanwhile: the cap reads it again
            piece = ln.model_copy(update={"return_qty": qty, "restock": True})
            adopted.append((piece, (orig, qty, pid, str(token)), list(slots)))
    for run, (units, items) in tasks_owed.items():
        if task_on(_task_repo(), stock_in_ref(refund_id, run)) is None:
            out = raise_stock_in_task(order, units, items, f"Shopify refund {refund_id}",
                                      stock_in_ref(refund_id, run), None, refund_id=refund_id,
                                      task_id=stock_in_task_id(refund_id, run))
            if not out.get("applied"):
                raise RuntimeError(f"the stock-in task of a booking on order {order.get('order_id')} "
                                   "could not be raised")
    return adopted


def _adopt(order: Dict[str, Any], orig: Dict[str, Any], token: str, owner: str, qty: float,
           refund_id: str, slots: List[str]) -> Optional[str]:
    """Take over ANOTHER run's booking `token` on one order line: the token
    is replaced by this run's, naming the same units and slots, in ONE write
    matched on the old token (the line's returned_qty and the refund's mark
    do not move). Returns the new token; None when the old one is no longer
    on the line (its run took it back, or another run took it over first).
    An error is decided by reading the line again (a lost reply)."""
    from ..routers.returns import _orders_coll

    coll = _orders_coll()
    item_id = orig.get("item_id") or orig.get("id")
    new = booking_token(owner, orig, qty, refund_id, slots)
    ident = {"item_id": item_id} if item_id else {"product_id": orig.get("product_id")}
    match = {"order_id": order.get("order_id"), "items": {"$elemMatch": {**ident, "claim_tokens": token}}}
    try:
        res = coll.update_one(match, {"$set": {"items.$[i].claim_tokens.$[t]": new}},
                              array_filters=[{f"i.{k}": v for k, v in ident.items()}, {"t": token}])
        if getattr(res, "matched_count", 0):
            return new
    except Exception as exc:  # noqa: BLE001
        logger.warning("[SHOPIFY_REFUND] take-over of booking %s errored: %s", token, exc)
    mine = {"order_id": order.get("order_id"), "items": {"$elemMatch": {**ident, "claim_tokens": new}}}
    if coll.find_one(mine) is not None:
        return new
    if coll.find_one(match) is not None:
        # The write did not land and the other run's booking is still there:
        # no take-over, and no answer either. Read as "taken back", the cap
        # counted the booking as done and the run stamped 'applied' with its
        # piece never placed -- so the step answers unreadable instead
        # (restock_refund: StockUnreadable, nothing placed, its task open).
        raise RuntimeError(f"take-over of a booking on order {order.get('order_id')} was not written")
    return None


def _task_repo() -> Any:
    from ..dependencies import get_task_repository

    return get_task_repository()


def _restock_booked(
    order: Dict[str, Any], lines: List[Any], refund_id: str,
    restock: Callable[..., Dict[str, Any]],
    processing_store_id: Optional[str] = None,
    owner: Optional[str] = None,
    slot_keys: Optional[List[str]] = None,
    adopted: Optional[_Adopted] = None,
) -> Optional[Dict[str, Any]]:
    """Book and place a Shopify refund's capped restock lines (every door
    reaches it through restock_refund, which settles and caps first). Every
    restock line is first booked on its order line (_hold_returned_qty): its
    returned_qty, which the counter return door and every cap read, and this
    refund's mark (its units put back on that line), so the refund never
    restocks a unit of the line a second time, whichever door runs first. A
    booking naming its slots stays once a unit write was tried (the next run
    reads its slots); only a booking with no slots (a stock store with no
    collection) is un-booked by count when its unit did not land. A HISTORICAL
    order (our own Shopify order-history import, older than IMS stock) is
    booked the same way but never restocked by any door (owner 2026-10-01):
    its booking raises ONE task to add the frames through stock-in
    (_stock_in_task). None: another door booked those units first (nothing
    restocked).

    `owner` / `slot_keys`: the run and the slots its pieces were given; each
    booking's token names both (booking_token), so whoever runs next can tell
    a piece that landed from one that did not (settle_bookings). `adopted`:
    the bookings this run took over (settle_bookings), placed first, on their
    own slots. `restock(pieces)` -- from restock_refund `restock(pieces,
    slots)`, one slot per unit in plan order -- places them.

    D82(2): RAISES ReturnSlotIndexMissing, before anything is booked or
    written, when the unique return-slot indexes are missing or unreadable
    (returns._return_slot_index_ok)."""
    if not order.get("historical"):
        from ..routers.returns import _return_slot_index_ok

        if not _return_slot_index_ok():
            raise ReturnSlotIndexMissing(refund_id)
    adopted = list(adopted or [])
    held = _hold_returned_qty(order, lines, refund_id, owner, slot_keys)
    if held is None and not adopted:
        return None
    if order.get("historical"):
        return _stock_in_task(order, lines, held or [], refund_id, processing_store_id, owner)
    pieces = [piece for piece, _row, _slots in adopted] + (list(lines) if held is not None else [])
    keys = ([k for _piece, _row, slots in adopted for k in slots]
            + (list(slot_keys or []) if held is not None else []))
    held = [row for _piece, row, _slots in adopted] + (held or [])
    result: Dict[str, Any] = {"applied": False}
    unbooked = 0.0
    # The same test settle_bookings reads a booking's slots by: a stock store
    # with a collection. With none, nobody could ever read the slots, so a
    # booking there is un-booked by count as before.
    from ..routers.returns import get_stock_repository

    readable = getattr(get_stock_repository(), "collection", None) is not None
    try:
        result = restock(pieces, keys or None) if (adopted or slot_keys is not None) else restock(pieces)
    finally:
        # Once a unit write was tried, a booking that names its run and its
        # slots is NEVER taken back: whether its piece landed is what its
        # slots say, and whoever runs next reads them (settle_bookings: held
        # -> landed, free -> taken over and placed on the same slots). Taking
        # it back un-booked the wrong line when two lines of one product had
        # one write fail (the count is per product, the slots per booking),
        # and un-booked a piece a live worker this run took over still
        # landed: either way a later run placed one piece twice.
        unbooked = _release_unlanded(
            order, [row for row in held if not (readable and _names_its_slots(row))], result, refund_id)
    # What this call took back off the order lines (returns._reopen_by_booking).
    result["unbooked"] = unbooked
    # Its units are in the mark: a doc row of them must never add to it.
    for row in result.get("restocked") or []:
        if isinstance(row, dict):
            row["booked"] = True
    return result


def booking_token(owner: str, orig_line: Dict[str, Any], qty: float, refund_id: str = "",
                  slots: Optional[List[str]] = None) -> str:
    """The token of one run's booking on ONE order line:
    "<run>|<units>|<line>|<refund>|<slot>,<slot>". Deterministic, so the same
    run booking the same line again changes nothing, and whoever runs next
    finds it and knows which run, how many units, which refund and which
    slots (parse_booking_token, settle_bookings)."""
    line = orig_line.get("item_id") or orig_line.get("id") or orig_line.get("product_id")
    return f"{owner}|{qty:g}|{line}|{refund_id}|{','.join(slots or [])}"


def parse_booking_token(token: Any) -> Optional[Tuple[str, float, str, str, List[str]]]:
    """(run, units, line, refund, slots) of a booking_token; None for any
    other token (a counter return's, a booking with no run)."""
    parts = str(token).split("|", 4)
    if len(parts) != 5:
        return None
    try:
        qty = float(parts[1])
    except ValueError:
        return None
    return parts[0], qty, parts[2], parts[3], [s for s in parts[4].split(",") if s]


def stock_in_ref(refund_id: str, owner: Optional[str] = None) -> str:
    """The ref of the stock-in task one booking of a historical order's
    refund raises: its own per booking (its run)."""
    return f"historical_stock_in:{refund_id}:{owner or uuid.uuid4().hex[:8]}"


def stock_in_task_id(refund_id: str, owner: str) -> str:
    """The FIXED id of that task: the run itself and whoever settles its
    booking raise it under the same id, so the database keeps one."""
    import hashlib

    return "TSK-HSI-" + hashlib.sha256(f"{refund_id}:{owner}".encode()).hexdigest()[:16].upper()


def task_on(tasks: Any, source_ref: str) -> Optional[Dict[str, Any]]:
    """A task under `source_ref` in ANY status (open, done or cancelled), or
    None. RAISES on a read error: the repository's find_many swallows one
    into [] -- "never raised" -- so its collection is read (active_tasks)."""
    if tasks is None:
        return None
    coll = getattr(tasks, "collection", None)
    if coll is not None:
        return coll.find_one({"source_ref": source_ref})
    return next(iter(tasks.find_many({"source_ref": source_ref}) or []), None)


def _hold_returned_qty(order: Dict[str, Any], lines: List[Any], refund_id: str,
                       owner: Optional[str] = None,
                       slot_keys: Optional[List[str]] = None) -> Optional[_Held]:
    """Book each restock line on its order line through the counter return
    door's own atomic claim (returns._claim_returnable_qty, with this
    refund's mark, within the refund's own units on the line: all its lines
    there, restock or not). ONE claim per order line, for all its restock
    units: a refund may list a line twice (a partly fulfilled line refunded
    in full: its "cancel" and its "return"). All or nothing: None when a
    line has no returnable unit left or this refund's mark has no room for
    them (another door just restocked them); a claim that cannot be written
    raises. Either way the claims already taken are released. `slot_keys`
    (one per unit, in plan order): each line's booking names the slots of its
    pieces (booking_token), taken per product in that order."""
    from ..routers.returns import _claim_returnable_qty, _order_line_index, _resolve_original_line

    idx = _order_line_index(order)
    want: Dict[int, List[Any]] = {}
    for line in lines:
        orig = _resolve_original_line(line, idx)
        if orig is not None:
            row = want.setdefault(id(orig), [orig, 0.0, 0.0, ""])
            row[2] += float(line.return_qty)
            if line.restock:
                row[1] += float(line.return_qty)
                row[3] = str(line.product_id or "")
    queue: Dict[str, List[str]] = {}
    if slot_keys:
        from ..routers.returns import restock_engine

        units_plan = restock_engine.plan_restock([ln.model_dump() for ln in lines]).get("units", [])
        for unit, key in zip(units_plan, slot_keys):
            queue.setdefault(str(unit.get("product_id") or ""), []).append(key)
    held: _Held = []
    try:
        for orig, qty, units, pid in want.values():
            if qty <= 0:
                continue
            slots = [queue[pid].pop(0) for _ in range(int(qty)) if queue.get(pid)]
            token = booking_token(owner, orig, qty, refund_id, slots) if owner else uuid.uuid4().hex
            if not _claim_returnable_qty(order.get("order_id"), orig, qty, refund_id, units, token,
                                         free_slots=slots):
                _release_unlanded(order, held, {}, refund_id)
                if slots and _slot_named_meanwhile(order, refund_id, slots):
                    raise SlotConflict(refund_id)
                return None
            held.append((orig, qty, pid, token))
    except Exception:
        _release_unlanded(order, held, {}, refund_id)
        raise
    return held


def _names_its_slots(row: Tuple[Dict[str, Any], float, str, str]) -> bool:
    """A held booking whose token names its run and one slot per unit (a
    booking_token on a stock store with slots): its slots, not a count, say
    whether its pieces landed."""
    got = parse_booking_token(row[3])
    return got is not None and bool(got[4]) and len(got[4]) == int(row[1])


def _slot_named_meanwhile(order: Dict[str, Any], refund_id: str, slots: List[str]) -> bool:
    """A booking refused: was it because another run's booking of this
    refund now names one of these slots (plan again), not because the line
    has no room (another door booked it)? RAISES when unreadable."""
    return bool(set(slots) & _slots_named(_with_fresh_lines(order), refund_id))


def _release_unlanded(order: Dict[str, Any], held: _Held, result: Dict[str, Any], refund_id: str) -> float:
    """Un-book what did not land, by the restock's own per-product count of
    units it reactivated or minted: the line's returned_qty and the refund's
    mark drop by the units that did not land, so a landed unit is never
    restocked twice and a missing one is a restock not applied that the next
    door (the retry, Goods back) puts back. Each release goes by its claim's
    token (returns._release_qty): once, read back on an error. Returns the
    units it took off the lines (an errored release counts: unknown is not
    "nothing"); a booking already taken back by its token counts nothing."""
    from ..routers.returns import _release_qty

    landed: Dict[str, float] = {}
    for row in (result or {}).get("restocked") or []:
        if isinstance(row, dict):
            pid = str(row.get("product_id") or "")
            landed[pid] = landed.get(pid, 0.0) + _f(row.get("reactivated")) + _f(row.get("minted"))
    taken = 0.0
    for orig, qty, pid, token in held:
        keep = min(qty, landed.get(pid, 0.0))
        landed[pid] = landed.get(pid, 0.0) - keep
        if keep < qty and _release_qty(order.get("order_id"), orig, qty - keep, refund_id, token) is not False:
            taken += qty - keep
    return taken


def _stock_in_task(order: Dict[str, Any], lines: List[Any], held: _Held, refund_id: str,
                   processing_store_id: Optional[str], owner: Optional[str] = None) -> Dict[str, Any]:
    """A historical order's booked units (raise_stock_in_task): ONE task per
    booking -- the booking is taken once, so a second door books and raises
    nothing. A task whose save is not confirmed (the insert failed, or its
    reply was lost and the read-back failed too) leaves the booking ON the
    line and the restock open: the next run of any door finds the booking
    and finds its task under this run's ref, or raises it under this run's
    fixed id (settle_bookings) -- one task per frame. Taking the booking back
    here let the next run book the same frame under its own run and raise a
    SECOND task beside one that had landed (lost reply) or that a concurrent
    run had just raised for this booking."""
    out = raise_stock_in_task(
        order, sum(row[1] for row in held),
        {str(ln.sku or ln.product_id) for ln in lines if ln.restock},
        f"Shopify refund {refund_id}", stock_in_ref(refund_id, owner),
        processing_store_id, refund_id=refund_id,
        # A run that settles this booking raises the same task (settle_bookings).
        task_id=stock_in_task_id(refund_id, owner) if owner else None)
    if not out["applied"]:
        if not owner:
            # A booking with no run: nobody can raise its task later -- taken back.
            out["unbooked"] = _release_unlanded(order, held, {}, refund_id)
        return out
    # What this booking put on each order line's mark: Goods back stamps it on
    # its review row, so the P&L dates those units at the press (D64 b), never
    # at a note that booked nothing.
    return {**out, "booked_lines": [
        {"order_item_id": orig.get("item_id") or orig.get("id"), "product_id": orig.get("product_id"),
         "qty": qty} for orig, qty, _pid, _token in held]}


def raise_stock_in_task(order: Dict[str, Any], units: float, items: Any, source: str, task_ref: str,
                        processing_store_id: Optional[str], refund_id: Optional[str] = None,
                        return_id: Optional[str] = None, task_id: Optional[str] = None) -> Dict[str, Any]:
    """THE rule for a historical order's returned frames, on every door (the
    Shopify doors through _stock_in_task, the counter return and its retry
    through returns._restock_good_items): IMS adds no stock row (the order
    predates IMS stock, so a unit it puts back can only be a mint, and every
    phantom frame came from there). ONE task for the store manager of the
    shop the frame goes back to (the restock router's own answer) to add it
    through stock-in, and the blocked-restock task of a blip that sent a
    person to re-run it is closed. Nothing restocked, applied: there is
    nothing left for a door to retry. A task that landed with its reply lost
    (the insert raised after the commit) is read back by its own ref; not
    landed: applied False, reason stock_in_task_not_saved.

    ONCE EVER per `task_ref`: a task already under it, in ANY status, is the
    task -- a second one is never raised. The counter's ref is per return,
    and its stock step is routinely run again (D122(3): a closing stamp
    lost, a worker that stopped): raised again after the store manager had
    added the frame and completed the first task, the second task had the
    same frame added to stock twice. `task_id`: a fixed id for that task, so
    two workers raising it at one moment leave one row (the database refuses
    the copy). A ref that cannot be read raises nothing: not saved."""
    from ..routers import returns as _r

    out: Dict[str, Any] = {"applied": True, "restocked": [], "restock_stock_ids": [],
                           "restock_store_id": None, "restock_store_ids": []}
    if units <= 0:
        return out
    shop = _r._resolve_restock_store(order.get("store_id"), order.get("order_id"),
                                     processing_store_id, order=order)["store_id"]
    ref = order.get("order_number") or order.get("order_id")
    task = tasks = None
    try:
        from ..dependencies import get_task_repository, get_user_repository
        from .task_triggers import create_system_task

        tasks = get_task_repository()
        users = get_user_repository()
        managers = (users.find_managers(shop) or []) if users is not None and shop else []
        task = task_on(tasks, task_ref) or create_system_task(
            tasks,
            title=f"Order {ref}: add {units:g} returned frame(s) through stock-in",
            description=(
                f"{source} on order {ref} is booked: {units:g} unit(s) "
                f"({', '.join(sorted(items))}) came back. This order was imported from "
                "Shopify's order history, from before IMS kept its stock, so IMS holds no "
                "stock row for these frames and does not add one itself. Do this: add each "
                f"frame that is physically at {shop or 'your shop'} through stock-in "
                "(Inventory > Opening Stock)."
            ),
            priority="P1",
            category="Inventory",
            store_id=shop,
            dedupe_ref=task_ref,
            assigned_to=(managers[0].get("user_id") if managers else None),
            extra={"task_type": "historical_stock_in", "order_id": order.get("order_id"),
                   "link": "/inventory/opening-stock",
                   "payload": {"refund_id": refund_id, "return_id": return_id,
                               "order_id": order.get("order_id")}},
            task_id=task_id,
        )
        # A read-back that also fails answers not saved: nothing is booked on it.
        task = task or task_on(tasks, task_ref)
    except Exception:  # noqa: BLE001
        logger.warning("[SHOPIFY_REFUND] stock-in task failed for %s", source, exc_info=True)
    if not task:
        return {**out, "applied": False, "reason": "stock_in_task_not_saved"}
    _close_blocked_task(tasks, refund_id, return_id)
    return {**out, "stock_in_task": task.get("task_id"), "stock_in_store_id": shop,
            # Found already done or cancelled: the answer never reads as a new task.
            "stock_in_task_closed": str(task.get("status") or "").upper() in ("COMPLETED", "CANCELLED")}


def _booked_for(order: Dict[str, Any], refund_id: str) -> bool:
    """True when some line of `order` carries a booking of `refund_id`'s
    restock (_hold_returned_qty's mark)."""
    return any(_f((it.get("restocked_refunds") or {}).get(refund_id)) > 0
               for it in order.get("items") or [] if isinstance(it, dict))


def _bookings_all_tasked(order: Dict[str, Any], refund_id: str) -> bool:
    """True when every booking of `refund_id` on the order's lines (read
    again) has its stock-in task (stock_in_ref of its run): nothing is left
    for a later press to settle. Unreadable: False (the row stays pressable)."""
    try:
        runs = {got[0] for _it, _t, got in _refund_tokens(_with_fresh_lines(order), refund_id)}
        return all(task_on(_task_repo(), stock_in_ref(refund_id, run)) is not None for run in runs)
    except Exception:  # noqa: BLE001
        logger.warning("[SHOPIFY_REFUND] bookings of refund=%s unreadable", refund_id, exc_info=True)
        return False


def _close_blocked_task(tasks: Any, refund_id: Optional[str], return_id: Optional[str] = None) -> None:
    """Close the blocked-restock task (returns._raise_restock_blocked_task) of
    this return (or this refund's): the re-run it asked for has booked the
    frames, and the stock-in task now carries them. Never raises."""
    try:
        from ..routers import returns as _r

        if not return_id:
            coll = _r._returns_coll()
            doc = coll.find_one({"shopify_refund_id": refund_id}) if coll is not None else None
            return_id = (doc or {}).get("return_id") or refund_id
        ref = f"return_restock_blocked:{return_id}"
        for t in tasks.find_many({"source_ref": ref}) or []:
            if str(t.get("status") or "").upper() in ("OPEN", "IN_PROGRESS", "ESCALATED"):
                tasks.complete_task(t["task_id"], "Re-run done: the return is booked and a "
                                    "stock-in task asks the store manager to add the frame(s).")
    except Exception:  # noqa: BLE001
        logger.warning("[SHOPIFY_REFUND] blocked task not closed for refund=%s return=%s",
                       refund_id, return_id, exc_info=True)


def _take_over_goods_back(coll: Any, review_id: Any, user_id: Optional[str]) -> str:
    """A press of Goods back on a row an earlier press claimed. That press
    put the goods back ("duplicate"), is still running ("in_progress"), or
    STOPPED part way -- it died or stalled after its claim, maybe after its
    booking, before its stamp: no goods_restock and a claim older than a
    stock step runs (returns._STOCK_CLAIM_STALE_SECONDS). That one is taken
    over ("taken") and run again: its booking with no unit behind it is
    settled and its piece placed on the slot it chose (restock_refund), its
    landed pieces credited ("taken:<its new mark>"). Before (D122(3)): the
    row answered "already put back" for ever with the unit SOLD."""
    from ..routers.returns import _STOCK_CLAIM_STALE_SECONDS, _step_stale

    try:
        row = coll.find_one({"review_id": review_id}) or {}
        at = row.get("goods_back_at")
        if row.get("goods_restock") or not at:
            return "duplicate"
        if not _step_stale(at, _STOCK_CLAIM_STALE_SECONDS):
            return "in_progress"
        mine = datetime.now(timezone.utc).isoformat()
        took = coll.update_one(
            {"review_id": review_id, "goods_back_at": at, "goods_restock": None},
            {"$set": {"goods_back_at": mine, "goods_back_by": user_id}})
    except Exception:  # noqa: BLE001
        logger.warning("[SHOPIFY_REFUND] goods-back takeover failed for review=%s", review_id, exc_info=True)
        return "in_progress"
    return f"taken:{mine}" if getattr(took, "modified_count", 0) else "in_progress"


def finish_stopped_goods_back(db) -> int:
    """D122(3), the hourly sweep: every Goods back press that STOPPED part
    way (_take_over_goods_back) on a row nobody presses again is run again
    here, as the system. Returns how many it ran."""
    from ..routers.returns import _STOCK_CLAIM_STALE_SECONDS, _step_stale

    try:
        coll = db.get_collection(_REVIEW_COLLECTION)
        rows = list(coll.find({"goods_back_at": {"$ne": None}, "goods_restock": None}))
    except Exception:  # noqa: BLE001
        logger.error("[SHOPIFY_REFUND] stopped Goods back presses unreadable", exc_info=True)
        return 0
    ran = 0
    for row in rows:
        if _step_stale(row.get("goods_back_at"), _STOCK_CLAIM_STALE_SECONDS):
            ran += 1
            out = goods_back(db, row, user_id="system:returns-sweep")
            logger.info("[SHOPIFY_REFUND] sweep ran the stopped Goods back of review=%s: %s",
                        row.get("review_id"), out.get("status"))
    return ran


def goods_back(db, review: Dict[str, Any], *, user_id: Optional[str]) -> Dict[str, Any]:
    """A person says the goods of this Shopify refund physically came back:
    put its units back in stock. This is the goods leg of a refund whose goods
    were out -- a DELIVERED order Shopify cancels or refunds stays DELIVERED
    (owner ruling 2026-09-28), and a line whose goods the customer holds
    restocks nothing at the confirm. The money
    is the confirm's, never this door's; the counter return door would refund
    it a second time.

    Every line is asked to restock, capped like every restock
    (_cap_restock_to_returnable) and restocked the one way every door does
    (_restock_booked): no unit a counter return already took back, no line
    this refund's confirm, AUTO post or retry already restocked -- so a second
    press, or a press before or after the confirm, never mints a phantom. The
    units it puts back are booked returned on their
    order lines, so the counter return door cannot take them back again. ONE
    press per row, claimed on the row (goods_back_at); a restock that did not
    land releases both claims so it can be pressed again. A historical order's
    goods are booked and handed to stock-in by a task (_stock_in_task). NEVER
    raises. Returns {"status": "restocked" | "stock_in" | "duplicate" |
    "not_restocked", ...}."""
    review_id = review.get("review_id")
    refund_id = _norm(review.get("shopify_refund_id"))
    pressed_at = datetime.now(timezone.utc).isoformat()
    try:
        coll = db.get_collection(_REVIEW_COLLECTION)
        # This press's own mark: its closing stamp lands only while the row
        # is still its own (a press taken over never stamps its taker's row).
        my_at = datetime.now(timezone.utc).isoformat()
        claim = coll.update_one(
            {"review_id": review_id, "goods_back_at": None},
            {"$set": {"goods_back_at": my_at, "goods_back_by": user_id}},
        )
    except Exception:  # noqa: BLE001
        logger.warning("[SHOPIFY_REFUND] goods-back claim failed for review=%s", review_id,
                       exc_info=True)
        return {"status": "not_restocked", "review_id": review_id, "reason": "claim_failed"}
    if not getattr(claim, "modified_count", 0):
        taken = _take_over_goods_back(coll, review_id, user_id)
        if not taken.startswith("taken:"):
            return {"status": taken, "review_id": review_id}
        my_at = taken.split(":", 1)[1]

    result: Dict[str, Any] = {"applied": False}
    reason = "order_unreadable"
    order: Dict[str, Any] = {k: review.get(k) for k in ("order_id", "store_id", "shopify_order_id")}
    try:
        if _merge_fulfilment_context(order):
            lines = [
                line.model_copy(update={"restock": True})
                for line in _return_lines_from_proposed(review.get("proposed_restock") or [])
            ]
            from ..routers.returns import _restock_good_items

            reason = "not_routed"
            return_id = review.get("return_id") or refund_id
            booked = restock_refund(order, lines, refund_id, return_id, lambda ls, keys: _restock_good_items(
                ls,
                order.get("store_id"),
                return_id,
                order_id=order.get("order_id"),
                user_id=user_id,
                processing_store_id=None,
                order=order,
                slot_keys=keys,
            ))
            if booked is None:
                reason = "already_returned"
            else:
                result = booked
    except StockUnreadable:
        reason = "stock_unreadable"
    except ReturnSlotIndexMissing:
        reason = "slot_index_missing"  # D82(2): the door answers the counter's 503
    except Exception:  # noqa: BLE001
        reason = "error"
        logger.warning("[SHOPIFY_REFUND] goods-back restock failed for review=%s", review_id,
                       exc_info=True)

    out = {
        "review_id": review_id,
        "restock_applied": bool(result.get("applied")),
        "restock_stock_ids": result.get("restock_stock_ids", []),
        "restock_store_id": result.get("restock_store_id"),
        "restock_store_ids": result.get("restock_store_ids", []),
        "stock_in_task": result.get("stock_in_task"),
        "stock_in_store_id": result.get("stock_in_store_id"),
        # A historical order's units this press booked, per order line.
        "booked_lines": result.get("booked_lines") or [],
    }
    # Landed: record it. Not all landed: release the press so it can be
    # pressed again (the caps make a re-press safe even after a partial
    # restock). Every unit that did land is recorded, a partial press's too,
    # with when it landed (goods_landed): the P&L gives each landed piece's
    # cost back once from it.
    stamp: Dict[str, Any] = {"$set": {"goods_restock": out} if out["restock_applied"]
                             else {"goods_back_at": None, "goods_back_by": None}}
    landed = [sid for sid in out["restock_stock_ids"] if sid]
    if landed:
        stamp["$push"] = {"goods_landed": {"$each": [{"stock_id": sid, "at": pressed_at} for sid in landed]}}
    try:
        # Matched on this press's own mark: a press that stalled and was taken
        # over (_take_over_goods_back) never releases or overwrites its
        # taker's row -- that let a third press run beside the taker. (A
        # unit it landed meanwhile still gives its cost back once: the P&L
        # also reads the unit's own restock audit row.)
        res = coll.update_one({"review_id": review_id, "goods_back_at": my_at}, stamp)
        if not getattr(res, "matched_count", 0) and out["restock_applied"] and order.get("historical"):
            # F-1397-P (D140): a historical press taken over while alive. Its
            # booking and task are real (or it found them made: booked_lines
            # []), and no unit or audit row dates them -- so this press is
            # recorded whichever way its taker went. A released, unstamped row
            # takes it as its stamp; a row another press holds (its taker
            # still running, which may yet release) keeps it in goods_booked,
            # never in that press's stamp. The P&L reads both, capped at the
            # line's mark: the cost comes back once, never zero.
            # Only while every booking of the refund has its stock-in task: a
            # booking another press left with no task keeps the row released,
            # so the next press raises that task (settle_bookings, D129(1)).
            late = coll.update_one({"review_id": review_id, "goods_back_at": None, "goods_restock": None},
                                   {"$set": {"goods_restock": out, "goods_back_at": my_at, "goods_back_by": user_id}}
                                   ) if _bookings_all_tasked(order, refund_id) else None
            if not getattr(late, "matched_count", 0):
                coll.update_one({"review_id": review_id}, {"$push": {"goods_booked": {
                    "at": my_at, "by": user_id, "booked_lines": out["booked_lines"]}}})
    except Exception:  # noqa: BLE001
        logger.warning("[SHOPIFY_REFUND] goods-back stamp failed for review=%s", review_id,
                       exc_info=True)
    # A historical order's frame is booked, never put back in stock: by this
    # press (its task) or by the door that booked it first (that door's task,
    # its booking on the line). A refund confirmed before the marks has no
    # booking: its restock put the frame back, and no task exists to name.
    if out["stock_in_task"] or (out["restock_applied"] and order.get("historical")
                                and _booked_for(order, refund_id)):
        return {"status": "stock_in", **out}
    if out["restock_applied"]:
        return {"status": "restocked", **out}
    return {"status": "not_restocked", "reason": result.get("reason") or reason, **out}
