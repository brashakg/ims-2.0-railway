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
