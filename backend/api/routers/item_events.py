"""
IMS 2.0 - E3 Item-event ledger router (prefix /api/v1/items)
============================================================

Read + write endpoints over the append-only `item_events` ledger
(`api/services/item_events.py`):

  * GET  /items/{stock_id}/events     -- one unit's full history (event_seq order)
  * GET  /items/events                -- filtered store-scoped feed
  * POST /items/{stock_id}/quarantine -- AVAILABLE -> QUARANTINED (ledger event)
  * POST /items/{stock_id}/quarantine/release -- QUARANTINED -> AVAILABLE|DAMAGED|RTV
  * POST /items/{stock_id}/serial-bind -- bind a serial; reconciles serial_numbers
  * POST /items/{stock_id}/sell        -- concurrency-safe SELL (feature-flagged)
  * GET  /items/base-bank              -- resolved Base-Bank targets (E2 hierarchy)
  * POST /items/base-bank              -- upsert a Base-Bank target
  * GET  /items/replenishment          -- [{cell_key, base_bank, in_hand, required}]

Append-only by policy: there is NO PUT/DELETE on a ledger row. Every write goes
through `item_events.record_event` (single-document CAS + one ledger insert +
one AuditRepository.create row for material events) -- never a direct mutation.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from .auth import get_current_user, require_roles
from ..dependencies import (
    NO_SHOP_DETAIL,
    can_access_store_scoped,
    get_audit_repository,  # noqa: F401  (kept for monkeypatch parity in tests)
    get_stock_repository,
    is_no_shop_scope,
    resolve_store_scope,
    validate_store_access,
)
from ..services import item_events as ie
from ..services import power_grid

logger = logging.getLogger(__name__)
router = APIRouter()

# Inventory-write roles (mirror inventory._INVENTORY_ROLES). SUPERADMIN auto-passes.
_INVENTORY_ROLES = (
    "ADMIN",
    "AREA_MANAGER",
    "STORE_MANAGER",
    "CATALOG_MANAGER",
    "WORKSHOP_STAFF",
)
# Write-off (DAMAGE / RTV) is a manager-ladder decision.
_STOCK_MANAGER_ROLES = ("ADMIN", "AREA_MANAGER", "STORE_MANAGER")
# Base-Bank target writers (store-scoped).
_BASE_BANK_ROLES = ("ADMIN", "AREA_MANAGER", "STORE_MANAGER")

_GRIDS = {"READERS", "CL_POWER", "CL_COLOUR", "PLANOGRAM"}
_RELEASE_DISPOSITIONS = {"RESTOCK", "DAMAGE", "RTV"}


def _get_db():
    """Raw MongoDB database (collections without a dedicated repository)."""
    try:
        from ..dependencies import get_db

        conn = get_db()
        if conn is not None and conn.is_connected:
            return conn.db
    except Exception:  # noqa: BLE001
        pass
    return None


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class QuarantineInRequest(BaseModel):
    reason: str = Field(..., min_length=1, max_length=80)
    notes: Optional[str] = Field(default=None, max_length=200)


class QuarantineReleaseRequest(BaseModel):
    disposition: str = Field(..., description="RESTOCK | DAMAGE | RTV")
    notes: Optional[str] = Field(default=None, max_length=200)


class SerialBindRequest(BaseModel):
    serial: str = Field(..., min_length=1, max_length=120)


class SellRequest(BaseModel):
    order_id: Optional[str] = None


class BaseBankUpsert(BaseModel):
    store_id: str = Field(..., min_length=1)
    grid: str = Field(..., description="READERS | CL_POWER | CL_COLOUR | PLANOGRAM")
    cell_key: str = Field(..., min_length=1)
    base_bank: int = Field(..., ge=0, le=100000)
    product_line_id: Optional[str] = None
    display_size: Optional[int] = Field(default=None, ge=0, le=100000)


def _require_unit(stock_id: str, current_user: dict):
    """Fetch a unit + IDOR-hide it cross-store (same 404 contract as inventory)."""
    stock_repo = get_stock_repository()
    if stock_repo is None:
        raise HTTPException(status_code=503, detail="Stock repository unavailable")
    unit = stock_repo.find_by_id(stock_id)
    if unit is None:
        raise HTTPException(status_code=404, detail="Stock unit not found")
    if not can_access_store_scoped(unit.get("store_id"), current_user):
        raise HTTPException(status_code=404, detail="Stock unit not found")
    return stock_repo, unit


# ---------------------------------------------------------------------------
# Ledger reads
# ---------------------------------------------------------------------------


@router.get("/{stock_id}/events")
async def get_unit_events(
    stock_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Full event ledger for one unit, ascending by event_seq. Store-scoped."""
    db = _get_db()
    if db is None:
        return {"items": [], "total": 0}
    _require_unit(stock_id, current_user)
    rows = ie.unit_history(db, stock_id)
    return {"items": rows, "total": len(rows)}


@router.get("/events")
async def list_events(
    store_id: Optional[str] = Query(None),
    type: Optional[str] = Query(None),
    limit: int = Query(200, ge=1, le=1000),
    current_user: dict = Depends(get_current_user),
):
    """Filtered store-scoped ledger feed (most recent first)."""
    db = _get_db()
    if db is None:
        return {"items": [], "total": 0}
    scoped_store = resolve_store_scope(store_id, current_user)
    match: dict = {}
    if scoped_store:
        match["store_id"] = scoped_store
    if type:
        match["event_type"] = type
    try:
        rows = list(
            db.get_collection("item_events").find(match).sort("event_seq", -1).limit(limit)
        )
    except Exception:  # noqa: BLE001
        return {"items": [], "total": 0}
    for r in rows:
        r.pop("_id", None)
    return {"items": rows, "total": len(rows)}


# ---------------------------------------------------------------------------
# Quarantine (ledger-recorded)
# ---------------------------------------------------------------------------


@router.post("/{stock_id}/quarantine")
async def quarantine_in(
    stock_id: str,
    req: QuarantineInRequest,
    current_user: dict = Depends(require_roles(*_STOCK_MANAGER_ROLES)),
):
    """AVAILABLE -> QUARANTINED, recorded as a ledger event (+ audit row). The
    quarantined unit drops out of every on-hand / sellable rollup immediately."""
    db = _get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    _require_unit(stock_id, current_user)
    from .inventory.quarantine import tail_claim

    with tail_claim(db, stock_id) as held:
        # Read again under the claim: what a press before it left is what counts.
        return await _quarantine_in_press(db, _require_unit(stock_id, current_user)[1], req, current_user, held)


async def _quarantine_in_press(db, unit: dict, req: QuarantineInRequest, current_user: dict, held=None):
    """quarantine_in's press, under the inventory door's tail_claim (one
    press at a time on a piece, either door). `held`: that claim's token."""
    stock_id = unit.get("stock_id")
    frm = ie.canonical_state(unit.get("status"))
    if frm is None:
        raise HTTPException(status_code=409, detail={"code": "unknown_state"})
    from ..services.writeoff_itc import finish_undo, undo_unfinished

    if undo_unfinished(db, unit):
        # Pressed again after a damaged piece's move saved but its tail did
        # not: the one tail both doors share finishes it (idempotent).
        from .inventory.quarantine import finish_quarantine

        await finish_quarantine(db, unit, current_user, reason=(req.reason or "").strip().upper(),
                                notes=req.notes, held=held)
        return {"event": None, "message": "Damage write-off taken back"}
    ok, ev = ie.record_event_atomic(
        db,
        event_type=ie.ItemEventType.QUARANTINE_IN,
        actor_id=current_user.get("user_id"),
        stock_id=stock_id,
        from_state=frm,
        to_state=ie.StockState.QUARANTINED,
        store_id=unit.get("store_id"),
        product_id=unit.get("product_id"),
        source_type="MANUAL",
        payload={"quarantine_reason": (req.reason or "").strip().upper(),
                 "notes": (req.notes or "")[:200]},
    )
    if not ok:
        raise HTTPException(
            status_code=409,
            detail={"code": "illegal_transition",
                    "message": f"A unit in {frm.value} cannot be quarantined."},
        )
    _clear_stale_claim_link(db, unit)
    if frm == ie.StockState.DAMAGED:
        # Back from its write-off, as on the inventory door: its GST
        # reversal and its D162 loss row are taken back (written off again
        # later, both are booked again -- one piece, one loss). A failure
        # names the press that finishes it.
        from .inventory.quarantine import still_held

        still_held(db, stock_id, held)
        finish_undo(db, unit)
    return {"event": ev, "message": "Stock unit quarantined"}


@router.post("/{stock_id}/quarantine/release")
async def quarantine_release(
    stock_id: str,
    req: QuarantineReleaseRequest,
    current_user: dict = Depends(require_roles(*_STOCK_MANAGER_ROLES)),
):
    """QUARANTINED -> AVAILABLE (RESTOCK) | DAMAGED (DAMAGE) | RTV (RTV).

    DAMAGE is a write-off: ADMIN / SUPERADMIN only. RTV (supplier return) and
    RESTOCK stay with the manager ladder. RESTOCK returns the unit to sellable
    on-hand; the other two do NOT."""
    db = _get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    _require_unit(stock_id, current_user)
    from .inventory.quarantine import tail_claim

    # Never inside a Quarantine press's tail (its undo would take back the
    # write-off this release books): the same claim, unit re-read under it.
    with tail_claim(db, stock_id):
        return _release_press(db, _require_unit(stock_id, current_user)[1], req, current_user)


def _release_press(db, unit: dict, req: QuarantineReleaseRequest, current_user: dict):
    """quarantine_release's press, under the Quarantine doors' tail_claim."""
    stock_id = unit.get("stock_id")
    # A piece rejected at receiving or on an open supplier return is held by
    # that return -- the ONE check every release door asks.
    from ..services.quarantine_hold import release_refusal

    held = release_refusal(db, unit)
    if held:
        raise HTTPException(status_code=409, detail=held)
    disp = (req.disposition or "").strip().upper()
    if disp not in _RELEASE_DISPOSITIONS:
        raise HTTPException(status_code=422,
                            detail=f"disposition must be one of {sorted(_RELEASE_DISPOSITIONS)}")
    if disp == "DAMAGE":
        # DAMAGE takes the piece off the books as a loss: a write-off, which
        # is ADMIN / SUPERADMIN only at every value (owner ruling 2026-08-25).
        # RESTOCK and RTV (back to the supplier, who credits it) stay with the
        # manager ladder.
        from .inventory._shared import refuse_write_off_unless_admin

        refuse_write_off_unless_admin(current_user, "write off a damaged piece")
        if ie.canonical_state(unit.get("status")) == ie.StockState.DAMAGED:
            # Already written off (a write-off from before the reversal was
            # recorded first): finish its GST reversal -- once per piece --
            # dated when the piece was damaged, and stop.
            out = {"message": "Already written off as damaged",
                   "itc_reversed": _reverse_damaged(db, unit, current_user,
                                                    when=_damaged_at(db, stock_id))}
            # Pressing again also books a loss line a failed first press
            # missed -- once per damage, on the day it was damaged.
            _finish_damage(db, stock_id, current_user)
            return out
    from ..services import writeoff_itc

    reversal_first = had_row = None
    if disp == "DAMAGE":
        # Section 17(5)(h): the reversal is written BEFORE the move, keyed by
        # the unit, so a crash between the two never loses it; a move that
        # loses its race drops the row it wrote (a piece left quarantined
        # with a row is cleared by its restock / supplier return below).
        had_row = db.get_collection(writeoff_itc.COLLECTION).find_one({"_id": str(unit.get("stock_id"))})
        reversal_first = _reverse_damaged(db, unit, current_user, when=datetime.utcnow())
    target = {
        "RESTOCK": ie.StockState.AVAILABLE,
        "DAMAGE": ie.StockState.DAMAGED,
        "RTV": ie.StockState.RTV,
    }[disp]
    stamp = unit.get("last_event_seq")  # the ledger stamp this press read under its claim
    ok, ev = ie.record_event_atomic(
        db,
        event_type=ie.ItemEventType.QUARANTINE_OUT,
        actor_id=current_user.get("user_id"),
        stock_id=stock_id,
        from_state=ie.StockState.QUARANTINED,
        to_state=target,
        store_id=unit.get("store_id"),
        product_id=unit.get("product_id"),
        source_type="MANUAL",
        payload={"disposition": disp, "notes": (req.notes or "")[:200]},
    )
    if not ok:
        now = db.get_collection("stock_units").find_one(
            {"stock_id": unit.get("stock_id")}, {"status": 1, "last_event_seq": 1}) or {}
        state, seq = ie.canonical_state(now.get("status")), now.get("last_event_seq")
        damaged = state == ie.StockState.DAMAGED
        # A move whose status write saved and only its acknowledgement was
        # lost (the piece now in `target` under a ledger stamp newer than the
        # one this press read under its claim) -- or, a RESTOCK / RTV pressed
        # again, such a move whose row never saved (_left_unrecorded) -- is a
        # release like any other: its tail below restores its ledger row once
        # (the row a set-aside piece's sale cost comes back on) and finishes.
        if not (state == target and seq is not None and (
                seq != stamp or (disp != "DAMAGE" and _left_unrecorded(db, stock_id, seq)))):
            # Drop only a row this request wrote for a move that never
            # happened: a concurrent DAMAGE that won the move owns the same row.
            if disp == "DAMAGE" and not had_row and not damaged:
                writeoff_itc.forget(db, unit)
            raise HTTPException(
                status_code=409,
                detail={"code": "not_quarantined",
                        "message": "Unit is not quarantined (or the disposition is illegal)."},
            )
    _clear_stale_claim_link(db, unit)
    out = {"event": ev, "message": f"Quarantine released ({disp})"}
    if disp == "DAMAGE":
        out["itc_reversed"] = reversal_first
        # The row the loss is booked against: the move's own, or the one
        # restored for it when it never saved.
        out["event"] = _finish_damage(db, stock_id, current_user) or ev
    else:
        if not writeoff_itc.undo_twice(db, unit):  # run twice, as every door that takes one back
            stop = _undo_stop(db, unit, disp)
            if stop:
                raise HTTPException(status_code=500, detail=stop)
        out["event"] = _finish_release(db, stock_id, target, disp, current_user) or ev
    return out


def _undo_stop(db, unit: dict, disp: str) -> Optional[str]:
    """The stop for a RESTOCK / RTV whose write-off undo failed both runs,
    read off what is stored as the lift's is: None when no damage write-off
    stands (undo_unfinished: nothing to take back, so the release finishes);
    "Press <disp> again" when the move's row has not saved yet
    (_left_unrecorded: the re-press re-runs the undo and restores the row);
    else the Accountant check (the row saved: a re-press is a 409)."""
    from ..services.writeoff_itc import undo_unfinished

    sid = unit.get("stock_id")
    try:
        had = undo_unfinished(db, {**unit, "status": ie.StockState.QUARANTINED.value})
    except Exception:  # noqa: BLE001
        had = True  # unreadable: never a silent 200
    if not had:
        return None
    try:
        seq = (db.get_collection("stock_units").find_one({"stock_id": sid}, {"last_event_seq": 1})
               or {}).get("last_event_seq")
        again = seq is not None and _left_unrecorded(db, sid, seq)
    except Exception:  # noqa: BLE001
        again = False
    if again:
        return (f"Released ({disp}), but its damage write-off was not taken back and its "
                f"stock-history row did not save. Press {disp.title()} again to finish it.")
    return (f"Released ({disp}), but part of its damage write-off was not taken back. "
            "Ask the Accountant to check its GST write-off.")


def _left_unrecorded(db, stock_id, seq) -> bool:
    """The piece left quarantine without its ledger row: its stamp has no
    row (neither its own nor one _restore_move_row restored for it, keyed
    by the stamp) and the ledger still ends in QUARANTINED. Read off what
    is stored."""
    rows = list(db.get_collection("item_events").find({"stock_id": stock_id}))
    restored = {f"{d.lower()}-seq:{seq}" for d in _RELEASE_DISPOSITIONS}
    if any(r.get("event_seq") == seq or r.get("source_id") in restored for r in rows):
        return False
    last = max(rows, key=lambda r: r.get("event_seq") or 0, default=None)
    return bool(last) and last.get("to_state") == ie.StockState.QUARANTINED.value


def _finish_release(db, stock_id, target, disp, current_user) -> Optional[dict]:
    """A RESTOCK / RTV's ledger row, restored once when it never saved
    (_restore_move_row): a failure is a 500 that names the press that
    finishes it, never a silent 200 with the piece's history short."""
    unit = db.get_collection("stock_units").find_one({"stock_id": stock_id}) or {}
    if ie.canonical_state(unit.get("status")) != target:
        return None  # moved on since: the next move's row is not this one's
    try:
        return _restore_move_row(db, unit, target, disp, current_user.get("user_id"))
    except Exception:  # noqa: BLE001
        logger.error("[QUARANTINE] %s released (%s), ledger row not saved", stock_id, disp, exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"Released ({disp}), but its stock-history row did not save. "
                   f"Press {disp.title()} again to finish it.",
        )


def _finish_damage(db, stock_id, current_user) -> Optional[dict]:
    """_book_damage_loss for a DAMAGE press, first or again: a failure is a
    500 that names the press that finishes it, never a silent 200."""
    try:
        return _book_damage_loss(db, stock_id, current_user)
    except Exception:  # noqa: BLE001
        logger.error("[QUARANTINE] %s written off as damaged, loss line not saved", stock_id,
                     exc_info=True)
        raise HTTPException(
            status_code=500,
            detail="Written off as damaged, but its stock-loss line did not save. "
                   "Press Damage again to finish it.",
        )


def _reverse_damaged(db, unit, current_user, *, when) -> dict:
    """Section 17(5)(h): the input credit claimed on a piece written off as
    damaged is reversed in GSTR-3B (services/writeoff_itc). Admin-only door,
    so the figure is the admin's to see."""
    from ..services.writeoff_itc import record_writeoff

    return record_writeoff(
        db, [unit], source_type="QUARANTINE_DAMAGE", source_id=str(unit.get("stock_id")),
        when=when, actor_id=current_user.get("user_id", ""),
    )


def _restore_move_row(db, unit: dict, to_state, disp: str, presser, *, actor=None, fallback_at=None) -> Optional[dict]:
    """The ledger row of the move out of quarantine that last stamped the
    unit. The ledger door stamps last_event_seq (and last_event_at) in the
    SAME write as the status and inserts the row after it (services/
    item_events.record_event: a failed insert is only logged, and a status
    write whose acknowledgement is lost answers None), so a stamp with no
    row is a move whose row never saved. That row is restored here ONCE,
    keyed by the stamp (a further press finds it), dated when the move
    happened -- its last_event_at, else `fallback_at`, else now -- and
    attributed to `actor`, else this press's admin; a restore that cannot
    be written raises. None: no stamp."""
    sid, seq = unit.get("stock_id"), unit.get("last_event_seq")
    if seq is None:
        return None
    events = db.get_collection("item_events")
    row = events.find_one({"stock_id": sid, "event_seq": seq}, {"_id": 0})
    if row:
        return row
    import datetime as _dt  # the class itself: a test clock may stand in for this module's name

    key = f"{disp.lower()}-seq:{seq}"
    at = unit.get("last_event_at") or fallback_at
    at = at if isinstance(at, _dt.datetime) else None
    if at is not None and at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)  # stored naive UTC; the ledger's `at` is aware
    if not ie.record_once(
        db,
        event_type=ie.ItemEventType.QUARANTINE_OUT,
        actor_id=actor or presser,
        stock_id=sid,
        from_state=ie.StockState.QUARANTINED,
        to_state=to_state,
        store_id=unit.get("store_id"),
        product_id=unit.get("product_id"),
        source_type="MANUAL",
        source_id=key,
        payload={"disposition": disp, "recovered": True, "recovered_by": presser},
        at=at,
    ):
        raise RuntimeError(f"{sid}: the ledger row of its {disp} move could not be restored")
    return events.find_one({"stock_id": sid, "event_type": ie.ItemEventType.QUARANTINE_OUT.value,
                            "source_id": key}, {"_id": 0})


def _damage_event(db, unit: dict, current_user) -> Optional[dict]:
    """The ledger row of a DAMAGED piece's damage, read off what is stored:
    a stamp with no row is restored once (_restore_move_row; nothing else
    writes DAMAGED), dated when the move happened, else -- a unit stamped
    before the stamp carried its instant -- by the piece's GST reversal row
    (written just ahead of the move by the admin who pressed DAMAGE, and
    attributed to that admin). A piece damaged before the ledger carries no
    stamp, or one whose row exists: the latest damage row on record, if
    any, as before."""
    from ..services.writeoff_itc import COLLECTION

    sid = unit.get("stock_id")
    reversal = db.get_collection(COLLECTION).find_one({"_id": str(sid)}) or {}
    _restore_move_row(db, unit, ie.StockState.DAMAGED, "DAMAGE", current_user.get("user_id"),
                      actor=reversal.get("recorded_by"), fallback_at=reversal.get("recorded_at"))
    rows = list(db.get_collection("item_events").find({"stock_id": sid}))
    return max((r for r in rows if r.get("to_state") == ie.StockState.DAMAGED.value),
               key=lambda e: e.get("event_seq") or 0, default=None)  # the latest damage


def _book_damage_loss(db, stock_id, current_user) -> Optional[dict]:
    """D162: a piece written off as damaged is on the Stock loss / shrinkage
    line -- at the cost it left the books at (product_cost.written_off_cost),
    on its shop, on the day of its DAMAGE event, once per DAMAGE event (a
    press again adds nothing). Booked off what is stored (_damage_event), so
    a press again finishes a damage whose move saved without its ledger row
    or its acknowledgement. Returns that event (None: nothing to book
    against). Taken back by writeoff_itc.undo_writeoff when
    the piece comes back. A row an earlier damage left open (a door moved
    the piece out of DAMAGED but its undo did not save) is taken back first,
    so one piece is never two losses. A customer-returned piece set aside
    books its row too: finance customer_return_adjustments gives its sale
    cost back on this row's day, so it is one cost in either order, and
    charges it back on the day the row is undone. Raises
    when a row cannot be written."""
    from ..services.product_cost import book_stock_loss, reverse_stock_loss, written_off_cost
    from ..utils.event_time import parse_event_utc, utc_event_iso, utc_now_iso

    unit = db.get_collection("stock_units").find_one({"stock_id": stock_id}) or {}
    if ie.canonical_state(unit.get("status")) != ie.StockState.DAMAGED:
        return None
    ev = _damage_event(db, unit, current_user)
    if not ev:
        return None  # damaged before the ledger: no dated damage to book against
    key = f"damage:{ev.get('event_id')}"
    reverse_stock_loss(db, stock_id, keep=key)
    pid = str(unit.get("product_id") or "")
    cost = written_off_cost(db, [unit]).get(pid, 0.0)
    at = parse_event_utc(ev.get("at"))
    book_stock_loss(db, key, {
        "shrinkage_id": str(uuid.uuid4()),
        "source": "QUARANTINE_DAMAGE",
        "stock_id": stock_id,
        "store_id": unit.get("store_id"),
        "product_id": pid,
        "sku": unit.get("sku"),
        "shrinkage_quantity": 1,
        "units_voided": 1,
        "units_not_voided": 0,
        "voided_stock_ids": [stock_id],
        "missing_barcodes": [unit.get("barcode")],
        "unit_cost": cost,
        "shrinkage_value": cost,
        "written_off_at": utc_event_iso(at) if at else utc_now_iso(),
        "recorded_at": utc_now_iso(),
        "recorded_by": current_user.get("user_id", ""),
    })
    return {k: v for k, v in ev.items() if k != "_id"}


def _damaged_at(db, stock_id):
    """When the piece was written off as damaged (its QUARANTINE_OUT ->
    DAMAGED event); now when the ledger has none."""
    ev = db.get_collection("item_events").find_one(
        {"stock_id": stock_id, "to_state": ie.StockState.DAMAGED.value},
        sort=[("at", -1)],
    )
    return (ev or {}).get("at") or datetime.utcnow()


def _clear_stale_claim_link(db, unit) -> None:
    """A link to a supplier-return save that died never survives a fresh
    quarantine or a release (services/quarantine_hold.stale_claim_link)."""
    from ..services.quarantine_hold import stale_claim_link

    if stale_claim_link(db, unit):
        db.get_collection("stock_units").update_one(
            {"stock_id": unit.get("stock_id"), "rtv_vendor_id": unit.get("rtv_vendor_id")},
            {"$set": {"rtv_vendor_id": None}},
        )


# ---------------------------------------------------------------------------
# Serial bind (reconciles with the EXISTING serial_numbers collection)
# ---------------------------------------------------------------------------


@router.post("/{stock_id}/serial-bind")
async def serial_bind(
    stock_id: str,
    req: SerialBindRequest,
    current_user: dict = Depends(require_roles(*_INVENTORY_ROLES)),
):
    """Bind a serial number to a stock unit.

    Reconciles with the EXISTING `serial_numbers` collection rather than forking
    a second store: sets `stock_units.serial` AND upserts the canonical
    `serial_numbers` row (so the legacy /inventory/serials tracker UI keeps
    working). 409 on a duplicate serial within the store. Records a serial.bind
    ledger event (no status change)."""
    db = _get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    stock_repo, unit = _require_unit(stock_id, current_user)
    serial = (req.serial or "").strip().upper()
    if not serial:
        raise HTTPException(status_code=422, detail="serial is required")

    store_id = unit.get("store_id")
    serials_coll = db.get_collection("serial_numbers")
    # Duplicate-serial guard within the store (the serial is the physical key).
    dup = serials_coll.find_one({"serial_number": serial, "store_id": store_id})
    if dup and dup.get("stock_id") not in (None, stock_id):
        raise HTTPException(status_code=409,
                            detail={"code": "duplicate_serial",
                                    "message": "Serial already bound in this store."})

    # 1. Project onto stock_units (single-doc write) + record the ledger event.
    ev = ie.record_event(
        db,
        event_type=ie.ItemEventType.SERIAL_BIND,
        actor_id=current_user.get("user_id"),
        stock_id=stock_id,
        store_id=store_id,
        product_id=unit.get("product_id"),
        serial=serial,
        source_type="MANUAL",
        payload={"serial": serial},
    )
    # record_event with no to_state skips the CAS; set serial directly so the
    # projection always lands even when the ledger insert is fail-soft.
    stock_repo.update(stock_id, {"serial": serial})

    # 2. Bridge the EXISTING serial_numbers collection (single-doc upsert).
    now_iso = datetime.now(timezone.utc).isoformat()
    if dup:
        serials_coll.update_one(
            {"serial_id": dup.get("serial_id")},
            {"$set": {"stock_id": stock_id, "product_id": unit.get("product_id"),
                      "updated_at": now_iso}},
        )
        serial_id = dup.get("serial_id")
    else:
        serial_id = str(uuid.uuid4())
        serials_coll.insert_one(
            {
                "serial_id": serial_id,
                "serial_number": serial,
                "product_id": unit.get("product_id"),
                "store_id": store_id,
                "status": "IN_STOCK",
                "stock_id": stock_id,
                "created_at": now_iso,
                "created_by": current_user.get("user_id", ""),
                "updated_at": now_iso,
            }
        )
    return {"event": ev, "serial": serial, "serial_id": serial_id,
            "message": "Serial bound"}


# ---------------------------------------------------------------------------
# Concurrency-safe SELL (feature-flagged OFF by default -- POS path)
# ---------------------------------------------------------------------------


def _pos_sell_enabled(store_id: Optional[str]) -> bool:
    """E2 feature flag FF_E3_POS_SELL (off by default). POS/money safety: the
    SELL event stays dark until the orchestrator flips the flag per store."""
    try:
        from ..services.policy_engine import get_policy

        scope = {"store_id": store_id} if store_id else None
        return bool(get_policy("FF_E3_POS_SELL", scope, default=False))
    except Exception:  # noqa: BLE001
        return False


@router.post("/{stock_id}/sell")
async def sell_unit(
    stock_id: str,
    req: SellRequest,
    current_user: dict = Depends(require_roles(*_INVENTORY_ROLES, "SALES_CASHIER", "SALES_STAFF")),
):
    """AVAILABLE -> SOLD via the concurrency-safe CAS. Behind FF_E3_POS_SELL
    (off by default). Two racing sells: exactly one wins (ok), the loser 409s."""
    db = _get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    _stock_repo, unit = _require_unit(stock_id, current_user)
    if not _pos_sell_enabled(unit.get("store_id")):
        raise HTTPException(status_code=403,
                            detail={"code": "feature_disabled",
                                    "message": "E3 POS sell flag is off."})
    from .inventory._shared import refuse_unless_real_order

    refuse_unless_real_order(db, req.order_id, unit, current_user)
    ok, ev = ie.record_event_atomic(
        db,
        event_type=ie.ItemEventType.SELL,
        actor_id=current_user.get("user_id"),
        stock_id=stock_id,
        from_state=ie.StockState.AVAILABLE,
        to_state=ie.StockState.SOLD,
        store_id=unit.get("store_id"),
        product_id=unit.get("product_id"),
        source_type="POS",
        source_id=req.order_id,
    )
    if not ok:
        raise HTTPException(status_code=409,
                            detail={"code": "already_sold",
                                    "message": "Unit is no longer available."})
    return {"event": ev, "message": "Unit sold"}


# ---------------------------------------------------------------------------
# Base-Bank targets + replenishment
# ---------------------------------------------------------------------------


def _resolve_target(db, store_id: str, grid: str, cell_key: str) -> Optional[dict]:
    """Resolve a Base-Bank target via the E2 STORE > ENTITY > GLOBAL hierarchy.

    A store missing entity_id drops silently to GLOBAL (E2 entity fail-safe)."""
    coll = db.get_collection("base_bank_targets")
    entity_id = None
    try:
        store = db.get_collection("stores").find_one({"store_id": store_id})
        if store:
            entity_id = store.get("entity_id")
    except Exception:  # noqa: BLE001
        entity_id = None
    # STORE first, then ENTITY (if known), then GLOBAL.
    candidates = [{"scope": "STORE", "store_id": store_id, "grid": grid, "cell_key": cell_key}]
    if entity_id:
        candidates.append({"scope": "ENTITY", "entity_id": entity_id, "grid": grid, "cell_key": cell_key})
    candidates.append({"scope": "GLOBAL", "grid": grid, "cell_key": cell_key})
    for q in candidates:
        try:
            row = coll.find_one(q)
        except Exception:  # noqa: BLE001
            row = None
        if row:
            row.pop("_id", None)
            return row
    return None


@router.post("/base-bank")
async def upsert_base_bank(
    req: BaseBankUpsert,
    current_user: dict = Depends(require_roles(*_BASE_BANK_ROLES)),
):
    """Upsert a STORE-scoped Base-Bank target. Store-scoped: a store role may
    only write its own store's targets."""
    db = _get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    store_id = validate_store_access(req.store_id, current_user)
    grid = (req.grid or "").strip().upper()
    if grid not in _GRIDS:
        raise HTTPException(status_code=422, detail=f"grid must be one of {sorted(_GRIDS)}")
    # Normalise power cell keys via the canonical grid formatter (so "+2.00" and
    # "2" snap to the same cell). Colour / planogram slot keys pass through.
    cell_key = req.cell_key.strip()
    if grid in ("READERS", "CL_POWER"):
        snapped = power_grid.format_power(cell_key)
        if snapped is not None:
            cell_key = snapped
    coll = db.get_collection("base_bank_targets")
    now = datetime.now(timezone.utc)
    key = {"scope": "STORE", "store_id": store_id, "grid": grid, "cell_key": cell_key}
    existing = coll.find_one(key)
    set_block = {
        **key,
        "entity_id": None,
        "product_line_id": req.product_line_id,
        "base_bank": int(req.base_bank),
        "display_size": req.display_size,
        "updated_by": current_user.get("user_id"),
        "updated_at": now,
    }
    if existing:
        coll.update_one({"target_id": existing.get("target_id")}, {"$set": set_block})
        target_id = existing.get("target_id")
    else:
        target_id = str(uuid.uuid4())
        coll.insert_one({"target_id": target_id, **set_block})
    return {"target_id": target_id, **set_block, "updated_at": now.isoformat()}


@router.get("/base-bank")
async def get_base_bank(
    store_id: Optional[str] = Query(None),
    grid: str = Query(...),
    current_user: dict = Depends(get_current_user),
):
    """List Base-Bank targets for a store + grid (STORE rows; resolution applied
    at replenishment time)."""
    db = _get_db()
    if db is None:
        return {"items": [], "total": 0}
    scoped_store = resolve_store_scope(store_id, current_user)
    g = (grid or "").strip().upper()
    match: dict = {"grid": g}
    if scoped_store:
        match["$or"] = [{"scope": "STORE", "store_id": scoped_store}, {"scope": "GLOBAL"}]
    try:
        rows = list(db.get_collection("base_bank_targets").find(match))
    except Exception:  # noqa: BLE001
        return {"items": [], "total": 0}
    for r in rows:
        r.pop("_id", None)
    return {"items": rows, "total": len(rows)}


@router.get("/replenishment")
async def replenishment(
    store_id: Optional[str] = Query(None),
    grid: str = Query(...),
    current_user: dict = Depends(get_current_user),
):
    """`[{cell_key, base_bank, in_hand, required}]` for a store + grid.

    For each STORE/GLOBAL target cell, resolve the effective base_bank via the
    E2 hierarchy and count sellable on-hand units at the cell's power. Powers are
    normalised with `format_power` so "+2.00" / "2" snap to one cell."""
    db = _get_db()
    if db is None:
        return {"items": [], "total": 0}
    resolved_store = resolve_store_scope(store_id, current_user)
    if is_no_shop_scope(resolved_store):
        # Owner ruling 2026-10-12 (R4): a login with no shop has no shelf to
        # count. Refused with the reason -- never the GLOBAL targets against
        # an empty shelf, which reads as 'order every cell in full'.
        raise HTTPException(status_code=403, detail=NO_SHOP_DETAIL)
    if not resolved_store:
        raise HTTPException(status_code=422, detail="store_id is required for replenishment")
    g = (grid or "").strip().upper()
    if g not in _GRIDS:
        raise HTTPException(status_code=422, detail=f"grid must be one of {sorted(_GRIDS)}")

    coll = db.get_collection("base_bank_targets")
    # All cell_keys that have a target at STORE or GLOBAL scope for this grid.
    cell_keys = set()
    try:
        for row in coll.find({"grid": g,
                              "$or": [{"scope": "STORE", "store_id": resolved_store},
                                      {"scope": "GLOBAL"}]}):
            if row.get("cell_key"):
                cell_keys.add(row["cell_key"])
    except Exception:  # noqa: BLE001
        cell_keys = set()

    slots = []
    for cell_key in sorted(cell_keys):
        target = _resolve_target(db, resolved_store, g, cell_key)
        base_bank = int((target or {}).get("base_bank", 0) or 0)
        in_hand = _count_on_hand_at_cell(db, resolved_store, g, cell_key,
                                         (target or {}).get("product_line_id"))
        slots.append({"cell_key": cell_key, "base_bank": base_bank, "in_hand": in_hand})
    return {"items": ie.build_replenishment(slots), "total": len(slots)}


def _count_on_hand_at_cell(db, store_id, grid, cell_key, product_line_id) -> int:
    """Count sellable on-hand stock_units at one Base-Bank cell.

    For power grids the cell_key is a normalised dioptre string; we match a
    unit's `power` (or `sph`) snapped through `format_power`. EXCLUDED_STATUSES
    (quarantine/under-audit/etc.) are never counted. Fail-soft 0."""
    try:
        match: dict = {
            "store_id": store_id,
            "status": {"$nin": ie.EXCLUDED_STATUSES},
        }
        if product_line_id:
            match["product_id"] = product_line_id
        n = 0
        for unit in db.get_collection("stock_units").find(match):
            if grid in ("READERS", "CL_POWER"):
                raw = unit.get("power", unit.get("sph"))
                if power_grid.format_power(raw) != cell_key:
                    continue
            elif grid == "CL_COLOUR":
                if str(unit.get("colour", unit.get("color", ""))).strip().upper() != cell_key.upper():
                    continue
            elif grid == "PLANOGRAM":
                if str(unit.get("location_code", "")).strip().upper() != cell_key.upper():
                    continue
            n += int(unit.get("quantity", 1) or 1)
        return n
    except Exception:  # noqa: BLE001
        return 0
