"""F-1397-Q (decision D154(1), D140's second route; D64(b), D64(c), D65):
on a HISTORICAL (imported) order, Goods back only -- the refund's line was
NOT restocked by Shopify, so only Goods back brings its cost back.

Before, the P&L gave such a line its cost back only from the review row's
own record of a press (goods_back_at / goods_restock / goods_booked). In
multi-fault orderings that record is never written, the row is released,
the hourly sweep never looks at a released row again, and the P&L gave back
ZERO for the line although its booking and its stock-in task stand:

* press A dies after its booking and stock-in task, its taker B fails;
* press A dies between its booking and its task (B raises A's task under
  A's fixed id, then fails);
* A wakes while its taker still runs and its own late record cannot be
  written, then B fails.

Now the P&L dates a historical booking from its STOCK-IN TASK (the one task
the booking raised, stock_in_ref of its run) when the review row carries no
landed record for it: the cost comes back once in every ordering, capped at
the order line's mark (never twice), and a later press never moves it to a
later month.

NATIVE Mongo (the app's index set): CI's mongo service; locally
IMS_NATIVE_MONGO_URL (a throwaway ims_claude_* database, dropped after).
No emoji (cp1252).
"""
from __future__ import annotations

import os
import sys
from datetime import datetime

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from api.routers import returns as R  # noqa: E402
from api.routers.finance._shared import customer_return_adjustments  # noqa: E402
from api.services import shopify_refund as SR  # noqa: E402
from tests.test_d122_booked_pieces_native import _row  # noqa: E402
from tests.test_d122_taken_over_step_native import Killed, _booked, _stock_in_tasks  # noqa: E402
from tests.test_f1397p_historical_takeover_cost_native import _cost_back, _goods_back_only_historical  # noqa: E402
from tests.test_return_retry_race_native import native  # noqa: E402,F401 -- fixture


def _b_takes_over_and_fails(db, monkeypatch, user="u2"):
    """B presses after the takeover window; its own run fails (the stock
    unreadable for a moment), so B releases the row."""
    real_stale, real_restock = R._step_stale, SR.restock_refund

    def fails(*_a, **_k):
        raise SR.StockUnreadable("blip")

    monkeypatch.setattr(R, "_step_stale", lambda *_a, **_k: True)
    monkeypatch.setattr(SR, "restock_refund", fails)
    try:
        return SR.goods_back(db, _row(db), user_id=user)
    finally:
        monkeypatch.setattr(SR, "restock_refund", real_restock)
        monkeypatch.setattr(R, "_step_stale", real_stale)


def _released_with_no_record(db):
    row = _row(db)
    return (row.get("goods_back_at") is None and row.get("goods_restock") is None
            and not row.get("goods_booked") and not row.get("goods_landed"))


def _a_dies_after_its_task(db, monkeypatch):
    row = _goods_back_only_historical(db)
    real = SR.raise_stock_in_task

    def task_then_die(*a, **k):
        real(*a, **k)
        raise Killed()

    monkeypatch.setattr(SR, "raise_stock_in_task", task_then_die)
    with pytest.raises(Killed):
        SR.goods_back(db, row, user_id="u1")
    monkeypatch.setattr(SR, "raise_stock_in_task", real)


def _settled_once(db, cost=600.0):
    """Every later door adds nothing: a later press, the sweep."""
    for _ in range(2):
        SR.goods_back(db, _row(db), user_id="u3")
        assert SR.finish_stopped_goods_back(db) == 0
        assert [t["status"] for t in _stock_in_tasks(db)] == ["OPEN"]
        assert _booked(db) == (1.0, 1.0) and db.stock_units.count_documents({}) == 0
        assert _cost_back(db) == cost  # once: never zero, never twice
        assert db.credit_note_ledger.count_documents({}) == 0  # no money moved here


def test_a_press_that_died_after_its_task_whose_taker_failed_gives_its_cost_back_once(native, monkeypatch):
    _a_dies_after_its_task(native, monkeypatch)
    assert len(_stock_in_tasks(native)) == 1 and _booked(native) == (1.0, 1.0)
    assert _b_takes_over_and_fails(native, monkeypatch)["status"] == "not_restocked"
    assert _released_with_no_record(native), _row(native)
    assert SR.finish_stopped_goods_back(native) == 0  # the sweep never picks a released row
    assert _cost_back(native) == 600.0, _row(native)  # main: 0.0
    _settled_once(native)


def test_a_press_that_died_between_its_booking_and_its_task_gives_its_cost_back_once(native, monkeypatch):
    """A dies after booking, before its task; B raises A's task under A's
    fixed id (settle_bookings) and then fails, releasing the row."""
    row = _goods_back_only_historical(native)
    real = SR.raise_stock_in_task

    def die_first(*_a, **_k):
        raise Killed()

    monkeypatch.setattr(SR, "raise_stock_in_task", die_first)
    with pytest.raises(Killed):
        SR.goods_back(native, row, user_id="u1")
    monkeypatch.setattr(SR, "raise_stock_in_task", real)
    assert _booked(native) == (1.0, 1.0) and not _stock_in_tasks(native)
    # B settles A's booking (raises its task), then its own booking step fails.
    real_hold = SR._hold_returned_qty

    def hold_fails(*_a, **_k):
        raise SR.StockUnreadable("blip")

    real_stale = R._step_stale
    monkeypatch.setattr(R, "_step_stale", lambda *_a, **_k: True)
    monkeypatch.setattr(SR, "_hold_returned_qty", hold_fails)
    b = SR.goods_back(native, _row(native), user_id="u2")
    monkeypatch.setattr(SR, "_hold_returned_qty", real_hold)
    monkeypatch.setattr(R, "_step_stale", real_stale)
    assert b["status"] == "not_restocked", b
    assert len(_stock_in_tasks(native)) == 1 and _released_with_no_record(native), _row(native)
    assert _cost_back(native) == 600.0, _row(native)  # main: 0.0
    _settled_once(native)


def test_a_press_that_woke_while_its_taker_ran_and_could_not_record_itself_gives_its_cost_back(
        native, monkeypatch):
    """A books and raises its task, stalls; B takes the row over and holds
    it. A wakes: its stamp misses and its own late record cannot be written
    (a crash between the two writes). Then B fails and releases."""
    row = _goods_back_only_historical(native)
    real, seen = SR.raise_stock_in_task, {}

    def stalls_after_its_task(*a, **k):
        out = real(*a, **k)
        if not seen:
            seen["a"] = True
            # B holds the row while A wakes (its claim is B's).
            native.shopify_refund_review.update_one(
                {"review_id": row["review_id"]},
                {"$set": {"goods_back_at": datetime.utcnow().isoformat() + "+00:00", "goods_back_by": "u2"}})
        return out

    def record_lost(*_a, **_k):
        raise RuntimeError("the late record could not be written")

    real_tasked = SR._bookings_all_tasked
    monkeypatch.setattr(SR, "raise_stock_in_task", stalls_after_its_task)
    monkeypatch.setattr(SR, "_bookings_all_tasked", record_lost)
    SR.goods_back(native, row, user_id="u1")
    monkeypatch.setattr(SR, "raise_stock_in_task", real)
    monkeypatch.setattr(SR, "_bookings_all_tasked", real_tasked)
    assert not _row(native).get("goods_booked"), _row(native)
    assert _b_takes_over_and_fails(native, monkeypatch)["status"] == "not_restocked"
    assert _released_with_no_record(native), _row(native)
    assert _cost_back(native) == 600.0, _row(native)  # main: 0.0
    _settled_once(native)


def test_the_cost_is_dated_at_the_booking_and_a_later_press_never_moves_it(native, monkeypatch):
    """D64(b): dated when the booking happened (its task), never before the
    note; a later press that records the row never moves it to its own,
    later month. By store and by category reconcile."""
    _a_dies_after_its_task(native, monkeypatch)
    native.tasks.update_many({"source_ref": {"$regex": "^historical_stock_in:"}},
                             {"$set": {"created_at": datetime(2026, 11, 20, 6, 0)}})
    _b_takes_over_and_fails(native, monkeypatch)

    def cost(frm, to, by="store_id"):
        return round(sum(r["cogs_reversal"] for r in customer_return_adjustments(
            native, {}, from_date=frm, to_date=to, by=by).values()), 2)

    for _ in range(2):
        assert cost("2026-11-01", "2026-11-19") == 0.0  # never before the booking
        assert cost("2026-11-01", "2026-11-30") == 600.0  # main: 0.0
        assert cost("2026-11-01", "2026-11-30", by="category") == 600.0
        assert cost("2026-12-01", "2027-12-31") == 0.0
        assert cost(None, None) == 600.0
        # A later press records the row (applied, nothing left to book).
        SR.goods_back(native, _row(native), user_id="u3")
        assert _row(native).get("goods_restock"), _row(native)
    assert [t["status"] for t in _stock_in_tasks(native)] == ["OPEN"]


def test_a_recorded_press_and_its_task_give_the_cost_once_never_twice(native):
    """The plain press: the row's record AND the task both date the same
    booking -- the line's mark caps it: 600 once, by store and by category."""
    row = _goods_back_only_historical(native)
    assert SR.goods_back(native, row, user_id="u1")["status"] == "stock_in"
    assert _row(native)["goods_restock"]["booked_lines"] and len(_stock_in_tasks(native)) == 1
    by_cat = round(sum(r["cogs_reversal"] for r in customer_return_adjustments(native, {}, by="category").values()), 2)
    assert _cost_back(native) == 600.0 and by_cat == 600.0
    _settled_once(native)


def test_a_task_read_failure_is_a_503_never_a_zero(native, monkeypatch):
    _a_dies_after_its_task(native, monkeypatch)
    _b_takes_over_and_fails(native, monkeypatch)
    from fastapi import HTTPException

    real_get = native.get_collection

    class _Broken:
        def find(self, *_a, **_k):
            raise RuntimeError("tasks unreadable")

    monkeypatch.setattr(native, "get_collection", lambda n, *a, **k: _Broken() if n == "tasks" else real_get(n, *a, **k),
                        raising=False)
    with pytest.raises(HTTPException) as err:
        customer_return_adjustments(native, {})
    assert err.value.status_code == 503
