"""Defective quarantine (F21 -- the E3-shim)."""

import asyncio
from contextlib import contextmanager
from uuid import uuid4

from ._shared import (
    Depends,
    Dict,
    HTTPException,
    List,
    Optional,
    Query,
    STOCK_STATUS_QUARANTINED,
    _QUARANTINE_REASONS,
    can_access_store_scoped,
    datetime,
    get_audit_repository,
    get_stock_repository,
    logger,
    require_roles,
    resolve_store_scope,
    router,
    timedelta,
    timezone,
)
from .models import (
    LiftQuarantineRequest,
    QuarantineRequest,
)
from .helpers import (
    _get_db,
)
from .accountability import (
    _STOCK_MANAGER_ROLES,
)
from ...services.cost_mask import mask_cost

# ============================================================================
# DEFECTIVE QUARANTINE  (F21 -- the E3-shim)
# ============================================================================
# A store manager pulls a physically defective / damaged unit off the sellable
# floor by flipping its free-string status to QUARANTINED. Because every on-hand
# / sellable rollup in this module (and product_repository.find_available, and
# transfers' ship-move) uses an explicit AVAILABLE/RESERVED allowlist, a
# QUARANTINED unit is excluded from POS sale, transfers and blind-count purely
# by not being in any allowlist -- no rollup edit is needed. Each status
# transition writes ONE hash-chained audit row via AuditRepository.create (never
# append_audit_entry directly) and dispatches a fail-soft stock.quarantined
# event. Standalone Mongo: every write is a single-document op (no transactions).


def _quarantine_snapshot(unit: Dict) -> Dict:
    """Only change the unit version the caller checked and was allowed to see.

    Keep raw status spellings so existing blank/null/padded legacy rows retain
    their eligibility. Mongo's null match also accepts an absent legacy field.
    The generation and ledger sequence distinguish a new quarantine cycle from
    one a stale lift read, even when its status is QUARANTINED again.
    """
    return {
        field: unit.get(field)
        for field in (
            "status", "store_id", "updated_at", "quarantine_at",
            "quarantine_generation", "last_event_seq",
        )
    }


def _stock_changed() -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "code": "stock_changed",
            "message": "Stock unit changed while this request was being processed. Refresh and try again.",
        },
    )


def _now_ist():
    """IST-stamped datetime for quarantine records (India-time forensic trail).
    Falls back to naive local only if the IST helper is unavailable."""
    try:
        from api.utils.ist import now_ist

        return now_ist()
    except Exception:  # noqa: BLE001
        return datetime.now()


def _quarantine_audit(action: str, stock_id: str, store_id, user_id,
                      before_state: Dict, after_state: Dict, detail: Dict) -> None:
    """Write one hash-chained STOCK_UNIT audit row. Fail-soft: an audit hiccup
    never undoes the business write that triggered it."""
    try:
        audit = get_audit_repository()
        if audit is not None:
            audit.create(
                {
                    "action": action,
                    "entity_type": "STOCK_UNIT",
                    "entity_id": stock_id,
                    "store_id": store_id,
                    "user_id": user_id,
                    "before_state": before_state,
                    "after_state": after_state,
                    "detail": detail,
                }
            )
    except Exception as e:  # noqa: BLE001
        logger.warning("[INVENTORY] quarantine audit failed: %s", e)


@contextmanager
def tail_claim(db, stock_id: str):
    """One Quarantine press at a time on a piece, on either door: the press
    holds this claim on the unit from before its checks through its tail,
    so a second press (a double click, two managers, a client retry) is a
    409 that writes nothing -- never a second record of the move or an undo
    run alongside. The releases out of quarantine on these doors (DAMAGE /
    RESTOCK / RTV, lift) take it too, so none lands inside a press's tail.
    A press that died holding it frees it after 2 minutes. Yields the
    claim's token (None without a database) for still_held."""
    if db is None:
        yield None
        return
    units, token, now = db.get_collection("stock_units"), uuid4().hex, datetime.utcnow()
    if not units.find_one_and_update(
            {"stock_id": stock_id, "$or": [{"quarantine_press": None}, {"quarantine_press.until": {"$lt": now}}]},
            {"$set": {"quarantine_press": {"by": token, "until": now + timedelta(minutes=2)}}}):
        raise HTTPException(status_code=409, detail={
            "code": "in_progress",
            "message": "Another Quarantine press on this unit is still finishing. Wait a moment, then refresh."})
    try:
        yield token
    finally:
        # A failed release never replaces the press's own answer: the claim
        # lapses by itself (as a stock count's run claim, _release).
        try:
            units.update_one({"stock_id": stock_id, "quarantine_press.by": token}, {"$unset": {"quarantine_press": ""}})
        except Exception as e:  # noqa: BLE001
            logger.warning("[INVENTORY] quarantine claim on %s not released (lapses in 2 minutes): %s", stock_id, e)


def still_held(db, stock_id: str, token: Optional[str]) -> None:
    """Asked just before a Quarantine press takes a damage write-off back
    (and before a re-press records the move): the piece is still
    QUARANTINED under THIS press's claim. A press that outlived its claim
    (another press or a release took it over), or whose piece a door that
    takes no claim moved meanwhile, stops with a 409 and writes nothing
    more -- the write-off it would take back may be a newer one.

    ponytail: a check, then the undo's several writes, not one atomic
    write: a claim that lapses during the undo's own run is not caught."""
    if db is None or token is None:
        return
    from ...services import item_events as ie

    row = db.get_collection("stock_units").find_one(
        {"stock_id": stock_id, "quarantine_press.by": token}, {"status": 1})
    if not row or ie.canonical_state(row.get("status")) != ie.StockState.QUARANTINED:
        raise _stock_changed()


async def finish_quarantine(db, unit: Dict, current_user: dict, *, reason: str, notes: Optional[str] = "",
                            rtv_vendor_id: Optional[str] = None, left: Optional[str] = None,
                            held: Optional[str] = None) -> None:
    """THE tail of a move into QUARANTINED whose status write has saved: the
    PATCH door's every press, and both doors' re-press of a damaged piece
    whose tail did not finish (writeoff_itc.undo_unfinished). Run under the
    press's tail_claim.

    1. On record -- STOCK_QUARANTINED audit row, QUARANTINE_IN ledger row,
       stock.quarantined dispatch (TASKMASTER's RTV chase), each fail-soft --
       when the ledger lacks the move: `left` is the state this press moved
       the piece out of; a re-press (left=None) reads it off the ledger,
       which still ends there when the first press stopped before recording
       (a ledger already ending at QUARANTINED records nothing again).
    2. Then a damaged piece's write-off is taken back (writeoff_itc.
       finish_undo, each step idempotent): a failure there is a 503 that
       names the re-press only when the re-press will finish it, with the
       move already on record.

    `held`: the press's tail_claim token. still_held is asked before a
    re-press records anything and, on every press, before the undo -- the
    dispatch between them is awaited and may outlast the claim.
    """
    from ...services import item_events as ie
    from ...services.writeoff_itc import finish_undo

    stock_id, store_id = unit.get("stock_id"), unit.get("store_id")
    undo = left is None or ie.canonical_state(left) == ie.StockState.DAMAGED
    if left is None:
        last = ie.unit_history(db, stock_id)[-1:]
        left = last[0].get("to_state") if last and last[0].get("to_state") != ie.StockState.QUARANTINED.value else None
        still_held(db, stock_id, held)  # after the ledger read: the move it names is this piece's
    if left is not None:
        actor = current_user.get("user_id")
        notes = (notes or "")[:200]
        _quarantine_audit(
            "STOCK_QUARANTINED", stock_id, store_id, actor,
            {"status": left},
            {"status": STOCK_STATUS_QUARANTINED, "quarantine_reason": reason},
            {"notes": notes, "rtv_vendor_id": rtv_vendor_id},
        )
        # E3w: a PURELY ADDITIVE ledger row (no CAS, no projection) so
        # /items/{id}/events sees the move. Fail-soft: it never undoes it.
        try:
            if db is not None:
                ie.record_post_write_event(
                    db,
                    event_type=ie.ItemEventType.QUARANTINE_IN,
                    actor_id=actor,
                    stock_id=stock_id,
                    from_state=ie.canonical_state(left) or left,
                    to_state=ie.StockState.QUARANTINED,
                    store_id=store_id,
                    product_id=unit.get("product_id"),
                    source_type="F21",
                    payload={"quarantine_reason": reason, "notes": notes, "rtv_vendor_id": rtv_vendor_id},
                )
        except Exception as e:  # noqa: BLE001
            logger.warning("[INVENTORY] quarantine ledger emit failed: %s", e)
        # Event bus (fail-soft): lets TASKMASTER raise an RTV follow-up after 7 days.
        try:
            from agents.registry import dispatch_event

            # Bounded: the one await in the tail must not outlive the claim.
            await asyncio.wait_for(dispatch_event(
                "stock.quarantined",
                {"stock_id": stock_id, "store_id": store_id, "reason": reason, "actor_id": actor},
                source="inventory_router",
            ), timeout=10)
        except Exception as e:  # noqa: BLE001
            logger.warning("[INVENTORY] stock.quarantined dispatch failed: %s", e)
    if undo:
        still_held(db, stock_id, held)
        finish_undo(db, unit)


@router.patch("/stock/{stock_id}/quarantine")
async def quarantine_stock_unit(
    stock_id: str,
    req: QuarantineRequest,
    current_user: dict = Depends(require_roles(*_STOCK_MANAGER_ROLES)),
):
    """Mark a physical stock unit QUARANTINED (defective -- pull off the floor).

    Guards: the unit must exist, be store-accessible to the caller, and be in an
    eligible status (AVAILABLE or DAMAGED -- NOT SOLD/TRANSFERRED/QUARANTINED).
    Writes the free-string QUARANTINED status + quarantine metadata, audits the
    transition, and dispatches a fail-soft stock.quarantined event so TASKMASTER
    can chase an RTV later. No accounting entry (per F21 owner decision).
    """
    stock_repo = get_stock_repository()
    if stock_repo is None:
        raise HTTPException(status_code=503, detail="Stock repository unavailable")

    unit = stock_repo.find_by_id(stock_id)
    if unit is None:
        raise HTTPException(status_code=404, detail="Stock unit not found")

    # Existence-hide a cross-store unit (same 404 contract as other IDOR guards).
    if not can_access_store_scoped(unit.get("store_id"), current_user):
        raise HTTPException(status_code=404, detail="Stock unit not found")
    with tail_claim(_get_db(), stock_id) as held:
        # Read again under the claim: what a press before it left is what
        # counts. A failed read raises (read_unit) -- never the unit read
        # before the claim.
        unit = stock_repo.read_unit(stock_id)
        if unit is None:
            raise HTTPException(status_code=404, detail="Stock unit not found")
        return await _quarantine_press(stock_repo, unit, req, current_user, held)


async def _quarantine_press(stock_repo, unit: Dict, req: QuarantineRequest, current_user: dict,
                            held: Optional[str] = None):
    """quarantine_stock_unit's press, under its tail_claim (`held`: its token)."""
    stock_id, store_id = unit.get("stock_id"), unit.get("store_id")
    reason = (req.reason or "").strip().upper()
    if reason not in _QUARANTINE_REASONS:
        raise HTTPException(
            status_code=422,
            detail=f"reason must be one of {sorted(_QUARANTINE_REASONS)}",
        )

    current_status = (unit.get("status") or "AVAILABLE").strip().upper()
    from ...services.writeoff_itc import undo_unfinished

    if undo_unfinished(_get_db(), unit):
        # Pressed again after a damaged piece's move saved but its tail did
        # not: finish it (every step idempotent).
        await finish_quarantine(_get_db(), unit, current_user, reason=reason, notes=req.notes,
                                rtv_vendor_id=req.rtv_vendor_id, held=held)
        updated = stock_repo.find_by_id(stock_id) or unit
        return mask_cost({"stock_unit": updated, "message": "Damage write-off taken back"}, current_user, "product")
    if current_status == STOCK_STATUS_QUARANTINED:
        raise HTTPException(
            status_code=409,
            detail={"code": "already_quarantined", "message": "Unit is already quarantined."},
        )
    if current_status not in ("AVAILABLE", "DAMAGED"):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "not_eligible",
                "message": f"A unit in status {current_status} cannot be quarantined.",
            },
        )

    # Period-lock check (audit completeness; fail-soft -- only raises 423 for an
    # explicitly locked accounting month). Quarantine is a physical control, not
    # a financial write, so current-period operations are never gated.
    try:
        db = _get_db()
        if db is not None:
            from ..finance import check_period_locked
            from api.utils.ist import ist_today

            # IST business day, not the UTC box date (00:00-05:30 IST is still
            # "yesterday" in UTC -- the wrong accounting month on the 1st).
            check_period_locked(db, ist_today())
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        logger.warning("[INVENTORY] quarantine period-lock check skipped: %s", e)

    now = _now_ist()
    actor = current_user.get("user_id")
    actor_name = current_user.get("name") or current_user.get("username") or ""

    update = {
        "status": STOCK_STATUS_QUARANTINED,
        # Mongo timestamps have millisecond precision; a unique generation
        # prevents a stale lift releasing a same-tick replacement quarantine.
        "quarantine_generation": uuid4().hex,
        "quarantine_reason": reason,
        "quarantine_at": now,
        "quarantine_by": actor,
        "quarantine_by_name": actor_name,
        "quarantine_notes": (req.notes or "")[:200],
        "quarantine_label_printed": False,
    }
    if req.rtv_vendor_id:
        update["rtv_vendor_id"] = req.rtv_vendor_id
    else:
        # A link to a save that died never survives a fresh quarantine.
        from ...services.quarantine_hold import stale_claim_link

        if stale_claim_link(_get_db(), unit):
            update["rtv_vendor_id"] = None

    if not stock_repo.update_if(stock_id, _quarantine_snapshot(unit), update):
        raise _stock_changed()
    # Per-store online stock (owner ruling 2026-09-06): an AVAILABLE unit just
    # left this shop's shelf, so its Shopify location goes down now, like a
    # POS sale. Fire-and-forget, fail-soft (never raises into the quarantine).
    if current_status == "AVAILABLE":
        try:
            from ...services.online_stock_writeback import writeback_after_units_left

            writeback_after_units_left(
                _get_db(), [unit.get("product_id")], store_id, source="quarantine_in"
            )
        except Exception as e:  # noqa: BLE001
            logger.debug("[INVENTORY] quarantine online stock write-back skipped: %s", e)

    # On record (audit row, ledger row, RTV chase), THEN a damaged piece's
    # write-off taken back: a failed undo leaves the move recorded.
    await finish_quarantine(_get_db(), unit, current_user, reason=reason, notes=req.notes,
                            rtv_vendor_id=req.rtv_vendor_id, left=current_status, held=held)

    updated = stock_repo.find_by_id(stock_id) or {**unit, **update}
    return mask_cost({"stock_unit": updated, "message": "Stock unit quarantined"}, current_user, "product")


@router.patch("/stock/{stock_id}/lift-quarantine")
async def lift_quarantine_stock_unit(
    stock_id: str,
    req: LiftQuarantineRequest,
    current_user: dict = Depends(require_roles(*_STOCK_MANAGER_ROLES)),
):
    """Lift a quarantine (mis-quarantine correction) -- restore to AVAILABLE.

    A mandatory lift_reason (>=5 chars) is recorded in the audit trail. The unit
    must currently be QUARANTINED (409 not_quarantined otherwise). No approval /
    PIN gate -- store-manager self-approval is sufficient (F21 owner decision).
    """
    stock_repo = get_stock_repository()
    if stock_repo is None:
        raise HTTPException(status_code=503, detail="Stock repository unavailable")

    unit = stock_repo.find_by_id(stock_id)
    if unit is None:
        raise HTTPException(status_code=404, detail="Stock unit not found")

    if not can_access_store_scoped(unit.get("store_id"), current_user):
        raise HTTPException(status_code=404, detail="Stock unit not found")
    # Never inside a Quarantine press's tail: the same claim, unit re-read under it.
    with tail_claim(_get_db(), stock_id):
        unit = stock_repo.read_unit(stock_id)  # a failed read raises: never the unit read before the claim
        if unit is None:
            raise HTTPException(status_code=404, detail="Stock unit not found")
        return _lift_press(stock_repo, unit, req, current_user)


def _lift_press(stock_repo, unit: Dict, req: LiftQuarantineRequest, current_user: dict):
    """lift_quarantine_stock_unit's press, under its tail_claim."""
    stock_id = unit.get("stock_id")
    current_status = (unit.get("status") or "").strip().upper()
    # A piece rejected at receiving or on an open supplier return is held by
    # that return -- the ONE check every release door asks.
    from ...services.quarantine_hold import release_refusal

    held = release_refusal(_get_db(), unit)
    if held:
        raise HTTPException(status_code=409, detail=held)
    if current_status == "AVAILABLE" and _lift_unrecorded(_get_db(), unit):
        # Pressed again after a lift whose status write saved but whose tail
        # (undo, ledger row, audit row) did not finish (the 500 says so).
        return _finish_lift(stock_repo, unit, current_user)
    if current_status != STOCK_STATUS_QUARANTINED:
        raise HTTPException(
            status_code=409,
            detail={"code": "not_quarantined", "message": "Unit is not quarantined."},
        )

    now = _now_ist()
    actor = current_user.get("user_id")

    update = {
        "status": "AVAILABLE",
        "quarantine_lifted_at": now,
        "quarantine_lifted_by": actor,
        "quarantine_lift_reason": req.lift_reason,
        "quarantine_label_printed": False,
    }
    # A link to a save that died never survives the lift.
    from ...services.quarantine_hold import stale_claim_link

    if stale_claim_link(_get_db(), unit):
        update["rtv_vendor_id"] = None
    try:
        landed = stock_repo.update_if(stock_id, _quarantine_snapshot(unit), update)
    except Exception:  # noqa: BLE001
        # The write may have landed with its acknowledgement lost: read it
        # back (this press holds the tail claim, so no other lift ran) and,
        # if it did, finish it in this press like the item door's RESTOCK.
        logger.error("[INVENTORY] %s lift: status write unacknowledged", stock_id, exc_info=True)
        try:
            again = stock_repo.read_unit(stock_id)
        except Exception:  # noqa: BLE001
            again = None
        if (again and (again.get("status") or "").upper() == "AVAILABLE"
                and again.get("quarantine_lifted_by") == actor
                and again.get("quarantine_lift_reason") == req.lift_reason
                and _lift_unrecorded(_get_db(), again)):
            return _finish_lift(stock_repo, again, current_user)
        raise HTTPException(status_code=503, detail=LIFT_UNFINISHED)
    if not landed:
        raise _stock_changed()
    return _finish_lift(stock_repo, {**unit, **update}, current_user)


LIFT_UNFINISHED = "The quarantine lift did not finish. Press Lift again to finish it."


# The lift's stops are 503s: the one 5xx the screen's client shows the
# sentence of (any other 5xx on a write reads "reload and check", and a
# reload drops the lifted piece out of the Quarantine Queue).
def _finish_lift(stock_repo, unit: Dict, current_user: dict):
    """A lift's tail once its status write saved, first press or again: the
    write-off undone, the ledger row, the QUARANTINE_LIFTED audit row -- all
    attributed to whoever lifted (quarantine_lifted_by), not to a re-presser.
    The row is written before the audit, so a press that stops short leaves
    _lift_unrecorded true and Lift pressed again finishes it, once."""
    db = _get_db()
    stock_id, store_id = unit.get("stock_id"), unit.get("store_id")
    presser = current_user.get("user_id")
    actor = unit.get("quarantine_lifted_by") or presser
    reason = unit.get("quarantine_lift_reason")
    # Back on sale: no write-off reversal may stand for it (services/writeoff_itc),
    # run twice like the Quarantine doors' (undo_twice). Before the row: a
    # stop here leaves _lift_unrecorded true, so Lift pressed again finishes it.
    from ...services.writeoff_itc import undo_twice, undo_unfinished

    if not undo_twice(db, unit):
        try:  # name a damage write-off only when the piece had one
            had = undo_unfinished(db, {**unit, "status": STOCK_STATUS_QUARANTINED})
        except Exception:  # noqa: BLE001
            had = False
        raise HTTPException(status_code=503, detail=LIFT_UNDO_UNFINISHED if had else LIFT_UNFINISHED)
    # E3w: ledger the QUARANTINED -> AVAILABLE release. Not fail-soft: a
    # set-aside customer-returned piece's sale cost comes back on this row
    # (finance customer_return_adjustments).
    _lift_row(db, unit, actor, reason, unit.get("quarantine_lifted_at"))
    detail = {"lift_reason": reason}
    if presser != actor:
        detail["finished_by"] = presser
    _quarantine_audit("QUARANTINE_LIFTED", stock_id, store_id, actor,
                      {"status": STOCK_STATUS_QUARANTINED}, {"status": "AVAILABLE"}, detail)
    updated = stock_repo.find_by_id(stock_id) or unit
    return mask_cost({"stock_unit": updated, "message": "Quarantine lifted"}, current_user, "product")


LIFT_ROW_UNSAVED = "Quarantine lifted, but its stock-history row did not save. Press Lift again to finish it."
LIFT_UNDO_UNFINISHED = "Quarantine lifted, but its damage write-off was not taken back. Press Lift again to finish it."


def _lift_key(unit: Dict) -> str:
    """A lift's ledger row, keyed by the quarantine cycle it ended (neither
    field moves at the lift; the next quarantine moves one of them)."""
    return f"lift:{unit.get('quarantine_generation')}:{unit.get('last_event_seq')}"


def _lift_row(db, unit: Dict, actor, lift_reason, at) -> None:
    """The lift's QUARANTINED -> AVAILABLE ledger row, written once
    (item_events.record_once, keyed by _lift_key); raises a 503 that names
    the press that finishes it when it cannot be written."""
    if db is None:
        return
    import datetime as _dt  # the class itself: a test clock may stand in for the module's name
    from ...services import item_events as ie

    at = at if isinstance(at, _dt.datetime) else None
    if at is not None and at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)  # stored naive UTC
    # Run twice (the finish_undo pattern): record_once is keyed, so an insert
    # that landed with its acknowledgement lost is found the second time.
    for attempt in (1, 2):
        if ie.record_once(
            db,
            event_type=ie.ItemEventType.QUARANTINE_OUT,
            actor_id=actor,
            stock_id=unit.get("stock_id"),
            from_state=ie.StockState.QUARANTINED,
            to_state=ie.StockState.AVAILABLE,
            store_id=unit.get("store_id"),
            product_id=unit.get("product_id"),
            source_type="F21",
            source_id=_lift_key(unit),
            payload={"disposition": "RESTOCK", "lift_reason": lift_reason},
            at=at,
        ):
            return
        logger.error("[INVENTORY] %s lifted, ledger row not saved (run %s of 2)", unit.get("stock_id"), attempt)
    raise HTTPException(status_code=503, detail=LIFT_ROW_UNSAVED)


def _utc(d):
    """A stored instant as naive UTC (Mongo hands back naive UTC; a fresh
    write still carries its zone)."""
    return d.astimezone(timezone.utc).replace(tzinfo=None) if d.tzinfo else d


def _lift_unrecorded(db, unit: Dict) -> bool:
    """A lift that saved without its ledger row: the ledger still ends in
    QUARANTINED and the piece was lifted this cycle -- at or after both the
    PATCH door's quarantine_at and that last row. The row counts because
    the item door's quarantine_in never moves quarantine_at (a customer
    return's set-aside does, so quarantine_at alone rules its older lift
    out): a lift from an older cycle is never this one's. Read off what is
    stored."""
    l_at = unit.get("quarantine_lifted_at")
    if db is None or not l_at:
        return False
    from ...services import item_events as ie

    last = ie.unit_history(db, unit.get("stock_id"))[-1:]
    if not last or last[0].get("to_state") != ie.StockState.QUARANTINED.value:
        return False
    q_at = unit.get("quarantine_at")
    try:
        return _utc(last[0]["at"]) <= _utc(l_at) and (q_at is None or _utc(q_at) <= _utc(l_at))
    except (KeyError, TypeError, AttributeError):
        return False


@router.get("/stock/quarantined")
async def list_quarantined_stock(
    store_id: Optional[str] = Query(None),
    rtv_vendor_id: Optional[str] = Query(None),
    label_printed: Optional[bool] = Query(None),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    current_user: dict = Depends(
        require_roles(*_STOCK_MANAGER_ROLES, "ACCOUNTANT")
    ),
):
    """The Quarantine Queue: all QUARANTINED units for the caller's store(s).

    Store-scoped: a store-level role only ever sees its OWN store (an explicit
    cross-store ?store_id is 403'd by resolve_store_scope); HQ roles may pass any
    store_id or see all. Each row carries product name/brand/category and the
    quarantine metadata; the summary reports the count of UNLABELED units (the
    ones that still need a red sticker before they can be cleared).
    """
    db = _get_db()
    if db is None:
        return {"items": [], "total": 0, "unlabeled_count": 0}

    # Authorise + resolve the store filter (store-roles pinned to their own).
    scoped_store = resolve_store_scope(store_id, current_user)

    match: Dict = {"status": STOCK_STATUS_QUARANTINED}
    if scoped_store:
        match["store_id"] = scoped_store
    if rtv_vendor_id:
        match["rtv_vendor_id"] = rtv_vendor_id
    if label_printed is not None:
        if label_printed:
            match["quarantine_label_printed"] = True
        else:
            match["quarantine_label_printed"] = {"$ne": True}
    if date_from or date_to:
        # quarantine_at is a tz-aware IST datetime; a raw STRING bound never matches
        # the BSON Date (type bracket) -> the filter was a silent no-op returning [].
        # Coerce to IST-aware datetimes; a date-only date_to covers the whole IST day.
        _IST = timezone(timedelta(hours=5, minutes=30))
        rng: Dict = {}
        try:
            if date_from:
                _f = datetime.fromisoformat(date_from)
                rng["$gte"] = _f.replace(tzinfo=_IST) if _f.tzinfo is None else _f
            if date_to:
                _t = datetime.fromisoformat(date_to)
                if _t.tzinfo is None:
                    if (_t.hour, _t.minute, _t.second) == (0, 0, 0):
                        _t = _t + timedelta(days=1) - timedelta(microseconds=1)
                    _t = _t.replace(tzinfo=_IST)
                rng["$lte"] = _t
        except ValueError:
            raise HTTPException(status_code=422, detail="date_from / date_to must be ISO format (YYYY-MM-DD)")
        match["quarantine_at"] = rng

    items: List[Dict] = []
    unlabeled = 0
    try:
        stock_coll = db.get_collection("stock_units")
        products_coll = db.get_collection("products")
        prod_cache: Dict[str, Dict] = {}
        for row in stock_coll.find(match):
            row.pop("_id", None)
            pid = row.get("product_id")
            prod = prod_cache.get(pid)
            if prod is None and pid:
                prod = products_coll.find_one({"product_id": pid}) or {}
                prod_cache[pid] = prod
            prod = prod or {}
            if not row.get("quarantine_label_printed"):
                unlabeled += 1
            items.append(
                {
                    **row,
                    "product_name": prod.get("name") or prod.get("product_name") or "",
                    "brand": prod.get("brand") or "",
                    "category": prod.get("category") or "",
                }
            )
    except Exception as e:  # noqa: BLE001
        logger.warning("[INVENTORY] quarantine queue read failed: %s", e)
        return {"items": [], "total": 0, "unlabeled_count": 0}

    # backlog #4: resolve the RTV vendor id -> vendor name for display.
    try:
        from ...services.name_resolver import vendor_name_map

        vmap = vendor_name_map(db, [it.get("rtv_vendor_id") for it in items])
        for it in items:
            vid = it.get("rtv_vendor_id")
            if vid and str(vid) in vmap:
                it["rtv_vendor_name"] = vmap[str(vid)]
    except Exception:  # noqa: BLE001
        pass

    return mask_cost(
        {"items": items, "total": len(items), "unlabeled_count": unlabeled}, current_user, "product"
    )
