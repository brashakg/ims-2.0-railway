"""E3 -- Item-event ledger (intent-level acceptance).

These tests assert the BUSINESS INTENT of the E3 packet, not the plumbing:

  * the ledger is append-only and each material stock/serial event records ONE
    row with a strictly-increasing `event_seq` (the monotonic counter), plus one
    AuditRepository.create row for the material event (CORRECTIONS P0-2: NO
    unit-level hash-chain on the event head -- a monotonic seq + an audit row);
  * an illegal transition (quarantine a SOLD unit) is refused with no ledger row
    written and no status change;
  * two racing SELL events resolve to exactly one winner via the single-document
    CAS (no double-sell);
  * quarantining a unit drops it out of the on-hand / sellable rollup
    immediately, and the round-trip (release/RESTOCK) restores it while
    release/DAMAGE | RTV does not;
  * serial-bind reconciles with the EXISTING `serial_numbers` collection (sets
    stock_units.serial AND writes/links a serial_numbers row) -- it does NOT fork
    a parallel store;
  * Base-Bank replenishment math (required = base_bank - in_hand) + the E2
    STORE > GLOBAL scope hierarchy;
  * legacy colour-flag / lowercase status canonicalises onto the StockState enum.

They drive the real route-handler coroutines + the pure service against a
CAS-capable in-memory FakeDB (the same monkeypatch pattern as
test_quarantine_f21), so NO live Mongo is required. A hollow shell FAILS these.
"""

from __future__ import annotations

import asyncio
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-unit-tests")
os.environ.setdefault("MONGODB_URI", "")

from tests.test_walkouts import FakeCollection, _doc_matches  # noqa: E402


# ---------------------------------------------------------------------------
# CAS-capable FakeDB (the walkout FakeCollection has no find_one_and_update)
# ---------------------------------------------------------------------------


class CasCollection(FakeCollection):
    """FakeCollection + find_one_and_update + $nin/$or matching so the E3 CAS
    (record_event) and the replenishment scan run against the fake."""

    def find_one_and_update(self, filter, update, return_document=None,
                            upsert=False, **kw):
        for d in self.docs:
            if _cas_matches(d, filter):
                set_block = (update or {}).get("$set", {}) or {}
                inc_block = (update or {}).get("$inc", {}) or {}
                d.update(set_block)
                for k, v in inc_block.items():
                    d[k] = (d.get(k) or 0) + v
                return dict(d)
        if upsert:
            # Seed a new doc from the filter equality terms + apply $set/$inc
            # (this is exactly how barcode.allocate_sequence claims seq #1).
            doc = {k: v for k, v in (filter or {}).items() if not isinstance(v, dict)}
            for k, v in ((update or {}).get("$set", {}) or {}).items():
                doc[k] = v
            for k, v in ((update or {}).get("$inc", {}) or {}).items():
                doc[k] = v
            self.docs.append(doc)
            return dict(doc)
        return None

    def find(self, filter=None, projection=None):
        return _CasCursor(d for d in self.docs if _cas_matches(d, filter))

    def find_one(self, filter=None, projection=None, sort=None):
        if sort:  # the newest-first reads (writeoff_itc._lost_at)
            hits = list(self.find(filter).sort(*sort[0]))
            return hits[0] if hits else None
        if not filter:
            return self.docs[0] if self.docs else None
        for d in self.docs:
            if _cas_matches(d, filter):
                return d
        return None

    def count_documents(self, filter=None):
        return sum(1 for d in self.docs if _cas_matches(d, filter))


class _CasCursor:
    def __init__(self, docs):
        self._docs = list(docs)

    def sort(self, *a, **k):
        key = a[0] if a else None
        if isinstance(key, str):
            field, direction = key, (a[1] if len(a) > 1 else 1)
            self._docs.sort(key=lambda d: (d.get(field) is None, d.get(field)),
                            reverse=(direction == -1))
        return self

    def limit(self, n):
        if n:
            self._docs = self._docs[: int(n)]
        return self

    def skip(self, n):
        self._docs = self._docs[int(n or 0):]
        return self

    def __iter__(self):
        return iter(self._docs)


def _cas_matches(doc, filter):
    """_doc_matches + $in / $nin / $or / $nor support for the E3 fakes."""
    if not filter:
        return True
    for k, expected in filter.items():
        if k == "$or":
            if not any(_cas_matches(doc, sub) for sub in expected):
                return False
            continue
        if k == "$nor":
            if any(_cas_matches(doc, sub) for sub in expected):
                return False
            continue
        actual = doc
        for part in k.split("."):  # a dotted path (quarantine_press.by)
            actual = actual.get(part) if isinstance(actual, dict) else None
        if isinstance(expected, dict):
            for op, op_val in expected.items():
                if op == "$lt" and not (actual is not None and actual < op_val):
                    return False
                if op == "$regex":
                    # The CAS guard matches from_state with the SAME
                    # case-insensitive anchored regex every reader uses
                    # (item_events.status_match); a fake that ignored $regex
                    # would match every status and hide a lost CAS.
                    flags = re.I if "i" in str(expected.get("$options", "")) else 0
                    if not isinstance(actual, str) or re.search(
                        op_val, actual, flags
                    ) is None:
                        return False
                if op == "$options":
                    continue  # handled with $regex
                if op == "$in" and actual not in op_val:
                    return False
                if op == "$nin" and actual in op_val:
                    return False
                if op == "$gte" and not (actual is not None and actual >= op_val):
                    return False
                if op == "$lte" and not (actual is not None and actual <= op_val):
                    return False
                if op == "$ne" and actual == op_val:
                    return False
                if op == "$exists":
                    present = k in doc
                    if present != op_val:
                        return False
        else:
            if actual != expected:
                return False
    return True


class CasDB:
    is_connected = True

    def __init__(self):
        self._collections = {}

    def get_collection(self, name):
        if name not in self._collections:
            self._collections[name] = CasCollection()
        return self._collections[name]

    def __getattr__(self, name):
        return self.get_collection(name)


_MANAGER = {
    "user_id": "mgr-1",
    "name": "Store Manager",
    "roles": ["STORE_MANAGER"],
    "store_ids": ["S-A"],
    "active_store_id": "S-A",
}
_ADMIN = {
    "user_id": "adm-1",
    "name": "Admin",
    "roles": ["ADMIN"],
    "store_ids": [],
    "active_store_id": None,
}


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


@pytest.fixture
def env(monkeypatch):
    from api.routers import item_events as router_mod
    from api import dependencies as dep
    from database.repositories.product_repository import StockRepository
    from database.repositories.audit_repository import AuditRepository

    db = CasDB()
    stock_repo = StockRepository(db.get_collection("stock_units"))
    audit_repo = AuditRepository(db.get_collection("audit_logs"))

    monkeypatch.setattr(router_mod, "_get_db", lambda: db)
    monkeypatch.setattr(router_mod, "get_stock_repository", lambda: stock_repo)
    monkeypatch.setattr(dep, "get_audit_repository", lambda: audit_repo)

    def add_unit(stock_id, product_id="P-FRAME", status="AVAILABLE", store_id="S-A", **extra):
        db.get_collection("stock_units").insert_one(
            {"stock_id": stock_id, "product_id": product_id, "store_id": store_id,
             "status": status, "barcode": f"BC-{stock_id}", "quantity": 1, **extra}
        )

    return {"db": db, "stock_repo": stock_repo, "audit_repo": audit_repo,
            "add_unit": add_unit}


def _events(env, stock_id=None):
    rows = env["db"].get_collection("item_events").docs
    if stock_id is None:
        return rows
    return [r for r in rows if r.get("stock_id") == stock_id]


def _audit(env, action_prefix="ITEM_EVENT_"):
    return [r for r in env["db"].get_collection("audit_logs").docs
            if str(r.get("action", "")).startswith(action_prefix)]


# ===========================================================================
# 1. Append-only ledger with a monotonic event_seq + one audit row per event
# ===========================================================================


def test_pure_state_machine_legal_and_illegal_edges():
    from api.services import item_events as ie

    assert ie.is_legal_transition(ie.StockState.AVAILABLE, ie.StockState.QUARANTINED)
    assert ie.is_legal_transition(ie.StockState.QUARANTINED, ie.StockState.AVAILABLE)
    assert ie.is_legal_transition(ie.StockState.AVAILABLE, ie.StockState.SOLD)
    # Terminal: a SOLD unit has no outgoing edge.
    assert not ie.is_legal_transition(ie.StockState.SOLD, ie.StockState.QUARANTINED)
    assert not ie.is_legal_transition(ie.StockState.SOLD, ie.StockState.AVAILABLE)
    # Garbage source -> fail-closed.
    assert not ie.is_legal_transition("NONSENSE", ie.StockState.AVAILABLE)


def test_ledger_records_monotonic_seq_and_one_audit_row(env):
    from api.routers.item_events import (
        quarantine_in, quarantine_release,
        QuarantineInRequest, QuarantineReleaseRequest,
    )

    env["add_unit"]("U1")
    # Two material events on one unit: quarantine.in then release/RESTOCK.
    _run(quarantine_in("U1", QuarantineInRequest(reason="DEFECTIVE"), _MANAGER))
    _run(quarantine_release("U1", QuarantineReleaseRequest(disposition="RESTOCK"), _MANAGER))

    rows = _events(env, "U1")
    assert len(rows) == 2
    seqs = [r["event_seq"] for r in rows]
    # Strictly increasing, no gaps within the unit's history.
    assert seqs == sorted(seqs)
    assert seqs[1] == seqs[0] + 1
    assert rows[0]["event_type"] == "quarantine.in"
    assert rows[1]["event_type"] == "quarantine.out"
    # Exactly one audit row per material event (P0-2: seq + audit row, NO chain).
    audit = _audit(env)
    assert len(audit) == 2
    assert {a["action"] for a in audit} == {"ITEM_EVENT_QUARANTINE_IN",
                                            "ITEM_EVENT_QUARANTINE_OUT"}
    # No hash-chain field is asserted/required on the item_events head.
    assert "prev_hash" not in rows[0] and "entry_hash" not in rows[0]


def test_ledger_read_returns_events_in_seq_order(env):
    from api.routers.item_events import (
        quarantine_in, quarantine_release, get_unit_events,
        QuarantineInRequest, QuarantineReleaseRequest,
    )

    env["add_unit"]("U2")
    _run(quarantine_in("U2", QuarantineInRequest(reason="DEFECTIVE"), _MANAGER))
    _run(quarantine_release("U2", QuarantineReleaseRequest(disposition="RESTOCK"), _MANAGER))
    out = _run(get_unit_events("U2", _MANAGER))
    assert out["total"] == 2
    assert [e["event_type"] for e in out["items"]] == ["quarantine.in", "quarantine.out"]
    assert out["items"][0]["event_seq"] < out["items"][1]["event_seq"]


def test_ledger_router_exposes_no_mutation_route():
    """Append-only by policy: the router defines NO PUT/DELETE on a ledger row."""
    from api.routers.item_events import router
    methods = set()
    for r in router.routes:
        methods |= set(getattr(r, "methods", set()) or set())
    assert "DELETE" not in methods
    assert "PUT" not in methods


# ===========================================================================
# 2. Illegal transition refused (no row, no status change)
# ===========================================================================


def test_quarantine_sold_unit_refused_409_no_row(env):
    from fastapi import HTTPException
    from api.routers.item_events import quarantine_in, QuarantineInRequest

    env["add_unit"]("U3", status="SOLD")
    with pytest.raises(HTTPException) as exc:
        _run(quarantine_in("U3", QuarantineInRequest(reason="DEFECTIVE"), _MANAGER))
    assert exc.value.status_code == 409
    # No ledger row, status unchanged.
    assert _events(env, "U3") == []
    assert env["stock_repo"].find_by_id("U3")["status"] == "SOLD"


def test_release_unquarantined_unit_refused_409(env):
    from fastapi import HTTPException
    from api.routers.item_events import quarantine_release, QuarantineReleaseRequest

    env["add_unit"]("U4")  # AVAILABLE, never quarantined
    with pytest.raises(HTTPException) as exc:
        _run(quarantine_release("U4", QuarantineReleaseRequest(disposition="RESTOCK"), _MANAGER))
    assert exc.value.status_code == 409
    assert _events(env, "U4") == []


# ===========================================================================
# 3. Concurrency-safe sell -- exactly one of two racing writers wins the CAS
# ===========================================================================


def test_concurrent_sell_single_winner(env):
    from api.services import item_events as ie

    env["add_unit"]("U5")
    db = env["db"]
    r1 = ie.record_event_atomic(
        db, event_type=ie.ItemEventType.SELL, actor_id="x", stock_id="U5",
        from_state=ie.StockState.AVAILABLE, to_state=ie.StockState.SOLD, store_id="S-A")
    r2 = ie.record_event_atomic(
        db, event_type=ie.ItemEventType.SELL, actor_id="y", stock_id="U5",
        from_state=ie.StockState.AVAILABLE, to_state=ie.StockState.SOLD, store_id="S-A")
    oks = [r1[0], r2[0]]
    assert oks.count(True) == 1 and oks.count(False) == 1
    # Exactly one SELL row; unit is SOLD; sellable on-hand is 0.
    sells = [r for r in _events(env, "U5") if r["event_type"] == "sell"]
    assert len(sells) == 1
    assert env["stock_repo"].find_by_id("U5")["status"] == "SOLD"
    assert env["stock_repo"].find_available("P-FRAME", "S-A") == 0


# ===========================================================================
# 4. Quarantine drops on-hand immediately
# ===========================================================================


def test_quarantine_drops_on_hand_immediately(env):
    from api.routers.item_events import quarantine_in, QuarantineInRequest

    env["add_unit"]("U6a")
    env["add_unit"]("U6b")
    assert env["stock_repo"].find_available("P-FRAME", "S-A") == 2
    _run(quarantine_in("U6a", QuarantineInRequest(reason="DEFECTIVE"), _MANAGER))
    # On-hand drops to 1, the quarantined unit is excluded from find_available.
    assert env["stock_repo"].find_available("P-FRAME", "S-A") == 1
    assert env["stock_repo"].find_by_id("U6a")["status"] == "QUARANTINED"


# ===========================================================================
# 5. Quarantine round-trip: RESTOCK restores, DAMAGE / RTV do not
# ===========================================================================


@pytest.mark.parametrize("disposition,final_status,restored", [
    ("RESTOCK", "AVAILABLE", True),
    ("DAMAGE", "DAMAGED", False),
    ("RTV", "RTV", False),
])
def test_quarantine_release_dispositions(env, disposition, final_status, restored):
    from api.routers.item_events import (
        quarantine_in, quarantine_release,
        QuarantineInRequest, QuarantineReleaseRequest,
    )

    sid = f"U7-{disposition}"
    env["add_unit"](sid)
    _run(quarantine_in(sid, QuarantineInRequest(reason="DEFECTIVE"), _MANAGER))
    assert env["stock_repo"].find_available("P-FRAME", "S-A") == 0
    # DAMAGE is a write-off: ADMIN only (owner ruling 2026-08-25).
    releaser = _ADMIN if disposition == "DAMAGE" else _MANAGER
    _run(quarantine_release(sid, QuarantineReleaseRequest(disposition=disposition), releaser))
    assert env["stock_repo"].find_by_id(sid)["status"] == final_status
    expected = 1 if restored else 0
    assert env["stock_repo"].find_available("P-FRAME", "S-A") == expected
    # Exactly two ledger rows: quarantine.in + quarantine.out.
    rows = _events(env, sid)
    assert len(rows) == 2
    assert {r["event_type"] for r in rows} == {"quarantine.in", "quarantine.out"}


def test_a_damage_write_off_is_on_the_stock_loss_line_once_and_undone_by_a_reversing_row(env):
    """D162: a quarantine release as DAMAGED is a write-off, so it is on the
    P&L's Stock loss / shrinkage line -- at cost, on its shop, once (pressing
    Damage again adds nothing). The piece back in play takes it back with ONE
    negative row (the damage row is never edited); a repeated undo adds none."""
    from api.routers.item_events import (
        quarantine_in, quarantine_release,
        QuarantineInRequest, QuarantineReleaseRequest,
    )
    from api.services import product_cost, writeoff_itc

    db = env["db"]
    db.get_collection("products").insert_one({"product_id": "P-FRAME", "cost_price": 1500.0})
    env["add_unit"]("U-DMG")
    _run(quarantine_in("U-DMG", QuarantineInRequest(reason="DEFECTIVE"), _MANAGER))
    damage = QuarantineReleaseRequest(disposition="DAMAGE")
    _run(quarantine_release("U-DMG", damage, _ADMIN))
    shrink = db.get_collection("stock_shrinkage")
    assert [(r["source"], r["store_id"], r["shrinkage_value"]) for r in shrink.find({})] == [
        ("QUARANTINE_DAMAGE", "S-A", 1500.0)]
    _run(quarantine_release("U-DMG", damage, _ADMIN))  # pressed again
    assert len(list(shrink.find({}))) == 1
    assert product_cost.stock_loss_by(db, "store_id") == {"S-A": 1500.0}

    unit = db.get_collection("stock_units").find_one({"stock_id": "U-DMG"})
    writeoff_itc.undo_writeoff(db, unit)
    writeoff_itc.undo_writeoff(db, unit)
    rows = list(shrink.find({}))
    assert [(r["source"], r["shrinkage_value"]) for r in rows] == [
        ("QUARANTINE_DAMAGE", 1500.0), ("QUARANTINE_DAMAGE_UNDONE", -1500.0)]
    assert product_cost.stock_loss_by(db, "store_id") == {"S-A": 0.0}


def test_a_damage_write_off_whose_loss_line_fails_is_booked_by_the_press_again_on_the_damage_day(
    env, monkeypatch
):
    """D162 failure then retry. The first DAMAGE press moves the piece but its
    stock-loss row does not save: 500, the piece DAMAGED, no row. The press
    again writes ONE row dated on the DAMAGE event's day -- not the retry
    day; a third press adds nothing."""
    from datetime import datetime
    from fastapi import HTTPException
    from api.routers.item_events import (
        quarantine_in, quarantine_release,
        QuarantineInRequest, QuarantineReleaseRequest,
    )
    from api.services import product_cost

    db = env["db"]
    db.get_collection("products").insert_one({"product_id": "P-FRAME", "cost_price": 1500.0})
    env["add_unit"]("U-DMG2")
    _run(quarantine_in("U-DMG2", QuarantineInRequest(reason="DEFECTIVE"), _MANAGER))
    damage = QuarantineReleaseRequest(disposition="DAMAGE")
    real = product_cost.book_stock_loss

    def loss_store_down(*a, **k):
        raise RuntimeError("loss store down")

    monkeypatch.setattr(product_cost, "book_stock_loss", loss_store_down)
    with pytest.raises(HTTPException) as exc:
        _run(quarantine_release("U-DMG2", damage, _ADMIN))
    monkeypatch.setattr(product_cost, "book_stock_loss", real)
    assert exc.value.status_code == 500
    assert env["stock_repo"].find_by_id("U-DMG2")["status"] == "DAMAGED"
    shrink = db.get_collection("stock_shrinkage")
    assert list(shrink.find({})) == []

    (out,) = [e for e in _events(env, "U-DMG2") if e.get("to_state") == "DAMAGED"]
    out["at"] = datetime(2026, 11, 20, 6, 0)  # damaged days before the retry
    _run(quarantine_release("U-DMG2", damage, _ADMIN))
    (row,) = shrink.find({})
    assert (row["source"], row["store_id"], row["shrinkage_value"]) == ("QUARANTINE_DAMAGE", "S-A", 1500.0)
    assert row["written_off_at"] == "2026-11-20T06:00:00+00:00"
    assert product_cost.stock_loss_by(db, "store_id", from_day="2026-11-20", to_day="2026-11-20") == {"S-A": 1500.0}
    _run(quarantine_release("U-DMG2", damage, _ADMIN))  # a third press
    assert len(list(shrink.find({}))) == 1


def test_a_damaged_piece_re_quarantined_and_damaged_again_is_one_loss(env):
    """D162 residual (r3:0, r3:2). DAMAGED -> QUARANTINED through this door
    is the piece back from its write-off, as on the inventory door: its loss
    row is taken back then (one negative row). Damaged again it books one new
    row -- so one piece is ONE cost on the stock-loss line, never two."""
    from api.routers.item_events import (
        quarantine_in, quarantine_release,
        QuarantineInRequest, QuarantineReleaseRequest,
    )
    from api.services import product_cost

    db = env["db"]
    db.get_collection("products").insert_one({"product_id": "P-FRAME", "cost_price": 1500.0})
    env["add_unit"]("U-RE")
    damage = QuarantineReleaseRequest(disposition="DAMAGE")
    _run(quarantine_in("U-RE", QuarantineInRequest(reason="DEFECTIVE"), _MANAGER))
    _run(quarantine_release("U-RE", damage, _ADMIN))
    _run(quarantine_in("U-RE", QuarantineInRequest(reason="DEFECTIVE"), _MANAGER))
    assert product_cost.stock_loss_by(db, "store_id") == {"S-A": 0.0}  # back from its write-off
    _run(quarantine_release("U-RE", damage, _ADMIN))
    _run(quarantine_release("U-RE", damage, _ADMIN))  # pressed again
    assert env["stock_repo"].find_by_id("U-RE")["status"] == "DAMAGED"
    rows = list(db.get_collection("stock_shrinkage").find({}))
    assert sorted((r["source"], r["shrinkage_value"]) for r in rows) == [
        ("QUARANTINE_DAMAGE", 1500.0), ("QUARANTINE_DAMAGE", 1500.0), ("QUARANTINE_DAMAGE_UNDONE", -1500.0)]
    assert product_cost.stock_loss_by(db, "store_id") == {"S-A": 1500.0}


def test_a_damaged_piece_whose_loss_undo_failed_elsewhere_is_one_loss_when_damaged_again(env):
    """D162 residual (r3:2). A door moved the piece out of DAMAGED but its
    loss undo did not save (inventory/quarantine.py writes the status first).
    The next DAMAGE takes the open row back before booking its own: still one
    cost, and a press again adds nothing."""
    from api.routers.item_events import (
        quarantine_in, quarantine_release,
        QuarantineInRequest, QuarantineReleaseRequest,
    )
    from api.services import product_cost

    db = env["db"]
    db.get_collection("products").insert_one({"product_id": "P-FRAME", "cost_price": 1500.0})
    env["add_unit"]("U-ORPH")
    damage = QuarantineReleaseRequest(disposition="DAMAGE")
    _run(quarantine_in("U-ORPH", QuarantineInRequest(reason="DEFECTIVE"), _MANAGER))
    _run(quarantine_release("U-ORPH", damage, _ADMIN))
    # Re-quarantined by a door whose loss undo failed: status moved, row open.
    db.get_collection("stock_units").update_one({"stock_id": "U-ORPH"}, {"$set": {"status": "QUARANTINED"}})
    _run(quarantine_release("U-ORPH", damage, _ADMIN))
    _run(quarantine_release("U-ORPH", damage, _ADMIN))
    assert len(list(db.get_collection("stock_shrinkage").find({}))) == 3
    assert product_cost.stock_loss_by(db, "store_id") == {"S-A": 1500.0}


# ---------------------------------------------------------------------------
# D162 residual p3f2: the DAMAGE write-off is finished from stored state. The
# ledger door stamps the unit (status + last_event_seq) and inserts its row
# after, fail-soft -- so the move can save without its row, or without its
# acknowledgement. Either way the piece is ONE loss, with its row on record.
# ---------------------------------------------------------------------------


def _quarantined(env, sid):
    """A 1500-cost piece set aside in quarantine through the ledger door."""
    from api.routers.item_events import quarantine_in, QuarantineInRequest

    products = env["db"].get_collection("products")
    if not products.find_one({"product_id": "P-FRAME"}):
        products.insert_one({"product_id": "P-FRAME", "cost_price": 1500.0})
    env["add_unit"](sid)
    _run(quarantine_in(sid, QuarantineInRequest(reason="DEFECTIVE"), _MANAGER))


def _damage_books(env, sid):
    """As stored: (status, '-> DAMAGED' ledger rows, loss rows, stock loss)."""
    from api.services import product_cost

    db = env["db"]
    return (env["stock_repo"].find_by_id(sid)["status"],
            len([e for e in _events(env, sid) if e.get("to_state") == "DAMAGED"]),
            sorted((r["source"], r["shrinkage_value"])
                   for r in db.get_collection("stock_shrinkage").find({"stock_id": sid})),
            product_cost.stock_loss_by(db, "store_id"))


def _fail_damage_rows(env, monkeypatch, times, to_state="DAMAGED"):
    """The ledger insert of a '-> DAMAGED' (or `to_state`) row fails `times` times."""
    events = env["db"].get_collection("item_events")
    real, fired = events.insert_one, []

    def insert_one(doc, *a, **k):
        if doc.get("to_state") == to_state and len(fired) < times:
            fired.append(1)
            raise RuntimeError("ledger insert failed")
        return real(doc, *a, **k)

    monkeypatch.setattr(events, "insert_one", insert_one)
    return fired


_ONE_LOSS = ("DAMAGED", 1, [("QUARANTINE_DAMAGE", 1500.0)], {"S-A": 1500.0})


def test_a_damage_whose_move_saved_without_its_acknowledgement_is_one_loss(env, monkeypatch):
    """Codex's DEC05-TALLY-01 schedule on the damage door: the status write
    lands, its acknowledgement is lost (record_event answers None). The
    press does NOT answer 'not quarantined' over a DAMAGED piece: it
    restores the move's ledger row once and books the loss once. Pressing
    Damage again adds nothing."""
    from api.routers.item_events import quarantine_release, QuarantineReleaseRequest

    _quarantined(env, "U-ACK")
    units = env["db"].get_collection("stock_units")
    real, fired = units.find_one_and_update, []

    def lost_ack(filter, update, **kw):
        out = real(filter, update, **kw)
        if (update.get("$set") or {}).get("status") == "DAMAGED" and not fired:
            fired.append(1)
            raise RuntimeError("AutoReconnect: acknowledgement lost")
        return out

    monkeypatch.setattr(units, "find_one_and_update", lost_ack)
    damage = QuarantineReleaseRequest(disposition="DAMAGE")
    out = _run(quarantine_release("U-ACK", damage, _ADMIN))
    assert fired and out["message"] == "Quarantine released (DAMAGE)"
    assert _damage_books(env, "U-ACK") == _ONE_LOSS
    unit = units.find_one({"stock_id": "U-ACK"})
    (row,) = [e for e in _events(env, "U-ACK") if e.get("to_state") == "DAMAGED"]
    assert out["event"]["event_id"] == row["event_id"]
    assert (row["event_type"], row["from_state"], row["source_id"], row["payload"]) == (
        "quarantine.out", "QUARANTINED", f"damage-seq:{unit['last_event_seq']}",
        {"disposition": "DAMAGE", "recovered": True, "recovered_by": "adm-1"})
    (loss,) = env["db"].get_collection("stock_shrinkage").find({})
    assert loss["line_key"] == f"damage:{row['event_id']}"
    assert unit.get("quarantine_press") is None  # the claim is released
    audits = len(_audit(env))
    for _ in range(2):  # pressed again, twice
        assert _run(quarantine_release("U-ACK", damage, _ADMIN))["message"] == "Already written off as damaged"
    assert _damage_books(env, "U-ACK") == _ONE_LOSS and len(_audit(env)) == audits


@pytest.mark.parametrize("damaged_before", [False, True])
def test_a_damage_whose_ledger_row_did_not_save_is_restored_and_booked_once(env, monkeypatch, damaged_before):
    """The ledger insert of the DAMAGE move fails (record_event only logs
    it): the press restores the row and books the loss against it -- never a
    200 with an event that was never stored and no loss. damaged_before: the
    piece was damaged and set aside again once, so an OLDER damage row is on
    record; the loss is booked against the NEW damage, not netted to nothing
    against the old one."""
    from api.routers.item_events import (
        quarantine_in, quarantine_release, QuarantineInRequest, QuarantineReleaseRequest,
    )

    damage = QuarantineReleaseRequest(disposition="DAMAGE")
    _quarantined(env, "U-ROW")
    old = []
    if damaged_before:
        _run(quarantine_release("U-ROW", damage, _ADMIN))
        _run(quarantine_in("U-ROW", QuarantineInRequest(reason="DEFECTIVE"), _MANAGER))
        old = [("QUARANTINE_DAMAGE", 1500.0), ("QUARANTINE_DAMAGE_UNDONE", -1500.0)]
    fired = _fail_damage_rows(env, monkeypatch, 1)
    out = _run(quarantine_release("U-ROW", damage, _ADMIN))
    want = ("DAMAGED", len(old) // 2 + 1, sorted(old + [("QUARANTINE_DAMAGE", 1500.0)]), {"S-A": 1500.0})
    assert fired and _damage_books(env, "U-ROW") == want
    stored = max((e for e in _events(env, "U-ROW") if e.get("to_state") == "DAMAGED"),
                 key=lambda e: e["event_seq"])
    # The answer carries the row that is stored, and the open loss row is its.
    assert out["event"]["event_id"] == stored["event_id"] and stored["payload"]["recovered"] is True
    shrink = env["db"].get_collection("stock_shrinkage")
    open_rows = [r["line_key"] for r in shrink.find({"source": "QUARANTINE_DAMAGE"})
                 if not shrink.find_one({"line_key": f"undo:{r['line_key']}"})]
    assert open_rows == [f"damage:{stored['event_id']}"]
    _run(quarantine_release("U-ROW", damage, _ADMIN))  # pressed again
    assert _damage_books(env, "U-ROW") == want


def test_a_damage_whose_ledger_row_cannot_be_restored_is_a_500_the_press_again_finishes(env, monkeypatch):
    """The row fails to save AND to be restored: a 500 that names the press
    that finishes it (never a silent 200). That press -- the 'Already written
    off' branch, working from the DAMAGED unit alone -- restores the row and
    books the loss once; a third press adds nothing."""
    from fastapi import HTTPException
    from api.routers.item_events import quarantine_release, QuarantineReleaseRequest

    _quarantined(env, "U-TWICE")
    _fail_damage_rows(env, monkeypatch, 2)
    damage = QuarantineReleaseRequest(disposition="DAMAGE")
    with pytest.raises(HTTPException) as exc:
        _run(quarantine_release("U-TWICE", damage, _ADMIN))
    assert exc.value.status_code == 500 and "Press Damage again" in exc.value.detail
    assert _damage_books(env, "U-TWICE") == ("DAMAGED", 0, [], {})
    assert _run(quarantine_release("U-TWICE", damage, _ADMIN))["message"] == "Already written off as damaged"
    assert _damage_books(env, "U-TWICE") == _ONE_LOSS
    _run(quarantine_release("U-TWICE", damage, _ADMIN))
    assert _damage_books(env, "U-TWICE") == _ONE_LOSS


@pytest.mark.parametrize("fault", ["lost-ack", "no-row", "no-row-twice"])
@pytest.mark.parametrize("disp, target", [("RESTOCK", "AVAILABLE"), ("RTV", "RTV")])
def test_a_release_whose_move_saved_without_its_row_or_acknowledgement_is_recorded_once(
        env, monkeypatch, disp, target, fault):
    """Residual p3f2-r2, the DAMAGE door's sibling: a RESTOCK / RTV whose
    status write lands but loses its acknowledgement, or whose ledger row
    does not save (a set-aside customer-returned piece's sale cost comes
    back on that row). The press answers the release -- never 'not
    quarantined' over a piece it moved, never a silent 200 with no row --
    with ONE quarantine.out row restored, keyed by the stamp and dated when
    the move happened. no-row-twice: the row fails to save AND to be
    restored: a 500 that names the press, which finishes it. Pressing again
    after that is a plain 409 that adds nothing."""
    from fastapi import HTTPException
    from api.routers.item_events import quarantine_release, QuarantineReleaseRequest

    _quarantined(env, "U-REL")
    units = env["db"].get_collection("stock_units")
    req = QuarantineReleaseRequest(disposition=disp)
    if fault == "lost-ack":
        real, fired = units.find_one_and_update, []

        def lost_ack(filter, update, **kw):
            out = real(filter, update, **kw)
            if (update.get("$set") or {}).get("status") == target and not fired:
                fired.append(1)
                raise RuntimeError("AutoReconnect: acknowledgement lost")
            return out
        monkeypatch.setattr(units, "find_one_and_update", lost_ack)
    else:
        fired = _fail_damage_rows(env, monkeypatch, 2 if fault == "no-row-twice" else 1, to_state=target)

    def outs():
        return [e for e in _events(env, "U-REL") if e.get("event_type") == "quarantine.out"]
    if fault == "no-row-twice":
        with pytest.raises(HTTPException) as exc:
            _run(quarantine_release("U-REL", req, _MANAGER))
        assert exc.value.status_code == 500 and f"Press {disp.title()} again" in exc.value.detail
        assert units.find_one({"stock_id": "U-REL"})["status"] == target and outs() == []
    out = _run(quarantine_release("U-REL", req, _MANAGER))
    assert fired and out["message"] == f"Quarantine released ({disp})"
    unit = units.find_one({"stock_id": "U-REL"})
    assert unit["status"] == target and unit.get("quarantine_press") is None
    (row,) = outs()
    assert (row["from_state"], row["to_state"], row["source_id"], row["payload"]["recovered"]) == (
        "QUARANTINED", target, f"{disp.lower()}-seq:{unit['last_event_seq']}", True)
    assert out["event"]["event_id"] == row["event_id"]
    assert row["at"] == unit["last_event_at"]  # dated when the move happened, not when restored
    for _ in range(2):  # pressed again: a plain 409, nothing added
        with pytest.raises(HTTPException) as again:
            _run(quarantine_release("U-REL", req, _MANAGER))
        assert again.value.status_code == 409
    assert len(outs()) == 1


def test_a_released_piece_whose_row_is_on_record_is_never_given_a_second(env):
    """Control: a RESTOCK that saved normally, pressed again, is a plain 409
    (its stamp has its row); a piece AVAILABLE whose stamp has no row but
    whose ledger does not end in QUARANTINED (it never left quarantine
    unrecorded) gets no quarantine.out row either."""
    from fastapi import HTTPException
    from api.routers.item_events import quarantine_release, QuarantineReleaseRequest

    req = QuarantineReleaseRequest(disposition="RESTOCK")
    _quarantined(env, "U-OK")
    _run(quarantine_release("U-OK", req, _MANAGER))
    env["add_unit"]("U-LOOSE", last_event_seq=999)
    for sid in ("U-OK", "U-LOOSE"):
        rows = len(_events(env, sid))
        with pytest.raises(HTTPException) as again:
            _run(quarantine_release(sid, req, _MANAGER))
        assert again.value.status_code == 409 and len(_events(env, sid)) == rows


@pytest.mark.parametrize("stamped", [False, True])
def test_a_piece_damaged_outside_the_ledger_still_books_nothing(env, stamped):
    """Control: a piece DAMAGED before / outside the ledger has no dated
    damage to book against -- no stamp at all, or a stamp whose row exists
    (its quarantine). Pressing Damage restores no row and books no loss."""
    from api.routers.item_events import quarantine_release, QuarantineReleaseRequest

    if stamped:
        _quarantined(env, "U-OLD")
        env["db"].get_collection("stock_units").update_one(
            {"stock_id": "U-OLD"}, {"$set": {"status": "DAMAGED"}})
    else:
        env["add_unit"]("U-OLD", status="DAMAGED")
    rows = len(_events(env, "U-OLD"))
    out = _run(quarantine_release("U-OLD", QuarantineReleaseRequest(disposition="DAMAGE"), _ADMIN))
    assert out["message"] == "Already written off as damaged"
    assert _damage_books(env, "U-OLD") == ("DAMAGED", 0, [], {}) and len(_events(env, "U-OLD")) == rows


def test_a_store_manager_cannot_write_off_a_quarantined_piece_as_damaged(env):
    """Owner ruling 2026-08-25: a write-off is ADMIN / SUPERADMIN only, at
    every value. Releasing a quarantined piece as DAMAGE takes it off the
    books -- a manager gets 403 and the piece stays quarantined."""
    from fastapi import HTTPException
    from api.routers.item_events import (
        quarantine_in, quarantine_release,
        QuarantineInRequest, QuarantineReleaseRequest,
    )

    env["add_unit"]("U7-MGR")
    _run(quarantine_in("U7-MGR", QuarantineInRequest(reason="DEFECTIVE"), _MANAGER))
    with pytest.raises(HTTPException) as exc:
        _run(quarantine_release(
            "U7-MGR", QuarantineReleaseRequest(disposition="DAMAGE"), _MANAGER))
    assert exc.value.status_code == 403
    assert env["stock_repo"].find_by_id("U7-MGR")["status"] == "QUARANTINED"
    assert [r["event_type"] for r in _events(env, "U7-MGR")] == ["quarantine.in"]


# ===========================================================================
# 6. Serial-bind reconciles with the EXISTING serial_numbers collection
# ===========================================================================


def test_serial_bind_reconciles_with_serial_numbers(env):
    from api.routers.item_events import serial_bind, SerialBindRequest

    env["add_unit"]("U8")
    out = _run(serial_bind("U8", SerialBindRequest(serial="SN-001"), _MANAGER))
    assert out["serial"] == "SN-001"
    # 1) projected onto stock_units.serial (not a parallel store)
    assert env["stock_repo"].find_by_id("U8")["serial"] == "SN-001"
    # 2) bridged into the EXISTING serial_numbers collection
    sn = env["db"].get_collection("serial_numbers").find_one({"serial_number": "SN-001"})
    assert sn is not None
    assert sn["stock_id"] == "U8"
    assert sn["status"] == "IN_STOCK"
    # 3) a serial.bind ledger event was recorded
    binds = [r for r in _events(env, "U8") if r["event_type"] == "serial.bind"]
    assert len(binds) == 1
    assert binds[0]["serial"] == "SN-001"


def test_serial_bind_duplicate_in_store_409(env):
    from fastapi import HTTPException
    from api.routers.item_events import serial_bind, SerialBindRequest

    env["add_unit"]("U9a")
    env["add_unit"]("U9b")
    _run(serial_bind("U9a", SerialBindRequest(serial="SN-DUP"), _MANAGER))
    with pytest.raises(HTTPException) as exc:
        _run(serial_bind("U9b", SerialBindRequest(serial="SN-DUP"), _MANAGER))
    assert exc.value.status_code == 409


# ===========================================================================
# 7. Base-Bank replenishment math + E2 STORE > GLOBAL hierarchy
# ===========================================================================


def test_replenishment_math_and_power_snap(env):
    from api.routers.item_events import upsert_base_bank, replenishment, BaseBankUpsert

    # base_bank 10 at READERS cell "+2.00" for S-A.
    _run(upsert_base_bank(
        BaseBankUpsert(store_id="S-A", grid="READERS", cell_key="2", base_bank=10), _MANAGER))
    # Stock 6 sellable readers at +2.00 (power snaps via format_power).
    for i in range(6):
        env["add_unit"](f"R{i}", product_id="P-READER", power=2.0)
    # A quarantined reader at the same cell must NOT count.
    env["add_unit"]("Rq", product_id="P-READER", power=2.0, status="QUARANTINED")

    out = _run(replenishment(store_id="S-A", grid="READERS", current_user=_MANAGER))
    cells = {c["cell_key"]: c for c in out["items"]}
    assert "+2.00" in cells  # snapped to the normalised form
    c = cells["+2.00"]
    assert c["base_bank"] == 10
    assert c["in_hand"] == 6
    assert c["required"] == 4


def test_base_bank_pure_helper_signed_required():
    from api.services.item_events import build_replenishment, required_qty

    assert required_qty(10, 6) == 4
    assert required_qty(5, 8) == -3  # overstock (signed)
    rows = build_replenishment([{"cell_key": "+1.00", "base_bank": 4, "in_hand": 4}])
    assert rows[0]["required"] == 0


def test_e2_scope_hierarchy_store_beats_global(env):
    """STORE override beats GLOBAL; a store with no STORE target falls back to
    GLOBAL (E2 STORE > ENTITY > GLOBAL)."""
    db = env["db"]
    coll = db.get_collection("base_bank_targets")
    # GLOBAL target for "+3.00" = 8; STORE-S2 override for the same cell = 5.
    coll.insert_one({"target_id": "g1", "scope": "GLOBAL", "grid": "READERS",
                     "cell_key": "+3.00", "base_bank": 8})
    coll.insert_one({"target_id": "s2", "scope": "STORE", "store_id": "S2",
                     "grid": "READERS", "cell_key": "+3.00", "base_bank": 5})

    from api.routers.item_events import replenishment
    _ADMIN_S2 = {**_ADMIN, "active_store_id": "S2"}
    out2 = _run(replenishment(store_id="S2", grid="READERS", current_user=_ADMIN_S2))
    c2 = {c["cell_key"]: c for c in out2["items"]}["+3.00"]
    assert c2["base_bank"] == 5  # STORE wins

    out3 = _run(replenishment(store_id="S3", grid="READERS", current_user=_ADMIN))
    c3 = {c["cell_key"]: c for c in out3["items"]}["+3.00"]
    assert c3["base_bank"] == 8  # GLOBAL fallback


# ===========================================================================
# 8. Legacy colour-flag / lowercase status canonicalises onto the enum
# ===========================================================================


def test_lowercase_legacy_status_canonicalises_and_quarantines(env):
    from api.routers.item_events import quarantine_in, QuarantineInRequest
    from api.services import item_events as ie

    assert ie.canonical_state("available") == ie.StockState.AVAILABLE
    assert ie.canonical_state("in_stock") == ie.StockState.AVAILABLE
    assert ie.canonical_state("QUARANTINED") == ie.StockState.QUARANTINED

    # A unit minted with the legacy lowercase "available" still quarantines: the
    # CAS accepts the lowercase variant, and -- the intent -- NO item_events row
    # carries a raw colour/lowercase string. The router canonicalises the source
    # state before recording, so both from_state and to_state are canonical enum
    # values (never "available").
    env["add_unit"]("U10", status="available")
    _run(quarantine_in("U10", QuarantineInRequest(reason="DEFECTIVE"), _MANAGER))
    assert env["stock_repo"].find_by_id("U10")["status"] == "QUARANTINED"
    row = _events(env, "U10")[0]
    assert row["to_state"] == "QUARANTINED"
    assert row["from_state"] == "AVAILABLE"  # canonicalised; no raw lowercase in the ledger
    assert row["from_state"] not in ("available", "in_stock", "IN_STOCK")


@pytest.mark.parametrize(
    "shape",
    ["Available", " AVAILABLE ", "In_Stock", "AVAILABLE\n", None, "<missing>"],
    ids=["title case", "padded", "In_Stock", "trailing newline", "null status",
         "no status field"],
)
def test_a_unit_every_reader_counts_as_on_hand_can_be_transitioned(env, shape):
    """Round-3 item J: the CAS guard was a hand-typed variant list 250 lines
    below `status_spellings` in the file that OWNS the spelling rule, so a
    Title-case / padded / status-less unit was on hand to every reader yet
    could never be transitioned by the ledger at all. The guard now asks
    the shared rule (status_match / on_hand_match)."""
    from api.services import item_events as ie

    sid = "UJ-1"
    if shape == "<missing>":
        env["db"].get_collection("stock_units").insert_one(
            {"stock_id": sid, "product_id": "P-J", "store_id": "S-A",
             "barcode": f"BC-{sid}", "quantity": 1}  # deliberately NO status
        )
    else:
        env["add_unit"](sid, product_id="P-J", status=shape)
    assert ie.is_on_hand(None if shape in (None, "<missing>") else shape), (
        "test precondition: every reader calls this unit on hand"
    )

    ev = ie.record_event(
        env["db"],
        event_type=ie.ItemEventType.SELL,
        actor_id="u-test",
        stock_id=sid,
        from_state=ie.StockState.AVAILABLE,
        to_state=ie.StockState.SOLD,
        source_type="order",
        source_id="ORD-J",
    )
    assert ev is not None, (
        f"a unit stored as {shape!r} is on hand to every reader, so the "
        "ledger must be able to transition it -- the CAS refused"
    )
    assert env["stock_repo"].find_by_id(sid)["status"] == "SOLD"


def test_a_lowercase_reserved_unit_can_be_released(env):
    """The same rule for the non-AVAILABLE guard: a RESERVED unit stored in
    the legacy lowercase shape must still release."""
    from api.services import item_events as ie

    env["add_unit"]("UJ-2", product_id="P-J", status="reserved")
    ev = ie.record_event(
        env["db"],
        event_type=ie.ItemEventType.RELEASE,
        actor_id="u-test",
        stock_id="UJ-2",
        from_state=ie.StockState.RESERVED,
        to_state=ie.StockState.AVAILABLE,
    )
    assert ev is not None
    assert env["stock_repo"].find_by_id("UJ-2")["status"] == "AVAILABLE"


def test_the_cas_still_loses_to_a_racing_writer_under_the_shared_rule(env):
    """Widening the guard to the shared spellings must NOT widen it past the
    from_state: a unit already SOLD stays untransitionable, so exactly one of
    two concurrent sells can ever win."""
    from api.services import item_events as ie

    env["add_unit"]("UJ-3", product_id="P-J", status="SOLD")
    ev = ie.record_event(
        env["db"],
        event_type=ie.ItemEventType.SELL,
        actor_id="u-test",
        stock_id="UJ-3",
        from_state=ie.StockState.AVAILABLE,
        to_state=ie.StockState.SOLD,
        enforce_transition=False,  # reach the CAS itself, not the legal gate
    )
    assert ev is None, "the CAS matched a unit that was not in from_state"


# ===========================================================================
# 9. On-hand rollup excludes every non-sellable status
# ===========================================================================


def test_on_hand_rollup_excludes_all_non_sellable(env):
    from api.routers.inventory import _on_hand_by_product

    for i, st in enumerate(["QUARANTINED", "UNDER_AUDIT", "BLIND_COUNT",
                            "TRANSFERRED", "SOLD", "VOID", "DAMAGED", "RTV"]):
        env["add_unit"](f"X{i}", product_id="P-EXC", status=st)
    rollup = _on_hand_by_product(env["db"], ["P-EXC"], store_id="S-A")
    assert rollup.get("P-EXC", 0) == 0
    # find_available also returns 0 for the product.
    assert env["stock_repo"].find_available("P-EXC", "S-A") == 0
