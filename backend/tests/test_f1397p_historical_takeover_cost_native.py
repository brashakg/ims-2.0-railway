"""F-1397-P (decision D140's follow-up; D64(b), D65, D129(1), D134): on a
HISTORICAL (imported) order, Goods back only -- the refund's line was NOT
restocked by Shopify, so only Goods back brings its cost back.

Press A books the order line and raises the stock-in task, then stalls past
the 120 s takeover window while still alive; press B takes the row over and
finds nothing left to book; A's late stamp (with booked_lines) misses on its
own mark. D140 recorded the P&L then giving back NO cost for that line.

Measured on main 5cc4a1b8 (native Mongo, this schedule): NOT reproduced. B
does not stamp a release: its cap leaves the line with no unit to book, so
its booking is empty (held == [], not None) and it stamps the row APPLIED
with booked_lines []. The P&L then dates the un-pressed part of the line's
mark at max(note, Goods back) -- the same date booked_lines would give it --
and gives the cost back exactly once. These tests pin that: one stamp, one
stock-in task, the cost once (never zero, never twice), through a later
press and the sweep; and a booking the confirm's own stock step made is
never re-dated as a Goods back press.

REPRODUCED on main 5cc4a1b8 (native Mongo, this file and a probe on a lane2
clone): the sibling where B's own run FAILS after its takeover, so B releases
the row. A wakes; its stamp, matched on its own mark, misses; the row reads
"never pressed" while A's booking and stock-in task stand; the sweep skips a
released row; the P&L gave back 0.0 (not 600) for the line until a person
pressed again. Fixed: A records its press on a row that is released and
unstamped; on a row another press holds (its taker still running, which may
yet release it) A keeps its own record beside that press's claim
(goods_booked), never in its stamp. The P&L reads both, capped at the line's
mark: the cost comes back once in either order.

NATIVE Mongo (the app's index set): CI's mongo service; locally
IMS_NATIVE_MONGO_URL (a throwaway ims_claude_* database, dropped after).
Deterministic in-process schedule: A's stall is B's whole press, run from
inside A right after A's task is raised. No emoji (cp1252).
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from api.routers import returns as R  # noqa: E402
from api.routers.finance._shared import customer_return_adjustments  # noqa: E402
from api.services import shopify_refund as SR  # noqa: E402
from tests.test_d122_booked_pieces_native import _review, _row  # noqa: E402
from tests.test_d122_taken_over_step_native import RF, _booked, _refund_record, _stock_in_tasks  # noqa: E402
from tests.test_return_retry_race_native import OID, RID, STORE, native  # noqa: E402,F401 -- fixture

NOTE_AT = "2026-11-10T05:00:00+00:00"


def _goods_back_only_historical(db, confirm_applied=False):
    """The confirm booked the money (a COMPLETED credit note, its line not
    restocked by Shopify); the frame costs 600 at sale."""
    _refund_record(db, units=(), historical=True)
    db.orders.update_one({"order_id": OID}, {"$set": {
        "status": "DELIVERED", "items.0.quantity": 2, "items.0.cost_at_sale": 600.0, "items.0.item_type": "FRAME",
        "items.0.taxable_value": 1904.76, "items.0.gst_rate": 5.0, "items.0.item_total": 2000.0}})
    db.returns.update_one({"return_id": RID}, {"$set": {
        "created_at": NOTE_AT, "items.0.restock": False, "restock_applied": confirm_applied,
        "gst_breakup": {"gross": 1000.0, "taxable": 952.38, "tax": 47.62}}})
    return _review(db)


def _cost_back(db):
    return round(sum(r["cogs_reversal"] for r in customer_return_adjustments(db, {}).values()), 2)


@pytest.mark.parametrize("confirm_applied", [False, True])
def test_a_historical_goods_back_taken_over_from_a_live_stalled_press_gives_its_cost_back_once(
        native, monkeypatch, confirm_applied):
    row = _goods_back_only_historical(native, confirm_applied)
    assert _cost_back(native) == 0.0  # nothing came back yet
    real, real_stale, seen = SR.raise_stock_in_task, R._step_stale, {}

    def stalls_after_its_task(*a, **k):
        out = real(*a, **k)
        if not seen:
            seen["a_task"] = out.get("stock_in_task")
            # A stalls past the takeover window (alive): B presses and takes
            # the row over.
            monkeypatch.setattr(R, "_step_stale", lambda *_a, **_k: True)
            seen["b"] = SR.goods_back(native, _row(native), user_id="u2")
            monkeypatch.setattr(R, "_step_stale", real_stale)  # the window is A's own again
        return out

    monkeypatch.setattr(SR, "raise_stock_in_task", stalls_after_its_task)
    a = SR.goods_back(native, row, user_id="u1")  # A wakes: its stamp misses on its mark
    assert seen["a_task"] and seen["b"]["status"] == "stock_in", seen
    assert a["status"] == "stock_in", a
    stamp = _row(native)["goods_restock"]
    assert stamp and stamp["restock_applied"] is True, _row(native)  # B's stamp: never a release
    for _ in range(2):  # an identical press, the sweep: nothing more
        assert SR.goods_back(native, _row(native), user_id="u3")["status"] == "duplicate"
        assert SR.finish_stopped_goods_back(native) == 0
        assert [t["status"] for t in _stock_in_tasks(native)] == ["OPEN"]
        assert _booked(native) == (1.0, 1.0) and native.stock_units.count_documents({}) == 0
        assert _cost_back(native) == 600.0  # once: never zero, never twice
        assert native.credit_note_ledger.count_documents({}) == 0  # no money moved here


def test_a_historical_goods_back_whose_task_was_not_saved_is_recorded_by_the_next_press(native, monkeypatch):
    """The sibling with no stall: A books and its task insert fails (A
    releases the row, the booking stays: D129(1)). The next press raises A's
    task under A's fixed id, finds nothing left, and stamps the row applied:
    the cost comes back once."""
    row = _goods_back_only_historical(native)
    real, seen = SR.raise_stock_in_task, {}

    def not_saved_once(*a, **k):
        if not seen:
            seen["failed"] = True
            return {"applied": False, "reason": "stock_in_task_not_saved"}
        return real(*a, **k)

    monkeypatch.setattr(SR, "raise_stock_in_task", not_saved_once)
    assert SR.goods_back(native, row, user_id="u1")["status"] == "not_restocked"
    assert _booked(native) == (1.0, 1.0) and not _stock_in_tasks(native) and _cost_back(native) == 0.0
    out = SR.goods_back(native, _row(native), user_id="u2")
    assert out["status"] == "stock_in" and _row(native)["goods_restock"]["restock_applied"] is True, out
    for _ in range(2):
        assert SR.goods_back(native, _row(native), user_id="u3")["status"] == "duplicate"
        assert [t["status"] for t in _stock_in_tasks(native)] == ["OPEN"]
        assert _booked(native) == (1.0, 1.0) and _cost_back(native) == 600.0


def test_a_confirms_own_booking_is_never_recorded_as_a_goods_back_press(native, monkeypatch):
    """Never twice / never re-dated: a booking the CONFIRM's stock step made
    (not a Goods back press) is not taken into Goods back's booked_lines --
    the P&L dates it at the note, as before."""
    row = _goods_back_only_historical(native)
    native.returns.update_one({"return_id": RID}, {"$set": {"items.0.restock": True}})
    assert R._retry_restock(RID, {"user_id": "u-race", "roles": ["SUPERADMIN"], "store_ids": [STORE],
                                  "active_store_id": STORE}, STORE)["restock_applied"] is True
    assert _booked(native) == (1.0, 1.0)
    out = SR.goods_back(native, row, user_id="u1")
    assert out["status"] != "stock_in" or not out.get("booked_lines"), out
    assert _cost_back(native) == 600.0  # once, dated at the note
    assert [t["status"] for t in _stock_in_tasks(native)] == ["OPEN"]
    assert RF  # the fixture's refund


def test_a_live_stalled_press_whose_taker_failed_and_released_still_records_its_booking(native, monkeypatch):
    """The reachable 'cost back zero' of D140: A books the line and raises
    the stock-in task, then stalls (alive); B takes the row over and its own
    run FAILS (the stock unreadable for a moment), so B releases the row.
    A wakes: its stamp, matched on its own mark, missed -- the row read
    'never pressed', the booking and the task stayed, the sweep never looks
    at a released row, and the P&L gave back NO cost for that line until a
    person happened to press again. Now A records its press on the released
    row (never on a row someone else holds): the cost comes back once, and a
    later press or the sweep adds nothing."""
    row = _goods_back_only_historical(native)
    real, real_stale, real_restock, seen = SR.raise_stock_in_task, R._step_stale, SR.restock_refund, {}

    def b_fails(*_a, **_k):
        raise SR.StockUnreadable("blip")

    def stalls_after_its_task(*a, **k):
        out = real(*a, **k)
        if not seen:
            seen["a_task"] = out.get("stock_in_task")
            monkeypatch.setattr(R, "_step_stale", lambda *_a, **_k: True)
            monkeypatch.setattr(SR, "restock_refund", b_fails)
            seen["b"] = SR.goods_back(native, _row(native), user_id="u2")
            monkeypatch.setattr(SR, "restock_refund", real_restock)
            monkeypatch.setattr(R, "_step_stale", real_stale)
            seen["after_b"] = dict(_row(native))
        return out

    monkeypatch.setattr(SR, "raise_stock_in_task", stalls_after_its_task)
    a = SR.goods_back(native, row, user_id="u1")
    assert seen["b"]["status"] == "not_restocked" and seen["after_b"].get("goods_back_at") is None, seen
    assert a["status"] == "stock_in" and a["booked_lines"], a
    assert _cost_back(native) == 600.0, (_cost_back(native), _row(native))  # main: 0.0, row released
    stamp = _row(native).get("goods_restock")
    assert stamp and stamp["restock_applied"] is True and _row(native)["goods_back_by"] == "u1", _row(native)
    for _ in range(2):  # an identical press, the sweep: nothing more
        assert SR.goods_back(native, _row(native), user_id="u3")["status"] == "duplicate"
        assert SR.finish_stopped_goods_back(native) == 0
        assert [t["status"] for t in _stock_in_tasks(native)] == ["OPEN"]
        assert _booked(native) == (1.0, 1.0)
        assert _cost_back(native) == 600.0  # once: never zero, never twice


def test_a_late_press_never_stamps_a_row_another_press_now_holds(native, monkeypatch):
    """The guard on the late stamp: B took the row over and released it, and
    C has claimed it before A wakes. A's late stamp lands on neither mark: C's
    press is C's own to stamp. C finds A's booking (nothing left to book) and
    records the press; the cost comes back once."""
    row = _goods_back_only_historical(native)
    real, real_stale, real_restock, seen = SR.raise_stock_in_task, R._step_stale, SR.restock_refund, {}

    def b_fails(*_a, **_k):
        raise SR.StockUnreadable("blip")

    def stalls_after_its_task(*a, **k):
        out = real(*a, **k)
        if not seen:
            monkeypatch.setattr(R, "_step_stale", lambda *_a, **_k: True)
            monkeypatch.setattr(SR, "restock_refund", b_fails)
            seen["b"] = SR.goods_back(native, _row(native), user_id="u2")
            monkeypatch.setattr(SR, "restock_refund", real_restock)
            monkeypatch.setattr(R, "_step_stale", real_stale)
            # C claims the released row and is still running when A wakes.
            native.shopify_refund_review.update_one(
                {"review_id": row["review_id"]}, {"$set": {"goods_back_at": "2026-01-01T00:00:00+00:00",
                                                          "goods_back_by": "u3"}})
        return out

    monkeypatch.setattr(SR, "raise_stock_in_task", stalls_after_its_task)
    assert SR.goods_back(native, row, user_id="u1")["status"] == "stock_in"
    held = _row(native)
    assert held.get("goods_restock") is None and held["goods_back_by"] == "u3", held  # C's, untouched
    # A's press is kept beside C's claim, never in it: its booking is real,
    # so its cost is back now (it read 0.0 until C finished -- or never, had C
    # released).
    assert [e["by"] for e in held.get("goods_booked") or []] == ["u1"], held
    assert _cost_back(native) == 600.0
    assert SR.finish_stopped_goods_back(native) == 1  # C stopped: the sweep finishes it
    assert _row(native)["goods_restock"]["restock_applied"] is True
    assert [t["status"] for t in _stock_in_tasks(native)] == ["OPEN"]
    assert _booked(native) == (1.0, 1.0) and _cost_back(native) == 600.0


def test_a_stalled_press_that_found_the_booking_already_made_still_records_its_press(native, monkeypatch):
    """Reviewer sibling of F-1397-P: press X books the line and its task
    save fails (X releases; the booking stays, D129(1)). Press A finds
    nothing left to book: it raises X's task (settle_bookings) and stamps
    APPLIED with booked_lines [] -- then stalls past the window; B takes the
    row over and its own run fails, so B releases. A wakes: its stamp misses.
    The late record was gated on a non-empty booked_lines, so nothing was
    recorded and the P&L gave back 0.0. A's press is recorded: cost once."""
    row = _goods_back_only_historical(native)
    real, real_stale, real_restock, seen = SR.raise_stock_in_task, R._step_stale, SR.restock_refund, {}

    def b_fails(*_a, **_k):
        raise SR.StockUnreadable("blip")

    def not_saved_then_stall(*a, **k):
        if not seen:
            seen["x_failed"] = True
            return {"applied": False, "reason": "stock_in_task_not_saved"}
        out = real(*a, **k)
        if "b" not in seen and out.get("stock_in_task"):
            monkeypatch.setattr(R, "_step_stale", lambda *_a, **_k: True)
            monkeypatch.setattr(SR, "restock_refund", b_fails)
            seen["b"] = SR.goods_back(native, _row(native), user_id="u2")
            monkeypatch.setattr(SR, "restock_refund", real_restock)
            monkeypatch.setattr(R, "_step_stale", real_stale)
        return out

    monkeypatch.setattr(SR, "raise_stock_in_task", not_saved_then_stall)
    assert SR.goods_back(native, row, user_id="u0")["status"] == "not_restocked"  # X: task not saved
    a = SR.goods_back(native, _row(native), user_id="u1")
    assert seen["b"]["status"] == "not_restocked", seen
    assert a["restock_applied"] is True and not a["booked_lines"], a
    assert _cost_back(native) == 600.0, (_cost_back(native), _row(native))  # before: 0.0
    for _ in range(2):  # an identical press, the sweep: nothing more
        SR.goods_back(native, _row(native), user_id="u3")
        assert SR.finish_stopped_goods_back(native) == 0
        assert [t["status"] for t in _stock_in_tasks(native)] == ["OPEN"]
        assert _booked(native) == (1.0, 1.0) and native.stock_units.count_documents({}) == 0
        assert _cost_back(native) == 600.0  # once: never zero, never twice


def test_a_stalled_press_that_wakes_while_its_taker_still_runs_keeps_its_cost_back(native, monkeypatch):
    """The reverse order (reviewer, D140): A books and raises its task, then
    stalls; B takes the row over and is STILL RUNNING when A wakes, so A's
    stamp misses and the row is B's. Then B's run fails and B releases the
    row. Before: nothing recorded A's press -- row released, sweep skips it,
    the P&L gave back 0.0. Now A's late press is recorded on the row whoever
    holds it (goods_booked): the cost comes back once, dated at A's press.
    Real threads on native Mongo; B is held inside its run by an Event."""
    import threading

    row = _goods_back_only_historical(native)
    real, real_stale, real_restock, seen = SR.raise_stock_in_task, R._step_stale, SR.restock_refund, {}
    entered, release = threading.Event(), threading.Event()

    def b_runs_then_fails(*_a, **_k):
        entered.set()
        assert release.wait(30)
        raise SR.StockUnreadable("blip")

    def b_press():
        seen["b"] = SR.goods_back(native, _row(native), user_id="u2")

    def stalls_after_its_task(*a, **k):
        out = real(*a, **k)
        if not seen:
            seen["a_task"] = out.get("stock_in_task")
            monkeypatch.setattr(R, "_step_stale", lambda *_a, **_k: True)
            monkeypatch.setattr(SR, "restock_refund", b_runs_then_fails)
            seen["thread"] = threading.Thread(target=b_press)
            seen["thread"].start()
            assert entered.wait(30)  # B holds the row and is inside its run
            monkeypatch.setattr(R, "_step_stale", real_stale)
        return out

    monkeypatch.setattr(SR, "raise_stock_in_task", stalls_after_its_task)
    a = SR.goods_back(native, row, user_id="u1")  # A wakes while B runs
    assert a["status"] == "stock_in" and a["booked_lines"], a
    assert _row(native)["goods_back_by"] == "u2"  # B's row, never overwritten by A
    release.set()
    seen["thread"].join(30)
    monkeypatch.setattr(SR, "restock_refund", real_restock)
    assert seen["b"]["status"] == "not_restocked" and _row(native).get("goods_back_at") is None, seen
    assert _cost_back(native) == 600.0, (_cost_back(native), _row(native))  # before: 0.0
    for _ in range(2):  # a later press, the sweep: nothing more
        SR.goods_back(native, _row(native), user_id="u3")
        assert SR.finish_stopped_goods_back(native) == 0
        assert [t["status"] for t in _stock_in_tasks(native)] == ["OPEN"]
        assert _booked(native) == (1.0, 1.0) and native.stock_units.count_documents({}) == 0
        assert _cost_back(native) == 600.0  # once: never zero, never twice


def test_a_late_press_that_booked_nothing_never_closes_a_row_whose_takers_booking_has_no_task(native, monkeypatch):
    """Reviewer schedule (must-fix on this PR): A claims, stalls; B takes the
    row over. A wakes and settles before B books (nothing to settle); B books
    the line and its stock-in task is NOT saved (insert and read-back both
    fail), so B releases the row and its booking stays (D129(1)); A's cap is
    then 0 -- A booked nothing, 'applied' with booked_lines []. A's late
    stamp took the released row as its own: the row read done ('duplicate'),
    the sweep skipped it, and B's frame never got its stock-in task. Now a
    released row is taken as a late press's stamp only when no booking of the
    refund lacks its task: the row stays pressable and the next press raises
    B's task under B's fixed id (one task, the cost once)."""
    row = _goods_back_only_historical(native)
    real_settle, real_task, real_stale, seen = SR.settle_bookings, SR.raise_stock_in_task, R._step_stale, {}

    def not_saved(*_a, **_k):
        return {"applied": False, "reason": "stock_in_task_not_saved"}

    def a_settles_then_b_runs(*a, **k):
        out = real_settle(*a, **k)
        if not seen:
            seen["a_settled"] = True
            monkeypatch.setattr(R, "_step_stale", lambda *_a, **_k: True)
            monkeypatch.setattr(SR, "raise_stock_in_task", not_saved)
            seen["b"] = SR.goods_back(native, _row(native), user_id="u2")
            monkeypatch.setattr(SR, "raise_stock_in_task", real_task)
            monkeypatch.setattr(R, "_step_stale", real_stale)
            seen["after_b"] = dict(_row(native))
        return out

    monkeypatch.setattr(SR, "settle_bookings", a_settles_then_b_runs)
    a = SR.goods_back(native, row, user_id="u1")
    assert seen["b"]["status"] == "not_restocked" and seen["after_b"].get("goods_back_at") is None, seen
    assert a["restock_applied"] is True and not a["booked_lines"], a
    assert _booked(native) == (1.0, 1.0) and not _stock_in_tasks(native)  # B's booking, no task
    assert _row(native).get("goods_restock") is None, _row(native)  # still pressable
    out = SR.goods_back(native, _row(native), user_id="u3")  # the next press raises B's task
    assert out["status"] == "stock_in" and _row(native)["goods_restock"]["restock_applied"] is True, out
    for _ in range(2):  # an identical press, the sweep: nothing more
        assert SR.goods_back(native, _row(native), user_id="u4")["status"] == "duplicate"
        assert SR.finish_stopped_goods_back(native) == 0
        assert [t["status"] for t in _stock_in_tasks(native)] == ["OPEN"]
        assert _booked(native) == (1.0, 1.0) and native.stock_units.count_documents({}) == 0
        assert _cost_back(native) == 600.0  # once: never zero, never twice
